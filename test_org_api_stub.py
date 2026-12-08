# -*- coding: utf-8 -*-
"""Stub test for the org-directory enhancement (no real dws calls)."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

CALLS = []


def fake_run_dws_json(args, stdin_text=None, timeout=None, retries=2):
    CALLS.append(list(args))
    key = " ".join(str(a) for a in args)
    if "user search" in key:
        raise RuntimeError("dws failed: boom")  # force fallback
    if "+search-user" in key and "--query" in key:
        q = args[args.index("--query") + 1]
        if "勇" in q:
            return {"ok": True, "data": {"count": 1, "users": [
                {"name": "Rod(李勇强)", "openDingTalkId": "Dxxx", "title": "后端开发工程师",
                 "userId": "17883509055057574"}]}}
        return {"ok": True, "data": {"count": 0, "users": []}}
    if "+list-sub-depts" in key:
        d = args[args.index("--dept") + 1]
        if d == "1":
            return {"data": {"count": 2, "depts": [
                {"deptId": 58137671, "deptName": "示例公司"},
                {"deptId": 475176030, "deptName": "编外人员"}]}}
        if d == "58137671":
            return {"data": {"count": 2, "depts": [
                {"deptId": 898413788, "deptName": "研发部"},
                {"deptId": 57585025, "deptName": "财务部"}]}}
        return {"data": {"count": 0, "depts": []}}
    if "dept search" in key:
        q = args[args.index("--query") + 1]
        if q == "研发部":
            return {"deptList": [
                {"deptId": 898413788, "deptName": "示例公司-<red>研发部</red>"},
                {"deptId": 1061635773, "deptName": "编外人员-示例公司A-示例公司A（运营/产品中心）-<red>研发部</red>"},
                {"deptId": 1123313404, "deptName": "示例公司-产品中心-产品<red>研发部</red>"}]}
        if q == "财务部":
            return {"deptList": [{"deptId": 57585025, "deptName": "示例公司-财务部"}]}
        return {"deptList": []}
    if "dept get-info" in key:
        did = args[args.index("--dept") + 1]
        if did == "898413788":
            return {"result": {"deptId": 898413788, "deptName": "研发部",
                               "deptPathName": "示例公司-研发部", "memberCount": 3,
                               "deptManagers": [{"name": "王经理", "userid": "1"}]}}
        return {"result": {"deptId": 57585025, "deptName": "财务部",
                           "deptPathName": "示例公司-财务部", "memberCount": 8,
                           "deptManagers": [{"name": "王经理", "userid": "1"}]}}
    if "dept list-members" in key:
        return {"deptUserList": [
            {"userInfo": {"name": "张三", "userId": "1"}},
            {"userInfo": {"name": "李四", "userId": "2"}}]}
    return {}


g.run_dws_json = fake_run_dws_json

fails = []


def check(name, cond, detail=""):
    if cond:
        print(f"PASS {name}")
    else:
        fails.append(name)
        print(f"FAIL {name} {detail}")


# 1. user search failure -> +search-user fallback
rows = g.search_org_users("勇")
check("fallback_hit", len(rows) == 1 and rows[0]["name"] == "Rod(李勇强)", str(rows))

# 2. clean_person_name keeps 组织架构
check("overview_name", g.clean_person_name("组织架构") == "组织架构")

# 3. org overview
g._ORG_TREE_CACHE.update({"ts": 0.0, "tree": []})
kind, payload = g.lookup_org_person("组织架构")
check("overview_kind", kind == "org_overview", kind)
md = g.format_person_markdown(kind, payload, "组织架构")
check("overview_md", "部门树" in md and "示例公司" in md and "研发部" in md, md[:120])

# 4. same-name depts: pick shortest exact path directly (no disambiguation prompt)
kind, payload = g.lookup_org_person("研发部")
check("dept_shortest_path", kind == "dept" and payload["path"] == "示例公司-研发部", str(kind) + str(payload)[:120])
md = g.format_person_markdown(kind, payload, "研发部")
check("dept_no_disambiguation", "说完整路径" not in md, md[:150])

# 5. unique dept -> full payload
kind, payload = g.lookup_org_person("财务部")
check("dept_kind", kind == "dept" and payload["path"] == "示例公司-财务部", str(payload)[:120])
check("dept_members", payload["members"] == ["张三", "李四"], str(payload["members"]))
check("dept_mgrs", payload["managers"] == ["王经理"], str(payload["managers"]))
md = g.format_person_markdown(kind, payload, "财务部")
check("dept_md", "负责人：王经理" in md and "部门人数（含下级）：8" in md, md[:200])

# 6. focused dept answers
ans = g.answer_focused_field("财务部", "负责人是谁", kind, payload)
check("focus_mgr", ans.startswith("**示例公司-财务部的负责人**：王经理"), ans[:80])
ans2 = g.answer_focused_field("财务部", "有多少人", kind, payload)
check("focus_count", "8 人" in ans2, ans2[:80])

# 7. person flow unchanged (org hit via search_org_users -> fallback)
kind, payload = g.lookup_org_person("李勇强")
check("person_kind", kind == "person", kind)

# 8. search_dept_members via pipeline (unique name)
members = g.search_dept_members("财务部")
check("sdm", members == ["张三", "李四"], str(members))

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
