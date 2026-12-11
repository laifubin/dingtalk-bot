# -*- coding: utf-8 -*-
"""声明式意图引擎回归测试。

覆盖用户要求的 6 点：
  1. 分句 + 整句双通道
  2. 声明式规格（新增场景一条 spec）
  3. 候选打分 + veto + priority 仲裁（顺序无关）
  4. 白名单由注册表导出
  5. 通用槽位抽取复用
  6. 决策链 trace 可回溯
"""
import os
import sys
import io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import intent_engine as ie  # noqa: E402

fails = []
def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:150])
    if not cond:
        fails.append(name)

# ---------------------------------------------------------------------------
# 1) 分句
# ---------------------------------------------------------------------------
clauses = ie.split_clauses("总结陈潘的画风。然后给机器人取个名字")
check("split_clauses", len(clauses) == 2, clauses)
check("split_keeps_whole_content", "画风" in clauses[0] and "取个名字" in clauses[1], clauses)

# ---------------------------------------------------------------------------
# 5) 通用槽位抽取
# ---------------------------------------------------------------------------
check("slot_person_from_pattern",
      ie.extract_person("根据陈潘的画风给他的机器人取个名字") == "陈潘",
      ie.extract_person("根据陈潘的画风给他的机器人取个名字"))
check("slot_person_from_at",
      ie.extract_person("@biu++根据李勇强的风格起名", ["biu++"]) == "李勇强",
      ie.extract_person("@biu++根据李勇强的风格起名", ["biu++"]))
check("slot_days", ie.extract_days("最近15天他的画风") == 15, ie.extract_days("最近15天他的画风"))
check("slot_count", ie.extract_count("来3张图片") == 3, ie.extract_count("来3张图片"))
check("slot_keyword", ie.extract_keyword("帮我查一下采购订单") != "", ie.extract_keyword("帮我查一下采购订单"))

# ---------------------------------------------------------------------------
# 2/3) 声明式注册 + veto/priority 仲裁（命名 vs 画像不再靠顺序）
# ---------------------------------------------------------------------------
def make_registry(order):
    reg = ie.IntentRegistry()
    reg.bot_names = ["biu++", "biubiubiu"]
    specs = {
        "style_summary": dict(
            triggers=[(r"画风|风格", 5), (r"总结|评价", 3)],
            vetoes=[r"取(?:个|一个|一)?名字|起名|命名"],
            slots={"person": lambda t: ie.extract_person(t, reg.bot_names)},
            priority=60,
            handler=lambda t, s: {"type": "style_summary", **s},
            actions=True),
        "bot_naming": dict(
            triggers=[(r"取(?:个|一个|一)?名字|起名|命名", 8), (r"画风|风格", 1.5)],
            requires=[r"取(?:个|一个|一)?名字|起名|命名"],
            slots={"person": lambda t: ie.extract_person(t, reg.bot_names)},
            priority=90,
            handler=lambda t, s: {"type": "bot_naming", **s},
            actions=True),
    }
    for k in order:
        ie.register_custom(reg, k, **specs[k])
    return reg

text = "@biu++根据陈潘的画风给他的机器人取一个名字"
for order in (["style_summary", "bot_naming"], ["bot_naming", "style_summary"]):
    reg = make_registry(order)
    a = reg.analyse(text)
    check(f"arbitration_order_{order[0]}",
          a.intent and a.intent.get("type") == "bot_naming",
          (a.intent, a.trace_text()[:100]))
    check(f"person_slot_{order[0]}",
          a.intent and a.intent.get("person") == "陈潘", a.intent)

# 纯画像仍能命中 style_summary
reg = make_registry(["bot_naming", "style_summary"])
a2 = reg.analyse("总结一下陈潘的聊天画风")
check("profile_still_style", a2.intent and a2.intent.get("type") == "style_summary",
      (a2.intent, a2.trace_text()[:100]))

# ---------------------------------------------------------------------------
# 1/6) 双通道：分句里的第二个动作不丢，trace 记录 multi_actions
# ---------------------------------------------------------------------------
reg = make_registry(["style_summary", "bot_naming"])
a3 = reg.analyse("先总结一下陈潘的画风。然后给机器人取个名字")
check("dual_channel_trace", any("clause[" in t for t in a3.trace), a3.trace[:6])
check("multi_actions_detected", a3.multi is True, (a3.multi, a3.trace_text()[:120]))

# ---------------------------------------------------------------------------
# 4) 白名单由注册表导出
# ---------------------------------------------------------------------------
check("all_types_from_registry", set(reg.all_types()) == {"style_summary", "bot_naming"},
      reg.all_types())
check("action_types_from_registry", reg.action_types() == {"style_summary", "bot_naming"},
      reg.action_types())

# ---------------------------------------------------------------------------
# 2) 新增场景：只加一条 spec，不改任何分发代码即可识别
# ---------------------------------------------------------------------------
reg2 = ie.IntentRegistry()
def housekeeping_handler(t, s):
    return {"type": "housekeeping", "topic": s.get("topic", ""), "confidence": 0.95}
ie.register_custom(
    reg2, "housekeeping",
    triggers=[(r"保洁|打扫卫生|大扫除", 8)],
    slots={"topic": lambda t: ie.extract_keyword(t)},
    priority=70, handler=housekeeping_handler, actions=True,
    desc="新场景示例：后勤保洁")
a4 = reg2.analyse("下午安排保洁打扫一下卫生")
check("new_scenario_one_spec", a4.intent and a4.intent.get("type") == "housekeeping",
      (a4.intent, a4.trace_text()[:100]))
check("new_scenario_in_whitelist", "housekeeping" in reg2.all_types(), reg2.all_types())

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
