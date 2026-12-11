# -*- coding: utf-8 -*-
"""Offline tests for recall notices: source group name and media fallback."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import direct_reply as dr  # noqa: E402

fails = []


def check(name, got, expected):
    ok = got == expected
    print(("PASS " if ok else "FAIL ") + name + " -> " + str(got))
    if not ok:
        fails.append(name)


TOKEN = "$iwEcAqNwbmcDAQQiBQkGsN5vV5Pdy68fCupmzuuxKgAH0hyR3zQIAAmiaW0KAAvRAPQ"
RAW = (f"[图片消息](mediaId={TOKEN}) "
       "注意：如需下载使用dws chat message download-media命令下载")

# 1) Conversation info is resolved read-only (stub network), cached.
info = {"title": "OMS【元旦上线】", "singleChat": False, "memberCount": 21}
dr._dws_json = lambda args, timeout=90: {"result": {"conversationInfo": info}}
dr._CONV_INFO_CACHE.clear()
got = dr._conversation_info("cid-test")
check("info title", got.get("title"), "OMS【元旦上线】")
check("info is group", got.get("singleChat"), False)

calls = []
def counting(args, timeout=90):
    calls.append(1)
    return {"result": {"conversationInfo": info}}
dr._dws_json = counting
dr._conversation_info("cid-cached")
dr._conversation_info("cid-cached")
check("cache avoids second call", len(calls), 1)

# 2) Diff notice shows real group title even for a group not in config.
row = {"sender": "段鹏-ubuntu", "time": "2026-12-11 11:25:17",
       "content": RAW, "conversation_id": "cid-other-group"}
notice = dr.format_diff_notice(row, "")
check("group name in title", "OMS【元旦上线】" in notice, True)
check("sender in title", "段鹏-ubuntu" in notice, True)
check("time in notice", "2026-12-11 11:25:17" in notice, True)

# 3) Failed image download -> friendly note, no raw mediaId / CLI hint.
downloads = [(TOKEN, None, "NO_PERMISSION")]
clean = dr._clean_media_text(notice, downloads)
check("no raw mediaId", "mediaId" not in clean, True)
check("no cli hint", "download-media命令下载" not in clean, True)
check("friendly note", "无下载权限" in clean, True)

# 4) Disabled media (empty downloads) also cleans up placeholders.
check("empty downloads cleans", "mediaId" not in dr._clean_media_text(RAW, []), True)

# 5) Successful image keeps its markdown image and drops only the CLI hint.
ok_md = RAW.replace(f"[图片消息](mediaId={TOKEN})", "![图片1](media/x.png)")
result = dr._clean_media_text(ok_md, [(TOKEN, "media/x.png", None)])
check("success keeps image", "![图片1](media/x.png)" in result, True)
check("success drops hint", "download-media命令下载" not in result, True)

# 6) Conversation lookup failure degrades gracefully (no crash, no title).
def failing(args, timeout=90):
    raise RuntimeError("dws down")
dr._dws_json = failing
dr._CONV_INFO_CACHE.clear()
check("lookup failure -> None", dr._conversation_info("cid-fail"), None)
check("failure label falls back", dr._conversation_label("cid-fail", "张三"), "张三")

print("RESULT:", "ALL PASS" if not fails else f"{len(fails)} FAIL")
sys.exit(1 if fails else 0)
