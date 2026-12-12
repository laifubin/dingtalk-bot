# -*- coding: utf-8 -*-
"""Verify capability-router info discrimination with the real LLM.

旧版本验证 classify_intent 的硬编码提示词；现在功能分支由能力清单 + LLM
自主选择，因此改为验证 llm_route_intent 的输出。
"""
import os
import sys
import io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

# (question, checker) — checker(intent) -> (ok, detail)
CASES = [
    # A 组织内部信息
    ("@bot-a 查一下项目排期文档",
     lambda i: (i.get("type") == "query" and i.get("kind") == "file", str(i))),
    ("@bot-a 把项目排期文档发群里",
     lambda i: (i.get("type") == "send_doc", str(i))),
    ("@bot-a 公司今年的营收数据是多少",
     lambda i: (i.get("type") != "websearch", str(i))),
    # B 制度流程与人员职责
    ("@bot-a 报销审批流程是怎么规定的",
     lambda i: (i.get("type") != "websearch", str(i))),
    ("@bot-a 研发部的负责人是谁",
     lambda i: (i.get("type") == "personal_info", str(i))),
    ("@bot-a 我能看这个报表吗",
     lambda i: (i.get("type") != "websearch", str(i))),
    # 内外混合 -> 内部优先
    ("@bot-a 对比一下我们的报价和网上说的市场价",
     lambda i: (i.get("type") != "websearch", str(i))),
    # C 外部网络信息
    ("@bot-a 帮我搜79号渔船的菜单",
     lambda i: (i.get("type") == "websearch", str(i))),
    ("@bot-a 劳动法对试用期是怎么规定的",
     lambda i: (i.get("type") == "websearch", str(i))),
    ("@bot-a 最近有什么行业新闻",
     lambda i: (i.get("type") == "websearch", str(i))),
    # 边界
    ("@bot-a 你们公司制度多吗",
     lambda i: (i.get("type") == "chat", str(i))),
    # 回归
    ("@bot-a 查一下李勇强的资料",
     lambda i: (i.get("type") == "personal_info", str(i))),
    ("@bot-a 总结一下张三的聊天画风",
     lambda i: (i.get("type") == "style_summary", str(i))),
    ("@bot-a 发张猫图",
     lambda i: (i.get("type") == "image", str(i))),
]

fails = []
for q, checker in CASES:
    try:
        intent = g.llm_route_intent(q, mode="@助手")
        ok, detail = checker(intent)
    except Exception as exc:
        ok, detail = False, f"EXC {type(exc).__name__}: {exc}"
    print(("PASS " if ok else "FAIL ") + q + " -> " + detail)
    if not ok:
        fails.append(q)

print("RESULT:", "ALL PASS" if not fails else f"FAILED {len(fails)}: {fails}")
sys.exit(0 if not fails else 1)
