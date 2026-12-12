# -*- coding: utf-8 -*-
"""P0/P1 意图提速回归：按需上下文、本地预分类、缓存、Dify compact/慢熔断。

全部使用 stub，不发真实 LLM / Dify 请求。
"""
import os
import sys
import io
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:180])
    if not cond:
        fails.append(name)


# 1) 按需上下文：自包含问题不拉群消息、不跑指代消解
check("self_contained_weather",
      not g.needs_intent_context({}, "上海今天天气怎么样"))
check("self_contained_opinion",
      not g.needs_intent_context({}, "对于员工劳动合同关系转移这件事怎么看？"))
check("pronoun_needs_context",
      g.needs_intent_context({}, "发我这个文档"))
check("ellipsis_needs_context",
      g.needs_intent_context({}, "也来一份"))

# 2) P1 声明式预分类
def engine_type(text):
    reg = g.build_intent_registry(force=True)
    analysis = reg.analyse(text)
    return analysis.intent.get("type") if analysis.intent else None

check("fast_websearch", engine_type("上海今天天气怎么样") == "websearch",
      engine_type("上海今天天气怎么样"))
check("fast_chat", engine_type("你怎么看最近的价格战") == "chat",
      engine_type("你怎么看最近的价格战"))
check("fast_query", engine_type("帮我找一下员工手册") == "query",
      engine_type("帮我找一下员工手册"))
check("erp_not_hijacked", engine_type("帮我查一下采购订单模板") == "erp_doc",
      engine_type("帮我查一下采购订单模板"))
check("anaphora_not_hijacked", engine_type("发我这个文档") is None,
      engine_type("发我这个文档"))

orig_llm_for_classify = g._intent_llm_for_classify
orig_dify = g.dify_chat
orig_classify_cache = dict(g._CLASSIFY_CACHE)
orig_ctx = dict(g.INTENT_CTX)
orig_dify_cfg = dict(g.DIFY_CFG)
orig_fails = g._DIFY_CLASSIFY_FAILS
orig_open = g._DIFY_CLASSIFY_OPEN_UNTIL

try:
    # 3) 分类结果短 TTL 缓存
    calls = []
    g._CLASSIFY_CACHE.clear()
    g.INTENT_CTX["classify_cache_seconds"] = 300
    g._intent_llm_for_classify = lambda s, c: (
        calls.append(c) or '{"type":"chat","intent_words":"缓存测试","confidence":0.9}')
    a = g.classify_intent("缓存测试问题？")
    b = g.classify_intent("缓存测试问题？")
    check("classify_cache_hit", len(calls) == 1 and a == b,
          f"calls={len(calls)} a={a} b={b}")

    # 4) compact 提示词：Dify 应用里已有稳定提示词，代码只发请求正文
    seen = []
    g.DIFY_CFG.update({
        "backend": "dify", "classify_backend": "dify", "enabled": True,
        "base_url": "https://api.dify.ai/v1", "api_key": "stub",
        "classify_prompt_mode": "compact", "classify_timeout_seconds": 8,
        "classify_slow_seconds": 100, "classify_fail_threshold": 99,
    })
    g._DIFY_CLASSIFY_FAILS = 0
    g._DIFY_CLASSIFY_OPEN_UNTIL = 0.0
    g.dify_chat = lambda q, conversation_id="", user=None, timeout=None: (
        seen.append((q, timeout)) or '{"type":"chat"}')
    g._intent_llm_for_classify = orig_llm_for_classify
    g._intent_llm_for_classify("SYSTEM-PROMPT", "CONTENT-ONLY")
    check("compact_payload", seen and seen[0][0] == "CONTENT-ONLY"
          and seen[0][1] == 8, f"seen={seen}")

    # 5) 慢调用也计入熔断
    g.DIFY_CFG.update({
        "classify_slow_seconds": 0.01,
        "classify_fail_threshold": 2,
        "classify_fail_cooldown": 60,
    })
    g._DIFY_CLASSIFY_FAILS = 0
    g._DIFY_CLASSIFY_OPEN_UNTIL = 0.0
    g.dify_chat = lambda q, conversation_id="", user=None, timeout=None: (
        time.sleep(0.03) or '{"type":"chat"}')
    g._intent_llm_for_classify("S", "C1")
    check("slow_1_no_trip", not g._dify_classify_tripped())
    g._intent_llm_for_classify("S", "C2")
    check("slow_2_trips", g._dify_classify_tripped(),
          f"fails={g._DIFY_CLASSIFY_FAILS}")
finally:
    g._intent_llm_for_classify = orig_llm_for_classify
    g.dify_chat = orig_dify
    g._CLASSIFY_CACHE.clear()
    g._CLASSIFY_CACHE.update(orig_classify_cache)
    g.INTENT_CTX.clear()
    g.INTENT_CTX.update(orig_ctx)
    g.DIFY_CFG.clear()
    g.DIFY_CFG.update(orig_dify_cfg)
    g._DIFY_CLASSIFY_FAILS = orig_fails
    g._DIFY_CLASSIFY_OPEN_UNTIL = orig_open

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
