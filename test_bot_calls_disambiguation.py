# -*- coding: utf-8 -*-
"""bot_calls 消歧回归：同时 @ 多机器人提问 ≠ 查询机器人指令。

事故 2026-12-11 16:25：
  '@小bug @智能小助手2 @biu++ 对于员工劳动合同关系转移这件事怎么看？'
  被引擎判成 bot_calls（旧触发词 @.{0,12}(?:机器人|助手) 匹配到
  @智能小助手），机器人答成「近期指令汇总」而非法律咨询观点。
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

reg = g.build_intent_registry()

# 1) 事故原句 + 变体：必须不再命中 bot_calls
not_calls = [
    "@小bug @智能小助手2 @biu++ 对于员工劳动合同关系转移这件事怎么看？",
    "@biu++ 对于员工劳动合同关系转移这件事怎么看？",
    "看到连着两条：第一条 @ 了我，第二条把我的名字去掉了——行，领会精神，话筒交给 @智能小助手2 和 @biu++",
    "@智能小助手2 你觉得呢",
    "@biu++ @小bug 你们俩周末干嘛",
]
for text in not_calls:
    a = reg.analyse(text)
    check("no_bot_calls", (a.intent or {}).get("type") != "bot_calls",
          repr(text[:34]) + " -> " + str((a.intent or {}).get("type")))

# 2) 真正的 bot_calls 句式必须仍命中
real_calls = [
    "昨天有人叫你做什么",
    "谁让我干的",
    "你被安排了啥",
    "这段时间大家让机器人做了什么",
    "有人 @ 你了吗",
]
for text in real_calls:
    a = reg.analyse(text)
    check("real_bot_calls", (a.intent or {}).get("type") == "bot_calls",
          repr(text[:30]) + " -> " + str((a.intent or {}).get("type")))

# 3) 端到端：LLM 能力路由给出 chat 后，不产生 bot_calls，也不走旧分类器
orig_ctx = g.build_intent_context
orig_res = g.resolve_references
orig_cls = g.classify_intent
orig_route = g.llm_route_intent
seen = []
g.build_intent_context = lambda ev, c: "CTX:" + c
g.resolve_references = lambda t: (t, [])
def fake_route(text, mode="@", context=""):
    seen.append(text)
    return {"type": "chat", "confidence": 0.9,
            "intent_words": "对劳动合同关系转移发表看法"}
g.llm_route_intent = fake_route
def fake_classify(text):
    raise AssertionError("路由已命中，不应该调用旧 LLM 分类")
g.classify_intent = fake_classify
try:
    ev = {"sender": "赖福彬", "conversation_id": g.CFG["conversation_id"]}
    text = "@小bug @智能小助手2 @biu++ 对于员工劳动合同关系转移这件事怎么看？"
    it, words, low = g.analyse_intent_for_mode(ev, text, msg_id="labor-e2e")
    check("e2e_not_bot_calls", it.get("type") != "bot_calls", it.get("type"))
    check("e2e_llm_route_used", len(seen) == 1,
          f"route calls={len(seen)}")
    check("e2e_words", "劳动合同" in words, words)
finally:
    g.build_intent_context = orig_ctx
    g.resolve_references = orig_res
    g.classify_intent = orig_cls
    g.llm_route_intent = orig_route

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
