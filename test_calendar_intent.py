# -*- coding: utf-8 -*-
"""Offline tests for the deterministic calendar intent shortcut."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

fails = []


def check(name, got, expected):
    ok = got == expected
    print(("PASS " if ok else "FAIL ") + name + " -> " + str(got))
    if not ok:
        fails.append((name, expected, got))


def is_calendar(text):
    intent = g.local_calendar_intent(text)
    return bool(intent and intent.get("type") == "calendar")


# The exact colloquial sentence that previously fell through to `inference`.
CHEN_PAN = "@biu++ 今天几个会议，几点到几点，有哪些人？哪个部门？按照职位划分？男女划分？老少划分？"
check("chenpan sentence", is_calendar(CHEN_PAN), True)

HITS = [
    "今天有什么日程",
    "明天几场会",
    "本周有哪些会议",
    "下午有几个会",
    "今天会议几点开始",
    "最近开了多少会",
    "查一下日程",
]
for text in HITS:
    check(f"hit {text}", is_calendar(text), True)

MISSES = [
    "帮我建个日程",
    "取消明天的会议",
    "把会议纪要发我",
    "找一下会议记录文档",
    "今天天气怎么样",
    "讲个笑话",
]
for text in MISSES:
    check(f"miss {text}", is_calendar(text), False)

print("RESULT:", "ALL PASS" if not fails else f"{len(fails)} FAIL")
sys.exit(1 if fails else 0)
