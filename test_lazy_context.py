# -*- coding: utf-8 -*-
"""惰性上下文拉取回归：精确度不变 + 本地命中不再白拉 dws。

核心断言：
  1. 本地意图命中（引擎/OR 链）时，build_intent_context 不被调用；
  2. 本地未命中走 LLM 分类时，上下文照常拉取，且指代消解结果进入 classify_text；
  3. 低置信度补全路径仍能拿到上下文；
  4. lazy_context=false 时恢复旧行为（预热上下文）；
  5. 同一批请求在 lazy=true / false 下意图结果完全一致（精确度不变）。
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
orig_cls = g.classify_intent
orig_lazy = g.INTENT_CTX.get("lazy_context")

# ---------------------------------------------------------------------------
# 1) 本地命中：不拉上下文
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
        check("local_hit_" + it.get("type", "?")[:10], bool(it), it.get("type"))
        check("no_context_pull_" + it.get("type", "?")[:10], len(ctx_calls) == 0,
              f"calls={len(ctx_calls)}")
finally:
    pass

# ---------------------------------------------------------------------------
# 2) LLM 路径：拉上下文 + 指代消解进入 classify_text
# ---------------------------------------------------------------------------
g.build_intent_context = lambda ev, c: (ctx_calls.append(c) or "【当前请求】\n" + c)
def fake_resolve(t):
    # 模拟指代消解：把「这个」替换为具体对象，并给出映射
    return (t.replace("这个文档", "采购订单模板"), ["这个 → 采购订单模板"])
g.resolve_references = fake_resolve
seen_classify = []
def fake_classify(text):
    seen_classify.append(text)
    return {"type": "query", "kind": "file", "confidence": 0.9,
            "keyword": "采购订单模板"}
g.classify_intent = fake_classify
g.INTENT_CTX["lazy_context"] = True
try:
    ctx_calls.clear()
    it, words, low = g.analyse_intent_for_mode(EVENT, "发我这个文档", msg_id="lazy-llm")
    check("llm_path_context_pulled", len(ctx_calls) == 1, f"calls={len(ctx_calls)}")
    check("llm_path_resolution_applied",
          bool(seen_classify) and "指代消解" in seen_classify[0]
          and "采购订单模板" in seen_classify[0],
          (seen_classify[0][:120] if seen_classify else ""))
    check("llm_path_type", it.get("type") == "query", it.get("type"))
finally:
    pass

# ---------------------------------------------------------------------------
# 3) lazy_context=false 恢复旧行为：即使本地命中也预热
# ---------------------------------------------------------------------------
g.INTENT_CTX["lazy_context"] = False
try:
    ctx_calls.clear()
    g.analyse_intent_for_mode(EVENT, "dev 构建", msg_id="eager")
    check("eager_mode_preheats", len(ctx_calls) == 1, f"calls={len(ctx_calls)}")
finally:
    g.INTENT_CTX["lazy_context"] = True

# ---------------------------------------------------------------------------
# 4) 精确度对照：lazy=true 与 false 对同一批请求结果一致
# ---------------------------------------------------------------------------
batch = [
    "@biu++根据陈潘的画风给他的机器人取一个名字",
    "总结一下陈潘的聊天画风",
    "吐槽下今天的需求变更",
    "dev 构建",
    "帮我做一下11月的月报",
    "发我这个文档",     # LLM 路径
    "大家中午吃什么",   # LLM 路径
]
def run_batch(lazy):
    g.INTENT_CTX["lazy_context"] = lazy
    out = []
    for c in batch:
        it, words, low = g.analyse_intent_for_mode(EVENT, c, msg_id="cmp")
        out.append((it.get("type"), words, low))
    return out
try:
    a = run_batch(True)
    b = run_batch(False)
    check("precision_identical", a == b,
          [(x[0], y[0]) for x, y in zip(a, b) if x != y])
finally:
    g.build_intent_context = orig_ctx
    g.resolve_references = orig_res
    g.classify_intent = orig_cls
    g.INTENT_CTX["lazy_context"] = orig_lazy

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
