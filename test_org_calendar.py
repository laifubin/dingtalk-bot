# -*- coding: utf-8 -*-
"""Regression tests for read-only organization calendar lookup (no network)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import org_calendar as a  # noqa: E402

fails = []


def check(name, got, expected):
    ok = got == expected
    print(("PASS " if ok else "FAIL ") + name + " -> " + str(got))
    if not ok:
        fails.append((name, expected, got))


# Time phrase -> label (deterministic, no dws).
SAMPLES = [
    ("今天有什么日程", "今天"),
    ("明天有什么日程", "明天"),
    ("后天开会吗", "后天"),
    ("本周日程", "本周"),
    ("下周的会议安排", "下周"),
    ("2026-12-24 有什么日程", "2026-12-24"),
    ("明天", "明天"),
    ("", "今天"),
]
for text, label in SAMPLES:
    _, _, got = a.parse_period(text)
    check(f"parse_period({text!r})", got, label)

# start < end on an explicit range.
s, e, _ = a.parse_period("2026-12-01 至 2026-12-05")
check("range start<end", s < e, True)

# Both shortcut and atomic dws shapes are understood.
check("normalise shortcut", len(a._normalise_events(
    {"ok": True, "data": {"events": [{"summary": "x"}]}})), 1)
check("normalise atomic", len(a._normalise_events(
    {"success": True, "result": {"events": [{"summary": "x"}]}})), 1)
check("normalise empty", a._normalise_events({"data": {"events": []}}), [])

# Formatting: all-day + timed events, no network.
events = [
    {"summary": "评审会", "start": {"date": "2026-12-10"},
     "end": {"date": "2026-12-10"}, "isAllDay": True,
     "organizer": {"displayName": "测试组织者"}},
    {"summary": "例会", "start": {"dateTime": "2026-12-10T10:00:00+08:00"},
     "end": {"dateTime": "2026-12-10T11:00:00+08:00"}, "status": "cancelled"},
]
text = a.format_events(events, "明天")
check("format has count", text.startswith("明天共有 2 个日程"), True)
check("format all-day", "全天" in text, True)
check("format cancelled", "已取消" in text, True)
check("format empty", a.format_events([], "今天"), "今天没有查到日程安排。")

print("RESULT:", "ALL PASS" if not fails else f"{len(fails)} FAIL")
sys.exit(1 if fails else 0)
