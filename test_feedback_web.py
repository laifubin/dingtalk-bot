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

print("RESULT:", "ALL PASS" if not fails else f"{len(fails)} FAIL")
sys.exit(1 if fails else 0)
