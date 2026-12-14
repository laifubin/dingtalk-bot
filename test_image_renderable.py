# -*- coding: utf-8 -*-
"""图片显示回归：钉钉 markdown 卡片无法稳定渲染 WebP，只能发 jpg/png/gif/bmp。

2026-12-14 用户反馈「有些图片无法正常显示」：09:39 那条「图来啦～」
用了百度 CDN `...&f=WEBP?w=2160&h=2880`，服务端 200 image/webp 但客户端
显示灰色占位符。历史 36 次发图仅此 1 次为 WebP，故表现为「有些」。

覆盖：
  1. 候选 URL 规范化（f=WEBP -> f=JPEG、去掉 /format,webp）；
  2. 校验只放行钉钉可渲染格式，且防 Content-Type 撒谎；
  3. search_images 最终选出规范化后的可渲染 URL；
  4. send_images 与「用户直接贴 URL」分支同样规范化。
"""
import os
import sys
import io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:180])
    if not cond:
        fails.append(name)


BAIDU_WEBP = "https://img1.baidu.com/it/u=1931726282,2576884833&fm=3169&app=3169&f=WEBP?w=2160&h=2880"
OSS_WEBP = ("https://i11.hoopchina.com.cn/55df9479aec3a9c83cf564cea6f1d00c_w_1440_h_2160_.jpg"
            "?x-oss-process=image/resize,w_800/format,webp")
PLAIN_JPG = "https://pic.nximg.cn/file/20230519/34708118_135431304107_2.jpg"

# ---------------------------------------------------------------- 规范化
n1 = g._to_renderable_image_url(BAIDU_WEBP)
check("baidu_webp_to_jpeg", "f=JPEG" in n1 and "f=WEBP" not in n1, n1)
check("baidu_keeps_wh", "w=2160" in n1 and "h=2880" in n1, n1)

n2 = g._to_renderable_image_url(OSS_WEBP)
check("oss_format_webp_removed", "format,webp" not in n2 and "resize,w_800" in n2, n2)

check("plain_unchanged", g._to_renderable_image_url(PLAIN_JPG) == PLAIN_JPG)
check("trailing_q_cleaned", g._to_renderable_image_url("https://a.com/x.jpg?f=WEBP")
      .endswith("f=JPEG"))

# ---------------------------------------------------------------- 校验
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 200
WEBP = b"RIFF" + b"\x00" * 4 + b"WEBP" + b"\x00" * 200


class FakeResp:
    def __init__(self, ctype, data):
        self.headers = {"Content-Type": ctype}
        self._data = data

    def read(self, n=-1):
        return self._data[:n] if n and n >= 0 else self._data


ORIG_URL_OPEN = g.urllib.request.urlopen


def fake_urlopen(req, timeout=None, **kw):
    url = getattr(req, "full_url", None) or str(req)
    if "f=WEBP" in url or "format,webp" in url:
        return FakeResp("image/webp", WEBP)
    return FakeResp("image/jpeg", JPEG)


g.urllib.request.urlopen = fake_urlopen
try:
    check("validator_rejects_webp", not g._validate_image_url(BAIDU_WEBP))
    check("validator_accepts_jpeg", g._validate_image_url(n1))
    check("validator_accepts_plain", g._validate_image_url(PLAIN_JPG))

    # Content-Type 撒谎说 jpeg，实际是 WEBP
    g.urllib.request.urlopen = lambda req, timeout=None, **kw: FakeResp("image/jpeg", WEBP)
    check("validator_rejects_lying_ctype", not g._validate_image_url(PLAIN_JPG))
finally:
    g.urllib.request.urlopen = ORIG_URL_OPEN

# ---------------------------------------------------------------- 端到端
ORIG_BAIDU = g._baidu_candidates
ORIG_OPEN2 = g.urllib.request.urlopen
g._baidu_candidates = lambda kw, limit=30: [BAIDU_WEBP, OSS_WEBP]
g.urllib.request.urlopen = fake_urlopen
try:
    found = g.search_images("美女", count=1)
    check("search_images_found", len(found) == 1, found)
    if found:
        check("search_images_renderable",
              "f=JPEG" in found[0] or ("format,webp" not in found[0] and found[0]),
              found[0])
        check("search_images_no_webp", "f=WEBP" not in found[0] and "format,webp" not in found[0])
finally:
    g._baidu_candidates = ORIG_BAIDU
    g.urllib.request.urlopen = ORIG_OPEN2

# ---------------------------------------------------------------- 发送出口
ORIG_POST = g._webhook_post
ORIG_MODE = g.SEND_MODE
captured = []
g._webhook_post = lambda payload: captured.append(payload) or {"ok": True}
g.SEND_MODE = "webhook"
try:
    g.send_images([BAIDU_WEBP], caption="@某人 图来啦～", at_user_ids=["u1"])
    text = captured[-1]["markdown"]["text"] if captured else ""
    check("send_images_normalizes", "f=JPEG" in text and "f=WEBP" not in text, text[:160])
finally:
    g._webhook_post = ORIG_POST
    g.SEND_MODE = ORIG_MODE

ORIG_SEND = g.send_images
ORIG_EXTRACT = g.extract_image_keyword
sent = []
g.send_images = lambda urls, caption="", at_user_ids=None: sent.append(list(urls)) or True
g.extract_image_keyword = lambda *a, **k: BAIDU_WEBP
try:
    g.handle_image_intent({"type": "image"}, {}, "邹京龙", [], "mid",
                          intent_words="", content=BAIDU_WEBP)
    check("direct_url_normalized", bool(sent) and "f=JPEG" in sent[0][0], sent)
finally:
    g.send_images = ORIG_SEND
    g.extract_image_keyword = ORIG_EXTRACT

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
