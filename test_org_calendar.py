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

# Dimension detection from a colloquial single sentence.
dims = a.requested_dimensions("今天几个会议，几点到几点，有哪些人？哪个部门？按职位划分？男女划分？老少划分？")
check("dim people", dims["people"], True)
check("dim dept", dims["dept"], True)
check("dim title", dims["title"], True)
check("dim gender", dims["gender"], True)
check("dim age", dims["age"], True)
plain = a.requested_dimensions("今天有什么会议")
check("dim none", any(plain.values()), False)

# Grouping helpers (no network).
rows = [
    {"name": "甲", "dept": "研发部", "title": "工程师"},
    {"name": "乙", "dept": "研发部", "title": "工程师"},
    {"name": "丙", "dept": "产品部", "title": "产品经理"},
]
check("group dept", a._format_group_line(rows, "dept", "按部门"),
      "   按部门：研发部 2人、产品部 1人")
check("group title", a._format_group_line(rows, "title", "按职位"),
      "   按职位：工程师 2人、产品经理 1人")

# Enriched format with injected stubs (no network): dims drive extra lines.
_orig_list, _orig_fetch, _orig_enrich = a.list_attendees, a.fetch_profiles, a.ENRICH_ATTENDEES
a.ENRICH_ATTENDEES = True
a.list_attendees = lambda eid: [
    {"user_id": "u1", "name": "甲"}, {"user_id": "u2", "name": "乙"},
    {"user_id": "u3", "name": "丙"},
]
a.fetch_profiles = lambda uids: {
    "u1": {"name": "甲", "dept": "研发部", "title": "工程师", "ts": 0},
    "u2": {"name": "乙", "dept": "研发部", "title": "工程师", "ts": 0},
    "u3": {"name": "丙", "dept": "产品部", "title": "产品经理", "ts": 0},
}
rich = a.format_events(
    [{"summary": "评审会", "eventId": "e1",
      "start": {"dateTime": "2026-12-10T10:00:00+08:00"},
      "end": {"dateTime": "2026-12-10T11:00:00+08:00"}}],
    "今天", dims)
check("rich attendees", "参会人（3）" in rich, True)
check("rich dept", "研发部 2人、产品部 1人" in rich, True)
check("rich title", "工程师 2人、产品经理 1人" in rich, True)
check("rich gender note", "无法统计" in rich and "性别" in rich, True)
check("rich age note", "老少划分" in rich and "年龄" in rich, True)
check("rich note global", rich.rstrip().endswith("。"), True)
a.ENRICH_ATTENDEES, a.list_attendees, a.fetch_profiles = _orig_enrich, _orig_list, _orig_fetch
_orig_depts = a._dws_json
a._dws_json = lambda args, timeout=None: {"result": [{
    "orgEmployeeModel": {"orgUserId": "leaf_user", "orgUserName": "测试",
        "depts": [{"deptName": "后端组", "deptPathName": "公司-中心-后端组"}]}}]}
a._PROFILE_CACHE.clear()
leaf = a.fetch_profiles(["leaf_user"])
check("dept leaf name", leaf["leaf_user"]["dept"], "后端组")
a._dws_json = _orig_depts

print("RESULT:", "ALL PASS" if not fails else f"{len(fails)} FAIL")
sys.exit(1 if fails else 0)
