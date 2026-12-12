# -*- coding: utf-8 -*-
"""LLM 能力路由回归：功能分支由能力清单 + LLM 自主选择。

不依赖真实 LLM，所有模型调用都用 stub；重点验证：
  1. 提示词来自能力清单，而不是关键词/正则触发词；
  2. LLM 返回的类型与槽位被正确归一化并进入执行链；
  3. 未知类型/坏 JSON 会抛错，交给 analyse_intent_for_mode 兜底；
  4. 同义改写不再需要补关键词即可被路由到正确能力。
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


def make_router(answer, **kwargs):
    calls = []

    def llm(messages, **kw):
        calls.append((messages, kw))
        return answer

    return CapabilityRouter(llm, cache_seconds=0, **kwargs), calls


# ---------------------------------------------------------------------------
# 1) 能力清单进入提示词；旧 trigger 正则不进入提示词
# ---------------------------------------------------------------------------
router, calls = make_router('{"type":"chat","confidence":0.9,"intent_words":"hi"}')
messages = router.build_messages("随便聊聊", mode="代聊")
system = messages[0]["content"]
user = messages[1]["content"]
check("manifest_in_prompt", "when_not_to_use" in system and "bot_naming" in system
      and "jenkins" in system and "websearch" in system, len(system))
check("no_keyword_trigger_in_prompt",
      "吐槽|吐个槽" not in system and "(?:查|看|问)" not in system,
      "old trigger regex should not be in capability prompt")
check("mode_in_user", "代聊" in user, user[:80])

# ---------------------------------------------------------------------------
# 2) 同义改写：提示词里没有这个说法，但 LLM 选中后能被正常归一化
# ---------------------------------------------------------------------------
unseen_text = "把那档脱口秀里最逗的段落帮我接两句"
router, calls = make_router(json.dumps({
    "type": "roast",
    "confidence": 0.88,
    "intent_words": "接着用户的语气吐槽那段脱口秀里最好笑的地方",
    "topic": "那段脱口秀",
    "target": "",
}, ensure_ascii=False))
out = router.route(unseen_text, mode="@助手")
check("unseen_wording_routed", out["type"] == "roast", out)
check("slot_normalised", out["topic"] == "那段脱口秀" and out["target"] == "", out)
check("confidence_clamped", 0.0 <= out["confidence"] <= 1.0, out["confidence"])
check("llm_called_once", len(calls) == 1, len(calls))

# 代码围栏 + json 前缀也能解析
router, _ = make_router(
    '```json\n{"type":"websearch","confidence":0.91,'
    '"intent_words":"打探那家新店的价格","keyword":"那家新店 价格"}\n```')
out = router.route("那家新店什么价位")
check("fenced_json_parsed", out["type"] == "websearch"
      and out["keyword"] == "那家新店 价格", out)

# slots 嵌套输出也能拍平；query.kind 固定枚举
router, _ = make_router(json.dumps({
    "type": "query", "confidence": 0.9, "intent_words": "查一下上周群里聊的排期",
    "slots": {"kind": "MESSAGE", "keyword": "排期", "days": "7"},
}, ensure_ascii=False))
out = router.route("上周群里排期聊到哪了")
check("nested_slots_flattened", out["kind"] == "message"
      and out["keyword"] == "排期" and out["days"] == 7, out)

# Jenkins 中文字段归一化（语义字段修正，不引入分支判断）
router, _ = make_router(json.dumps({
    "type": "jenkins", "confidence": 0.93, "intent_words": "看看开发构建的状态",
    "action": "状态", "job": "开发", "number": "0",
}, ensure_ascii=False))
out = router.route("开发构建状态")
check("jenkins_slots_normalised", out["action"] == "status"
      and out["job"] == "dev" and out["number"] == 0, out)

# ---------------------------------------------------------------------------
# 3) 坏输出：未知类型/坏 JSON 必须抛 RouteError 让调用方兜底
# ---------------------------------------------------------------------------
router, calls = make_router('{"type":"not_a_real_capability","confidence":0.9}')
try:
    router.route("随便一句")
    check("unknown_type_rejected", False, "should raise")
except RouteError as exc:
    check("unknown_type_rejected", "unknown capability" in str(exc), str(exc))

router, _ = make_router("这不是 JSON")
try:
    router.route("随便一句")
    check("bad_json_rejected", False, "should raise")
except RouteError as exc:
    check("bad_json_rejected", "JSON" in str(exc), str(exc))

# ---------------------------------------------------------------------------
# 4) 缓存：同文只调用一次 LLM
# ---------------------------------------------------------------------------
calls = []
def cached_llm(messages, **kw):
    calls.append(1)
    return '{"type":"chat","confidence":0.9,"intent_words":"缓存路由"}'
cached = CapabilityRouter(cached_llm, cache_seconds=300)
first = cached.route("路由缓存测试？")
second = cached.route("路由缓存测试？")
check("router_cache_hit", len(calls) == 1 and first == second,
      f"calls={len(calls)}")

# ---------------------------------------------------------------------------
# 5) 接入 analyse_intent_for_mode：路由结果优先，旧分类器不参与
# ---------------------------------------------------------------------------
orig_route = g.llm_route_intent
orig_cls = g.classify_intent
orig_ctx = dict(g.INTENT_CTX)
orig_router_cfg = dict(g.CAPABILITY_ROUTER_CFG)
g.CAPABILITY_ROUTER_CFG.update({"enabled": True, "fallback_to_local": True})
g.INTENT_CTX.update({"engine_enabled": False, "confidence_gate": False,
                     "lazy_context": True, "context_on_demand": True})

route_seen = []
def fake_route(text, mode="@", context=""):
    route_seen.append(text)
    return {"type": "websearch", "keyword": "那家新开的小馆子",
            "intent_words": "查一下那家新开的小馆子有什么招牌菜",
            "confidence": 0.94}
g.llm_route_intent = fake_route
g.classify_intent = lambda text: (_ for _ in ()).throw(
    AssertionError("路由命中后不应调用旧分类器"))
try:
    intent, words, low = g.analyse_intent_for_mode(
        {"sender": "测试用户"}, "那家新开的小馆子有啥拿手的",
        msg_id="cap-router", mode="@助手")
    check("analyse_uses_router", intent.get("type") == "websearch", intent)
    check("analyse_keeps_slot", intent.get("keyword") == "那家新开的小馆子", intent)
    check("analyse_words", "招牌菜" in words, words)
    check("analyse_no_legacy_classify", len(route_seen) == 1, route_seen)
finally:
    g.llm_route_intent = orig_route
    g.classify_intent = orig_cls
    g.INTENT_CTX.clear()
    g.INTENT_CTX.update(orig_ctx)
    g.CAPABILITY_ROUTER_CFG.clear()
    g.CAPABILITY_ROUTER_CFG.update(orig_router_cfg)

# ---------------------------------------------------------------------------
# 6) 路由失败时回到旧链路，机器人不中断
# ---------------------------------------------------------------------------
g.INTENT_CTX.update({"engine_enabled": False, "confidence_gate": False,
                     "lazy_context": True, "context_on_demand": True})
g.llm_route_intent = lambda text, mode="@", context="": (_ for _ in ()).throw(
    RuntimeError("router down"))
g.classify_intent = lambda text: {
    "type": "chat", "confidence": 0.9, "intent_words": "兜底聊天"}
try:
    intent, words, low = g.analyse_intent_for_mode(
        {"sender": "测试用户"}, "随便聊聊", msg_id="cap-fallback")
    check("router_fallback_classify", intent.get("type") == "chat", intent)
finally:
    g.llm_route_intent = orig_route
    g.classify_intent = orig_cls
    g.INTENT_CTX.clear()
    g.INTENT_CTX.update(orig_ctx)

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
