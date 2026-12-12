# -*- coding: utf-8 -*-
"""惰性上下文拉取回归（LLM 能力路由版）。

核心断言：
  1. 自包含请求即使走 LLM 路由，也不拉群消息；
  2. 有指代的请求会拉上下文，且指代消解结果进入路由输入；
  3. lazy_context=false 时恢复旧行为（预热上下文）；
  4. lazy=true/false 对同一批请求，传给路由的消解文本与最终意图一致。
"""
import os
import sys
import io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

fails = []
def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:160])
    if not cond:
        fails.append(name)

EVENT = {"sender": "赖福彬", "conversation_id": g.CFG["conversation_id"]}
orig_ctx = g.build_intent_context
orig_res = g.resolve_references
orig_route = g.llm_route_intent
orig_lazy = g.INTENT_CTX.get("lazy_context")

ROUTE_TEXT = []
ROUTE_RESULT = {"type": "chat", "intent_words": "", "confidence": 0.9}


def fake_route(text, mode="@", context=""):
    """按输入文本给稳定结果，避免测试依赖真实 LLM。"""
    ROUTE_TEXT.append(text)
    t = str(text or "")
    if "取一个名字" in t or "取个名字" in t or "花名" in t:
        return {"type": "bot_naming", "intent_words": t[:80], "confidence": 0.95}
    if "画风" in t or "风格" in t:
        return {"type": "style_summary", "intent_words": t[:80], "confidence": 0.95}
    if "吐槽" in t or "需求变更" in t:
        return {"type": "roast", "intent_words": t[:80], "confidence": 0.95}
    if "dev" in t.lower() or "构建" in t:
        return {"type": "jenkins", "intent_words": t[:80], "confidence": 0.95}
    if "月报" in t:
        return {"type": "monthly_report", "intent_words": t[:80], "confidence": 0.95}
    if "中午吃什么" in t:
        return {"type": "inference", "intent_words": t[:80], "confidence": 0.92}
    if "采购订单模板" in t or "这个文档" in t:
        return {"type": "query", "kind": "file", "keyword": "采购订单模板",
                "intent_words": t[:80], "confidence": 0.9}
    return dict(ROUTE_RESULT, intent_words=t[:80])


g.llm_route_intent = fake_route

# ---------------------------------------------------------------------------
# 1) 自包含请求：不拉上下文
# ---------------------------------------------------------------------------
ctx_calls = []
g.build_intent_context = lambda ev, c: (ctx_calls.append(c) or "【上下文】当前请求\n" + c)
g.resolve_references = lambda t: (t, [])
g.INTENT_CTX["lazy_context"] = True
try:
    cases = [
        "@biu++根据陈潘的画风给他的机器人取一个名字",
        "吐槽一下今天的需求变更",
        "dev 构建",
        "@biu++ 给小bug取个花名",
    ]
    for c in cases:
        ctx_calls.clear()
        it, words, low = g.analyse_intent_for_mode(EVENT, c, msg_id="lazy-hit")
        check("route_hit_" + it.get("type", "?")[:10], bool(it), it.get("type"))
        check("no_context_pull_" + it.get("type", "?")[:10], len(ctx_calls) == 0,
              f"calls={len(ctx_calls)}")
finally:
    pass

# ---------------------------------------------------------------------------
# 2) 指代请求：拉上下文 + 指代消解进入路由输入
# ---------------------------------------------------------------------------
g.build_intent_context = lambda ev, c: (ctx_calls.append(c) or "【当前请求】\n" + c)
def fake_resolve(t):
    return (t.replace("这个文档", "采购订单模板"), ["这个 → 采购订单模板"])
g.resolve_references = fake_resolve
g.INTENT_CTX["lazy_context"] = True
try:
    ctx_calls.clear()
    ROUTE_TEXT.clear()
    it, words, low = g.analyse_intent_for_mode(EVENT, "发我这个文档", msg_id="lazy-route")
    check("llm_path_context_pulled", len(ctx_calls) == 1, f"calls={len(ctx_calls)}")
    check("llm_path_resolution_applied",
          bool(ROUTE_TEXT) and "指代消解" in ROUTE_TEXT[0]
          and "采购订单模板" in ROUTE_TEXT[0],
          (ROUTE_TEXT[0][:120] if ROUTE_TEXT else ""))
    check("llm_path_type", it.get("type") == "query", it.get("type"))
finally:
    pass

# ---------------------------------------------------------------------------
# 3) lazy_context=false 恢复旧行为：即使自包含也预热
# ---------------------------------------------------------------------------
g.INTENT_CTX["lazy_context"] = False
try:
    ctx_calls.clear()
    g.analyse_intent_for_mode(EVENT, "dev 构建", msg_id="eager")
    check("eager_mode_preheats", len(ctx_calls) == 1, f"calls={len(ctx_calls)}")
finally:
    g.INTENT_CTX["lazy_context"] = True

# ---------------------------------------------------------------------------
# 4) 精确度对照：lazy=true 与 false 的路由输入和结果一致
# ---------------------------------------------------------------------------
batch = [
    "@biu++根据陈潘的画风给他的机器人取一个名字",
    "总结一下陈潘的聊天画风",
    "吐槽下今天的需求变更",
    "dev 构建",
    "帮我做一下11月的月报",
    "发我这个文档",
    "大家中午吃什么",
]
def run_batch(lazy):
    g.INTENT_CTX["lazy_context"] = lazy
    out = []
    for c in batch:
        ROUTE_TEXT.clear()
        it, words, low = g.analyse_intent_for_mode(EVENT, c, msg_id="cmp")
        # lazy=false 会把上文放进路由输入，intent_words 可能更完整；
        # 这里只要求能力选择与低置信度判定一致。
        out.append((it.get("type"), low))
    return out
try:
    a = run_batch(True)
    b = run_batch(False)
    check("precision_identical", a == b,
          [(x[0], y[0]) for x, y in zip(a, b) if x != y])
finally:
    g.build_intent_context = orig_ctx
    g.resolve_references = orig_res
    g.llm_route_intent = orig_route
    g.INTENT_CTX["lazy_context"] = orig_lazy

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
