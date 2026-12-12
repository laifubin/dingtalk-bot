# -*- coding: utf-8 -*-
"""普通聊天使用更低的置信度门控，避免短句 @ 提问被误判为「没听懂」。

实测依据 2026-12-12：Dify 已修复并返回正确 chat 意图，但 '@biu++ 你觉得呢'
置信度只有 0.4，低于统一 0.5 门槛，导致只反问不回答。聊天类不执行动作，
0.35 以上直接回答更安全；执行类仍保持 0.5。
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


orig_classify = g.classify_intent
orig_route = g.llm_route_intent
route_result = {"type": "chat", "confidence": 0.4, "intent_words": "继续聊"}
g.llm_route_intent = lambda text, mode="@", context="": dict(route_result)
orig_ctx = dict(g.INTENT_CTX)
orig_context = g.build_intent_context
orig_resolve = g.resolve_references
orig_send = g.send_webhook
sent = []

g.send_webhook = lambda text, at_user_ids=None: (sent.append(text) or True)
g.build_intent_context = lambda event, content: content
g.resolve_references = lambda text: (text, [])
g.INTENT_CTX.update({
    "confidence_gate": True,
    "confidence_threshold": 0.5,
    "confidence_threshold_chat": 0.35,
    "low_conf_reasoning": False,
    "engine_enabled": False,
    "lazy_context": True,
})

try:
    route_result = {
        "type": "chat", "confidence": 0.4, "intent_words": "继续聊"}
    intent, words, low = g.analyse_intent_for_mode(
        {"sender": "测试用户"}, "@biu++ 你觉得呢", msg_id="chat-low",
        low_conf_ask=True, requester_at_ids=[])
    check("chat_conf_0.4_not_low_conf", low is False, f"low={low} type={intent.get('type')}")
    check("chat_no_clarify_sent", not sent, f"sent={len(sent)}")
    check("chat_words_kept", "继续聊" in words, words)

    route_result = {
        "type": "websearch", "confidence": 0.4, "intent_words": "搜一下"}
    sent.clear()
    intent, words, low = g.analyse_intent_for_mode(
        {"sender": "测试用户"}, "帮我查点东西", msg_id="search-low",
        low_conf_ask=True, requester_at_ids=[])
    check("action_conf_0.4_still_low_conf", low is True, f"low={low} type={intent.get('type')}")
    check("action_clarify_sent", len(sent) == 1, f"sent={len(sent)}")

    route_result = {
        "type": "chat", "confidence": 0.2, "intent_words": "继续聊"}
    sent.clear()
    intent, words, low = g.analyse_intent_for_mode(
        {"sender": "测试用户"}, "嗯", msg_id="chat-very-low",
        low_conf_ask=True, requester_at_ids=[])
    check("chat_conf_0.2_still_low_conf", low is True, f"low={low}")
finally:
    g.classify_intent = orig_classify
    g.llm_route_intent = orig_route
    g.INTENT_CTX.clear()
    g.INTENT_CTX.update(orig_ctx)
    g.build_intent_context = orig_context
    g.resolve_references = orig_resolve
    g.send_webhook = orig_send

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
