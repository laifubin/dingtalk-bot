# -*- coding: utf-8 -*-
"""Offline tests for web feedback scoring and chat feedback disablement."""
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402
import feedback_auto_fix as faf  # noqa: E402
import feedback_web as w  # noqa: E402
import feedback_web_sync as fsync  # noqa: E402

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

# Server-side pagination: only one page is rendered, counts stay full-dataset.
page2 = w.render_list(sample, "all", "SHARE123", 2, 2)
check("page2 renders 1 item", page2.count("class='q'"), 1)
check("page2 has third item", "q3" in page2, True)
check("page2 indicator", "第 2/2 页" in page2, True)
check("page2 keeps sharecode", "sharecode=SHARE123" in page2, True)
check("page2 prev link", "上一页" in page2, True)

# Sticky header: title/filters/pager in .hdr, only cards scroll, footer pager fixed.
check("fixed header wrapper", "class='hdr'" in page2, True)
check("scroll area", "class='scroll-list'" in page2, True)
check("footer pager", "class='foot-pager'" in page2, True)
check("header before cards", page2.index("class='hdr'") < page2.index("class='q'"), True)
check("cards before footer", page2.index("class='q'") < page2.index("class='foot-pager'"), True)
check("viewport locked", "html,body{height:100%;overflow:hidden}" in page2, True)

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

# Auto-fix triggers: score<=3 OR tags OR note.  Imported public scores use
# write_score=False but must still feed the ledger.
with tempfile.TemporaryDirectory() as td:
    old_score, old_ledger, old_public = w.SCORE_FILE, w.LEDGER, w.PUBLIC_MODE
    try:
        w.SCORE_FILE = Path(td) / "scores.jsonl"
        w.LEDGER = Path(td) / "ledger.jsonl"
        w.PUBLIC_MODE = False
        base = {"reply_msg_id": "m1", "question": "q", "answer": "a",
                "conversation_id": "cid"}
        w.save_score({**base, "id": "s1", "score": 5, "tags": [], "note": ""})
        check("score5 no feedback", len(w._load_jsonl(w.LEDGER)), 0)
        w.save_score({**base, "id": "s2", "score": 4, "tags": ["排版乱"], "note": ""})
        check("score4 with tag", len(w._load_jsonl(w.LEDGER)), 1)
        w.save_score({**base, "id": "s3", "score": 4, "tags": [], "note": "格式乱"})
        check("score4 with note", len(w._load_jsonl(w.LEDGER)), 2)
        w.save_score({**base, "id": "s4", "score": 3, "tags": [], "note": ""})
        check("score3 alone", len(w._load_jsonl(w.LEDGER)), 3)
        w.save_score({**base, "id": "s5", "source_public_id": "pub1",
                      "score": 2, "tags": [], "note": ""}, write_score=False)
        check("import no score file", len(w._load_jsonl(w.SCORE_FILE)), 4)
        check("import feeds ledger", len(w._load_jsonl(w.LEDGER)), 4)
        check("import message id", any(
            x.get("message_id") == "web-score-pub1"
            for x in w._load_jsonl(w.LEDGER)), True)
    finally:
        w.SCORE_FILE, w.LEDGER, w.PUBLIC_MODE = old_score, old_ledger, old_public

# 无需处理 is a veto: pick_due must not schedule those replies for auto-fix.
with tempfile.TemporaryDirectory() as td:
    old_status = w.STATUS_FILE
    try:
        w.STATUS_FILE = Path(td) / "status.jsonl"
        w.mark_status("m-skip", "skip", "web")
        w.mark_status("m-done", "done", "auto_fix:test")
        w.mark_status("m-keep", "pending", "web")
        cfg = {"delay_seconds": 0, "max_feedbacks_per_run": 5,
               "allowed_senders": []}
        now = time.time()
        items = [
            {"kind": "feedback", "ts": now - 10, "sender": "管理员",
             "message_id": "a", "reply_msg_id": "m-skip", "reason": "x"},
            {"kind": "feedback", "ts": now - 10, "sender": "管理员",
             "message_id": "c", "reply_msg_id": "m-done", "reason": "z"},
            {"kind": "feedback", "ts": now - 10, "sender": "管理员",
             "message_id": "b", "reply_msg_id": "m-keep", "reason": "y"},
        ]
        due = faf.pick_due(items, cfg, {})
        check("skip and done block auto fix", [k for k, _ in due], ["msg:b"])
    finally:
        w.STATUS_FILE = old_status

# Auto sync runs pull first, then push, and never raises.
calls = []
old_pull, old_push = fsync.pull, fsync.push
try:
    fsync.pull = lambda: calls.append("pull") or 0
    fsync.push = lambda: calls.append("push") or 0
    check("sync_once rc", fsync.sync_once(), 0)
    check("sync order", calls, ["pull", "push"])
finally:
    fsync.pull, fsync.push = old_pull, old_push

print("RESULT:", "ALL PASS" if not fails else f"{len(fails)} FAIL")
sys.exit(1 if fails else 0)
