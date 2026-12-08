# -*- coding: utf-8 -*-
"""Batch-verify: for every dept, "有几个人" must hit the current path directly."""
import os
import sys
import io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

DEPTS = ['示例公司', '董办', '财务部', '人力资源部', '运营中心', '供应链中心',
         'A料采购部', '产品中心', '数据信息中心', '品质部', '研发部', '成本管理部',
         '集团研发中心', '编外人员', '示例公司A', '示例公司B', '示例公司C', '物业工程部', '示例公司D']

# 占位公司名需要接入真实组织通讯录才有意义，开源模板默认跳过。
DEPTS = [d for d in DEPTS if not d.startswith("示例")]

bad = []
for dept in DEPTS:
    try:
        intent = {"type": "personal_info", "person": dept, "persons": [dept], "question": f"{dept}有几个人"}
        names = g.extract_person_list(intent)
        k, p = g.lookup_org_person(names[0] if names else dept)
        ans = g.answer_focused_field(dept, f"{dept}有几个人", k, p)
        md = g.format_person_markdown(k, p, dept)
        ok = (k == "dept" and p.get("member_count") is not None and "说完整路径" not in md)
        print(f"{'OK ' if ok else 'BAD'} {dept:12s} kind={k:14s} path={p.get('path','')[:30]:30s} "
              f"count={p.get('member_count')} ans={ans.splitlines()[0][:60] if ans else '-'}")
        if not ok:
            bad.append((dept, k, p.get('path'), md[:100]))
    except Exception as exc:
        print(f"BAD {dept:12s} EXC {type(exc).__name__}: {exc}")
        bad.append((dept, "EXC", str(exc)[:80], ""))

print("TOTAL:", len(DEPTS), "BAD:", len(bad))
for b in bad:
    print("  ", b)
