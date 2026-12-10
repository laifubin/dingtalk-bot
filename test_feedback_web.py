# -*- coding: utf-8 -*-
"""Offline tests for web feedback scoring and chat feedback disablement."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402
import feedback_web as w  # noqa: E402

fails = []


def check(name, got, expected):
    ok = got == expected
    print(("PASS " if ok else "FAIL ") + name + " -> " + str(got))
    if not ok:
        fails.append((name, expected, got))


# Chat "0 + reason" must be disabled by default.
for text in ("0", "0 数据错了", "0性别没区分"):
    check(f"chat disabled {text!r}", g.parse_feedback(text), None)

# Classification used by web scores still works.
check("classify factual", g.classify_feedback("数据错了，没区分性别")[0], "factual")
check("classify understanding", g.classify_feedback("理解偏差，答非所问")[0], "understanding")

# Tag mapping covers the reference UI options.
for tag in w.TAGS:
    check(f"tag mapped {tag}", tag in w.TAG_CATEGORY, True)

# Low-score reason assembly + category from the web side.
check("web classify low", w.classify("事实错；缺证据；少查了一个人")[0], "factual")

# Processing status: labels, bad values, list badges and filtering.
check("status label done", w.STATUS_LABELS["done"], "已处理")
check("status label skip", w.STATUS_LABELS["skip"], "无需处理")
check("status normalise bad", w.normalise_status("unknown"), "pending")
sample = [
    {"id": "1", "time": "t1", "question": "q1", "intent": "chat",
     "score": 4, "status": "done"},
    {"id": "2", "time": "t2", "question": "q2", "intent": "chat",
     "score": None, "status": "skip"},
    {"id": "3", "time": "t3", "question": "q3", "intent": "chat",
     "score": None, "status": "pending"},
]
html_all = w.render_list(sample, "all", "SHARE123")
check("list status badges", all(x in html_all for x in ("未处理", "已处理", "无需处理")), True)
check("list human score badge", "人工 4 分" in html_all and "未评分" in html_all, True)
check("filter link keeps sharecode", "sharecode=SHARE123" in html_all, True)
check("all tab shows 3", html_all.count("class='q'"), 3)
check("done tab shows 1", w.render_list(sample, "done").count("class='q'"), 1)
check("pending tab shows 1", w.render_list(sample, "pending").count("class='q'"), 1)

# 已处理 is code-only: helper writes it, the browser does not offer the button.
with tempfile.TemporaryDirectory() as td:
    original_status_file = w.STATUS_FILE
    try:
        w.STATUS_FILE = Path(td) / "status.jsonl"
        check("code marks done", w.mark_status("m-code", "done", "auto_fix:test"), True)
        check("done persisted", w._status_index()["m-code"]["status"], "done")
        check("code mark dedup", w.mark_status("m-code", "done", "auto_fix:test"), False)
    finally:
        w.STATUS_FILE = original_status_file
detail = w.render_detail({"id": "m1", "question": "q", "answer": "a",
                          "status": "pending", "score": None})
check("no manual done button", "data-status='done'" not in detail, True)
check("manual skip button", "data-status='skip'" in detail, True)
check("manual pending button", "data-status='pending'" in detail, True)

print("RESULT:", "ALL PASS" if not fails else f"{len(fails)} FAIL")
sys.exit(1 if fails else 0)
