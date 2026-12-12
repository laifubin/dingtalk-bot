# -*- coding: utf-8 -*-
"""模型身份询问不能落进「有依据推测」分支。

事故原句 2026-12-12：@biu++ 你是什么模型
虽然意图分类是 chat，但下游 `is_inference_question()` 被
「使用的是什么模型」里的 `用…什么` 命中，转而查群消息做推测。
这里验证模型询问一律不进 inference，真正的推测问题不受影响。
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


MODEL_CASES = [
    "你是什么模型",
    "@biu++ 你是什么模型",
    "询问助手使用的是什么模型",
    "你现在用的是什么模型",
    "底层调用的是哪个模型",
    "你是什么模型，怎么这么烂",
]
INFERENCE_CASES = [
    "大家中午吃什么",
    "昨天吃了什么鱼",
    "谁今天休息",
    "最近喜欢喝什么",
]

for text in MODEL_CASES:
    check("model_not_inference", not g.is_inference_question(text), text)
    check("model_detected", g.is_model_question(text), text)

for text in INFERENCE_CASES:
    check("real_inference_kept", g.is_inference_question(text), text)

orig_classify = g.classify_intent
orig_route = g.llm_route_intent
orig_context = g.build_intent_context
orig_resolve = g.resolve_references
orig_ctx = dict(g.INTENT_CTX)

g.INTENT_CTX.update({
    "engine_enabled": False,
    "lazy_context": True,
    "confidence_gate": True,
    "confidence_threshold": 0.5,
    "confidence_threshold_chat": 0.35,
    "low_conf_reasoning": False,
})
g.classify_intent = lambda text: {
    "type": "chat", "confidence": 0.95, "intent_words": text}
g.llm_route_intent = lambda text, mode="@", context="": {
    "type": "chat", "confidence": 0.95, "intent_words": text}
g.build_intent_context = lambda event, content: content
g.resolve_references = lambda text: (text, [])

try:
    intent, words, low = g.analyse_intent_for_mode(
        {"sender": "测试用户"}, "你是什么模型", msg_id="model-q",
        low_conf_ask=True, requester_at_ids=[])
    check("intent_not_inference", intent.get("type") != "inference",
          f"type={intent.get('type')}")
    check("not_low_conf", low is False, f"low={low}")

    answer = g.ask_llm("你是什么模型", "测试用户")
    check("model_self_answer",
          "模型" in (answer or "") and g.current_model_name() in (answer or ""),
          (answer or "")[:140])
finally:
    g.classify_intent = orig_classify
    g.llm_route_intent = orig_route
    g.build_intent_context = orig_context
    g.resolve_references = orig_resolve
    g.INTENT_CTX.clear()
    g.INTENT_CTX.update(orig_ctx)

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
