# -*- coding: utf-8 -*-
"""Regression tests for OA approval command parsing (no network calls)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import oa_approval as a  # noqa: E402

CASES = [
    ("驳回 1 项目紧急请勿休假", ("reject", 1, "项目紧急请勿休假")),
    ("驳回 1 项目紧急", ("reject", 1, "项目紧急")),
    ("驳回第1项 原因说明", ("reject", 1, "原因说明")),
    ("同意 1号", ("approve", 1, "")),
    ("同意 二 通过", ("approve", 2, "通过")),
    ("通过 1 尽快处理", ("approve", 1, "尽快处理")),
    ("你好", None),
]

fails = []
for raw, expected in CASES:
    got = a.parse_action(raw)
    ok = got == expected
    print(("PASS " if ok else "FAIL ") + raw + " -> " + str(got))
    if not ok:
        fails.append((raw, expected, got))

print("RESULT:", "ALL PASS" if not fails else f"{len(fails)} FAIL")
sys.exit(1 if fails else 0)
