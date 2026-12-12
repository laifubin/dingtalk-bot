# -*- coding: utf-8 -*-
"""多意图路由回归：一句话多个独立问题必须逐条选择并逐条执行。

覆盖：
  1. LLM 输出 intents 数组时，路由器归一化每个子意图；
  2. 旧的单 type 输出保持兼容；
  3. 子意图里有未知 type 时整体拒绝，交给兜底链；
  4. analyse_intent_for_mode 把 _multi_intents 带到执行层；
  5. _process_event_impl 按序执行每个子意图（stub 掉外部依赖）。
"""
import os
import sys
import io
import json

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402
from llm_capability_router import CapabilityRouter, RouteError  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:180])
    if not cond:
        fails.append(name)


def make_router(answer):
    calls = []

    def llm(messages, **kw):
        calls.append(messages)
        return answer

    return CapabilityRouter(llm, cache_seconds=0), calls


# ---------------------------------------------------------------------------
# 1) 多意图解析 + 槽位归一化 + 置信度取最弱
# ---------------------------------------------------------------------------
raw = json.dumps({
    "intents": [
        {"type": "personal_info", "confidence": 0.9,
         "intent_words": "查询张三是哪个部门的",
         "person": "张三", "persons": ["张三"], "question": "部门"},
        {"type": "websearch", "confidence": 0.6,
         "intent_words": "搜索上海明天的天气",
         "keyword": "上海 明天 天气"},
    ],
    "confidence": 0.6,
    "intent_words": "张三哪个部门的？另外上海明天天气咋样",
}, ensure_ascii=False)
router, calls = make_router(raw)
out = router.route("张三哪个部门的？另外上海明天天气咋样")
subs = out.get("_multi_intents") or []
check("multi_parsed", out["type"] == "personal_info" and len(subs) == 2,
      [s.get("type") for s in subs])
check("multi_order", [s["type"] for s in subs] == ["personal_info", "websearch"], subs)
check("multi_slots", subs[0].get("person") == "张三"
      and subs[1].get("keyword") == "上海 明天 天气", subs)
check("multi_weakest_conf", out["confidence"] == 0.6, out["confidence"])
check("multi_full_words", "另外" in out["intent_words"], out["intent_words"])

# 单意图兼容
router, _ = make_router('{"type":"chat","confidence":0.9,"intent_words":"你好"}')
single = router.route("你好")
check("single_intent_compatible",
      single["type"] == "chat" and "_multi_intents" not in single, single)

# 子意图未知类型 -> 整体拒绝
bad = json.dumps({
    "intents": [
        {"type": "chat", "confidence": 0.9, "intent_words": "你好"},
        {"type": "not_a_capability", "confidence": 0.9, "intent_words": "坏意图"},
    ],
}, ensure_ascii=False)
router, _ = make_router(bad)
try:
    router.route("你好，顺便干点别的")
    check("bad_subtype_rejected", False, "should raise")
except RouteError as exc:
    check("bad_subtype_rejected", "unknown capability" in str(exc), str(exc))

# ---------------------------------------------------------------------------
# 2) 分析层：多意图结构穿过 analyse_intent_for_mode
# ---------------------------------------------------------------------------
orig_route = g.llm_route_intent
orig_cls = g.classify_intent
orig_ctx = dict(g.INTENT_CTX)
g.INTENT_CTX.update({"engine_enabled": False, "confidence_gate": False,
                     "lazy_context": True, "context_on_demand": True})
g.llm_route_intent = lambda text, mode="@", context="": {
    "type": "jenkins", "confidence": 0.6,
    "_multi_intents": [
        {"type": "jenkins", "confidence": 0.9, "intent_words": "查一下dev构建状态",
         "action": "status", "job": "dev"},
        {"type": "query", "confidence": 0.6, "kind": "file",
         "keyword": "员工手册", "intent_words": "把员工手册发我"},
    ],
    "intent_words": "查一下dev构建状态，顺便把员工手册发我",
}
g.classify_intent = lambda text: (_ for _ in ()).throw(
    AssertionError("路由命中后不应调用旧分类器"))
