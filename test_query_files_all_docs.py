# -*- coding: utf-8 -*-
"""找文档回答回归：必须列出接口返回的所有文档，不能只展示前几条。

覆盖：
  1. exact-name-first 只排序、不过滤，非精确命中同样列出；
  2. query_files(max_files=None) 默认返回全部去重命中；
  3. query_files(max_files=N) 仍可显式截断且精确名优先；
  4. format_doc_links 会把所有结果渲染成可点击链接；
  5. --limit 来自 query.search_limit 配置，默认 30 合法；
  6. 全量列出时不再出现「这里展示前 N 条」提示。
"""
import os
import sys
import io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:180])
    if not cond:
        fails.append(name)


# 真实接口对「采购报表」的命中：3 条，仅第 2 条名字里含关键词
DOCS = [
    {"name": "项目排期-2026-第二期-委外&采购",
     "nodeId": "EpGBa2Lm8aD0kODxcz6MBqKYJgN7R35y"},
    {"name": "采购12月-采购报表v1",
     "nodeId": "ZgpG2NdyVXwpKnwmc5k330wzWMwvDqPk"},
    {"name": "创通ERP产品规划树",
     "nodeId": "P7QG4Yx2JpKQyMK4sBMMO5K9V9dEq3XD"},
]

ORIG = g.run_dws_json
calls = []


def fake_dws(args, stdin_text=None, timeout=None, retries=2):
    calls.append(list(args))
    if args[:2] == ["drive", "+search-docs"]:
        return {"data": {"docs": DOCS, "count": len(DOCS)}}
    return {"data": {"files": [], "count": 0}}


g.run_dws_json = fake_dws
try:
    intent = {"type": "query", "kind": "file", "keyword": "采购报表"}

    rows, total = g.query_files(intent)
    check("default_returns_all", len(rows) == 3, [r["name"] for r in rows])
    check("total_preserved", total == 3, total)
    check("exact_ranked_first", rows[0]["name"] == "采购12月-采购报表v1",
          rows[0]["name"])
    check("nonexact_kept", "创通ERP产品规划树" in [r["name"] for r in rows],
          [r["name"] for r in rows])
    check("all_have_url", all(r.get("url") for r in rows))

    link_rows = [{"name": r.get("name") or "未命名", "url": r["url"]}
                 for r in rows if r.get("url")]
    md = g.format_doc_links(link_rows, "采购报表")
    listed = [l for l in md.splitlines() if "alidocs.dingtalk.com/i/nodes/" in l]
    check("markdown_lists_all", len(listed) == 3, len(listed))
    check("no_truncation_hint", "这里展示前" not in md and
          (not (total and len(link_rows) < total)))

    capped, _ = g.query_files(intent, max_files=2)
    check("explicit_cap", len(capped) == 2, len(capped))
    check("cap_keeps_exact_first", capped[0]["name"] == "采购12月-采购报表v1",
          [r["name"] for r in capped])

    doc_call = next(c for c in calls if c[:2] == ["drive", "+search-docs"])
    limit = doc_call[doc_call.index("--limit") + 1]
    expected = str(int(g.CFG["query"].get("search_limit", 30)))
    check("limit_from_config", limit == expected and 1 <= int(limit) <= 30, limit)

    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.py"),
               encoding="utf-8").read()
    check("dispatch_hint_updated", "本次已列出接口返回的" in src)
    check("old_hint_removed", "这里展示前" not in src)
finally:
    g.run_dws_json = ORIG

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
