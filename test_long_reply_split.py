# -*- coding: utf-8 -*-
"""长内容回复分多次发送回归（owner 2026-12-12）。

覆盖：
  1. 短回复/关闭开关时不拆分，保持原有单条行为；
  2. 长回复按行边界拆成有序多段，内容不丢失、代码块不被拆断；
  3. @ 只挂第一段、段数有上限、段间间隔可控；
  4. send_webhook / send_webhook_markdown 端到端走分段，反馈账本仍记完整原文；
  5. 分段上限外的内容被折进最后一段，不丢内容。
"""
import io
import os
import re
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:180])
    if not cond:
        fails.append(name)


ORIG_CHARS = g.REPLY_SPLIT_CHARS
ORIG_CAP = g.REPLY_SPLIT_MAX_PARTS
ORIG_GAP = g.REPLY_SPLIT_GAP


def setup(chars=80, cap=8, gap=0):
    g.REPLY_SPLIT_CHARS, g.REPLY_SPLIT_MAX_PARTS, g.REPLY_SPLIT_GAP = chars, cap, gap


def restore():
    g.REPLY_SPLIT_CHARS, g.REPLY_SPLIT_MAX_PARTS, g.REPLY_SPLIT_GAP = (
        ORIG_CHARS, ORIG_CAP, ORIG_GAP)


def strip_tag(part):
    return re.sub(r"^（\d+/\d+）\n", "", part)


# ---------------------------------------------------------------------------
# 1) 短回复 / 关闭开关
setup()
check("short reply not split", g._split_reply_text("这是一条短回复") == [])
g.REPLY_SPLIT_CHARS = 0
check("disabled -> not split", g._split_reply_text("很长" * 200) == [])

# 2) 长回复按行切、内容无损
setup(chars=80)
lines = ["第%d行：这是一段用于验证长回复不会被截断的中文内容" % i for i in range(1, 25)]
body = "\n".join(lines)
parts = g._split_reply_text(body)
check("long reply split", len(parts) > 1, "parts=%d chars=%d" % (len(parts), len(body)))
check("ordered markers", all(strip_tag(p) != p for p in parts),
      [p[:8] for p in parts])
check("no content lost", "".join(strip_tag(p) for p in parts) == body)
check("each part within limit", all(len(strip_tag(p)) <= 80 + 3 for p in parts),
      [len(strip_tag(p)) for p in parts])

# 3) 代码块不被拆断
code_body = "开头说明\n```python\n" + "\n".join(
    "x%d = %d  # 代码块里的行不能被截断" % (i, i) for i in range(20)
) + "\n```\n结尾说明"
code_parts = g._split_reply_text(code_body)
check("code fence balanced", all(strip_tag(p).count("```") % 2 == 0
                                 for p in code_parts),
      [strip_tag(p).count("```") for p in code_parts])
check("code content preserved", "代码块里的行" in "\n".join(code_parts))

# 4) @ 只挂首段 + 间隔 + 上限
setup(chars=80, cap=3, gap=0)
seen = []
sent, _ = g._send_split_reply(
    body,
    lambda part, ids, i: seen.append((strip_tag(part), ids, i)) or "ok",
    at_user_ids=["u1"])
check("split sender returns True", sent is True)
check("at only on first part", [x[1] for x in seen] == [["u1"], None, None],
      [x[1] for x in seen])
check("index passed", [x[2] for x in seen] == [1, 2, 3])
capped = g._split_reply_text(body)
check("max parts cap", len(capped) == 3, "parts=%d" % len(capped))
check("cap keeps full content", "".join(strip_tag(p) for p in capped) == body)
check("cap parts stay short", all(len(strip_tag(p)) <= 4000 for p in capped),
      [len(strip_tag(p)) for p in capped])

# 5) send_webhook 端到端
setup(chars=80, gap=0)
calls = []
ledger = []
orig_impl, orig_md_impl, orig_rf = (
    g._send_webhook_impl, g._send_webhook_markdown_impl, g._rf_record_reply)
g._send_webhook_impl = lambda content, at_user_ids=None: (
    calls.append((content, at_user_ids)) or {"ok": 1})
g._send_webhook_markdown_impl = lambda text, title="", at_user_ids=None: (
    calls.append((text, at_user_ids, title)) or {"ok": 1})
g._rf_record_reply = lambda text: ledger.append(text)
try:
    g.send_webhook(body, at_user_ids=["u1"])
    check("send_webhook multi-send", len(calls) > 1, "calls=%d" % len(calls))
    check("send_webhook at first only",
          [c[1] for c in calls] == [["u1"]] + [None] * (len(calls) - 1))
    check("send_webhook ledger full text", ledger == [body])

    calls.clear()
    ledger.clear()
    g.send_webhook_markdown(body, at_user_ids=["u1"])
    check("markdown multi-send", len(calls) > 1, "calls=%d" % len(calls))
    check("markdown title on first", calls[0][2] and calls[0][2] != "（续 2）",
          [c[2] for c in calls])
    check("markdown ledger full text", ledger == [body])

    calls.clear()
    g.send_webhook("短回复")
    check("short still single send", len(calls) == 1, calls)
finally:
    g._send_webhook_impl, g._send_webhook_markdown_impl, g._rf_record_reply = (
        orig_impl, orig_md_impl, orig_rf)
    restore()

# 6) 配置热刷新常量存在
check("reload globals exist", all(hasattr(g, n) for n in (
    "REPLY_SPLIT_CHARS", "REPLY_SPLIT_MAX_PARTS", "REPLY_SPLIT_GAP")))

print("---- %d failures" % len(fails))
if fails:
    print("failed:", ", ".join(fails))
    sys.exit(1)
