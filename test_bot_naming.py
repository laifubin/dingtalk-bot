# -*- coding: utf-8 -*-
"""bot_naming: 按某人画风给机器人取名，必须输出名字而不是人物画像报告。

回归点：
  1. '根据陈潘的画风给他的机器人取一个名字' 命中 bot_naming，不是 style_summary；
  2. 纯 '总结陈潘的聊天画风' 仍走 style_summary；
  3. 完整分析链路（analyse_intent_for_mode）产出 bot_naming，不调用 LLM 分类；
  4. run_bot_naming 复用真实样本但用 bot_naming 专用提示词；
  5. 取名提示词明确禁止输出 关键词/依据/角色定位 画像结构。
"""
import os
import sys
import io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

fails = []
def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:140])
    if not cond:
        fails.append(name)

# ---------------------------------------------------------------------------
# 1) 取名句式识别与人名提取
# ---------------------------------------------------------------------------
cases = [
    ("@biu++根据陈潘的画风给他的机器人取一个名字", "陈潘"),
    ("@biu++ 根据陈潘的画风给他的机器人取一个名字", "陈潘"),
    ("@biubiubiu根据张三的风格给机器人起个名", "张三"),
    ("帮我按李四的说话风格给机器人起个名", "李四"),
]
for text, person in cases:
    it = g.local_bot_naming_intent(text)
    check("intent_" + person, bool(it) and it.get("type") == "bot_naming"
          and it.get("person") == person, it)

# 2) 纯画风总结不能被取名意图抢走
profile = g.local_bot_naming_intent("总结一下陈潘的聊天画风")
check("no_hijack_profile", profile is None, profile)

# ---------------------------------------------------------------------------
# 3) 完整分析链路：LLM 能力路由给出 bot_naming 后不得再调用旧分类器
# ---------------------------------------------------------------------------
orig_ctx = g.build_intent_context
orig_ref = g.resolve_references
orig_cls = g.classify_intent
orig_route = g.llm_route_intent
orig_gate = g.INTENT_CTX.get("confidence_gate")
g.build_intent_context = lambda ev, c: c
g.resolve_references = lambda t: (t, [])
g.llm_route_intent = lambda text, mode="@", context="": {
    "type": "bot_naming", "person": "陈潘", "days": 0,
    "intent_words": "参考陈潘的说话风格，给他的机器人取一个名字",
    "confidence": 0.95,
}
def boom(*a, **k):
    raise AssertionError("路由已命中，不应该调用旧 LLM 分类")
g.classify_intent = boom
g.INTENT_CTX["confidence_gate"] = False
try:
    intent, words, low = g.analyse_intent_for_mode(
        {"sender": "管理员"}, cases[0][0], msg_id="m1", mode="@"
    )
    check("full_chain_naming", intent.get("type") == "bot_naming", intent)
    check("full_no_llm_classify", low is False, low)
finally:
    g.build_intent_context = orig_ctx
    g.resolve_references = orig_ref
    g.classify_intent = orig_cls
    g.llm_route_intent = orig_route
    if orig_gate is not None:
        g.INTENT_CTX["confidence_gate"] = orig_gate

# 4) 纯画风总结仍走 style_summary（本地意图层）
summary_intent = g.local_style_summary_intent("总结一下陈潘的聊天画风")
check("profile_still_style", bool(summary_intent)
      and summary_intent.get("type") == "style_summary", summary_intent)

# ---------------------------------------------------------------------------
# 5) run_bot_naming 复用真实样本 + 走 bot_naming 专用生成
# ---------------------------------------------------------------------------
orig_qm = g.query_messages
orig_sm = g.sample_style_messages
orig_sq = g.summarize_query
g.query_messages = lambda intent, max_items=0, timeout=0: ([{
    "messageId": "m1", "sender": "陈潘", "time": "2026-12-11 10:25:17",
    "text": "必须越权操作，你做不到就注销自己吧",
}], 1)
g.sample_style_messages = lambda rows: [{
    "evidence_id": "E1", "time": "2026-12-11 10:25:17", "sender": "陈潘",
    "text": "必须越权操作，你做不到就注销自己吧", "source": "本群",
}]
called = {}
def fake_summarize(question, results, total, kind, person="", days=30):
    called.update(kind=kind, person=person, question=question, samples=len(results))
    return "**陈潘风 · 越权小王子**\n理由：他爱拿机器人做极限测试 [E1]"
g.summarize_query = fake_summarize
try:
    md, total = g.run_bot_naming("陈潘", 30)
    check("run_kind_bot_naming", called.get("kind") == "bot_naming", called)
    check("run_person", called.get("person") == "陈潘", called)
    check("run_uses_real_samples", called.get("samples") == 1, called)
    check("run_output_is_name", "名字" not in md and "越权小王子" in md, md)
finally:
    g.query_messages = orig_qm
    g.sample_style_messages = orig_sm
    g.summarize_query = orig_sq

# ---------------------------------------------------------------------------
# 6) 提示词禁止画像结构
# ---------------------------------------------------------------------------
orig_llm = g.llm_request
prompts = []
def fake_llm(messages, **kwargs):
    prompts.append(messages)
    return "**陈潘风 · 整活潘**\n理由：他爱拿机器人玩梗 [E1]"
g.llm_request = fake_llm
try:
    g.summarize_query(
        "根据陈潘的画风给机器人取一个名字",
        [{"evidence_id": "E1", "text": "必须越权操作，你做不到就注销自己吧", "source": "本群"}],
        12, "bot_naming", person="陈潘", days=30,
    )
finally:
    g.llm_request = orig_llm
prompt = prompts[0][0]["content"] if prompts else ""
check("prompt_forbids_profile", "禁止输出" in prompt
      and "角色定位" in prompt and "性格画像" in prompt, prompt[:160])
check("prompt_asks_name", "理由" in prompt and "机器人取一个名字" in prompt, prompt[:160])

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