try:
    intent, words, low = g.analyse_intent_for_mode(
        {"sender": "测试用户"}, "查一下dev构建状态，顺便把员工手册发我",
        msg_id="multi-analyse", mode="@助手")
    subs = intent.get("_multi_intents") or []
    check("analyse_has_multi", [s["type"] for s in subs] == ["jenkins", "query"], subs)
    check("analyse_main_words", "顺便" in words, words)
finally:
    g.llm_route_intent = orig_route
    g.classify_intent = orig_cls
    g.INTENT_CTX.clear()
    g.INTENT_CTX.update(orig_ctx)

# ---------------------------------------------------------------------------
# 3) 执行层：两个子意图都真正执行（全部外部依赖 stub）
# ---------------------------------------------------------------------------
ORIG = {name: getattr(g, name) for name in (
    "maybe_reload_config", "resolve_user_id_by_open_id", "resolve_user_id_by_name",
    "is_bot_sender", "handle_media_message", "handle_webpage_summary",
    "handle_branch_merge_fast_path", "handle_relay_to_bot", "resolve_retry_content",
    "is_retry_quoted_instruction", "resolve_delegate_answer_content",
    "handle_companion_command", "handle_recall_command", "handle_follow_quoted",
    "analyse_intent_for_mode", "handle_jenkins_intent", "is_group_member_allowed",
    "query_files", "format_doc_links", "send_webhook", "send_webhook_markdown",
    "at_mention", "resolve_action_keyword",
)}
g.maybe_reload_config = lambda: False
g.resolve_user_id_by_open_id = lambda x: None
g.resolve_user_id_by_name = lambda x: None
g.is_bot_sender = lambda *a, **k: False
g.handle_media_message = lambda *a, **k: False
g.handle_webpage_summary = lambda *a, **k: False
g.handle_branch_merge_fast_path = lambda *a, **k: False
g.handle_relay_to_bot = lambda *a, **k: False
g.resolve_retry_content = lambda *a, **k: None
g.is_retry_quoted_instruction = lambda *a, **k: False
g.resolve_delegate_answer_content = lambda *a, **k: None
g.handle_companion_command = lambda *a, **k: None
g.handle_recall_command = lambda *a, **k: None
g.handle_follow_quoted = lambda *a, **k: False
g.at_mention = lambda *a, **k: ""
g.resolve_action_keyword = lambda kw, ev: kw
g.send_webhook = lambda *a, **k: True
g.send_webhook_markdown = lambda *a, **k: True
g.is_group_member_allowed = lambda e: True
g.query_files = lambda intent: ([{"name": "员工手册", "url": "http://example/doc"}], 1)
g.format_doc_links = lambda rows, kw: "员工手册：链接"

calls = []
g.handle_jenkins_intent = lambda *a, **k: calls.append("jenkins")
_orig_query_files = g.query_files
g.query_files = lambda intent: (calls.append("query") or _orig_query_files(intent))
g.analyse_intent_for_mode = lambda *a, **k: ({
    "type": "jenkins", "confidence": 0.6,
    "_multi_intents": [
        {"type": "jenkins", "confidence": 0.9, "intent_words": "查一下dev构建状态",
         "action": "status", "job": "dev"},
        {"type": "query", "confidence": 0.6, "kind": "file",
         "keyword": "员工手册", "intent_words": "把员工手册发我"},
    ],
    "intent_words": "查一下dev构建状态，顺便把员工手册发我",
}, "查一下dev构建状态，顺便把员工手册发我", False)
try:
    ev = {"message_id": "multi-exec", "sender": "测试用户",
          "content": "查一下dev构建状态，顺便把员工手册发我",
          "conversation_id": g.CFG.get("conversation_id")}
    g._process_event_impl(ev, {})
    check("both_intents_executed", calls == ["jenkins", "query"], calls)
finally:
    for name, value in ORIG.items():
        setattr(g, name, value)

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
