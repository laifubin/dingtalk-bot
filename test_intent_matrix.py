# -*- coding: utf-8 -*-
"""意图分类场景矩阵自测（大规模正例/反例/歧义/边界）。

目的：在改代码之前，用真实口径（引擎 reg.analyse 的输出，即实际决策层）
批量验证意图识别，暴露误判/漏判，再据此优化。

覆盖：
  A. 每个已注册意图的典型正例
  B. 中文口语变体（同义、省略、无标点、加 @ 前缀）
  C. 交叉歧义（取名 vs 画像、吐槽 vs 画像、bot_calls vs 提问、多@）
  D. 应回落到 LLM 的场景（chat/query/websearch/法律咨询），不得被本地误抢
  E. 边界与噪声（空消息、纯 @、表情、超长、特殊字符）
"""
import os
import sys
import io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

fails = []
stats = {"pass": 0, "fail": 0}

def check(group, name, cond, detail=""):
    if cond:
        stats["pass"] += 1
    else:
        stats["fail"] += 1
        fails.append(f"{group}/{name}")
        print(f"FAIL {group}/{name} {detail}")

reg = g.build_intent_registry()

def engine_type(text):
    a = reg.analyse(text)
    return (a.intent or {}).get("type")

# ---------------------------------------------------------------------------
# A. 每个意图的典型正例
# ---------------------------------------------------------------------------
POSITIVE = {
    "bot_naming": [
        "给陈潘的机器人取个名字",
        "根据陈潘的画风给他的机器人取一个名字",
        "@biu++ 给小bug取个花名",
        "帮张三的助手起个外号",
        "按李勇强的说话风格想个绰号",
    ],
    "style_summary": [
        "总结一下陈潘的聊天画风",
        "评价一下张三的风格",
        "分析李四的性格",
        "说说王五的说话习惯",
    ],
    "roast": [
        "吐槽一下今天的需求变更",
        "吐个槽，这 bug 太离谱了",
        "需求又变了，槽点满满",
    ],
    "jenkins": [
        "dev 构建",
        "test 状态",
        "dev构建",
        "查一下构建状态",
    ],
    "monthly_report": [
        "帮我做一下11月的月报",
        "生成月度总结",
        "出一份张三的工作总结",
    ],
    "calendar": [
        "帮我建个明天的日程",
        "查查明天的日程",
        "今天有什么会议",
        "本周有哪些会",
    ],
    "bot_calls": [
        "昨天有人叫你做什么",
        "谁让我干的",
        "你被安排了啥",
        "这段时间大家让机器人做了什么",
    ],
}
for typ, texts in POSITIVE.items():
    for i, t in enumerate(texts):
        got = engine_type(t)
        check("A-positive", f"{typ}[{i}]", got == typ, f"{t!r} -> {got}")

# ---------------------------------------------------------------------------
# B. 中文口语变体：加机器人 @ 前缀、去标点、同义替换
# ---------------------------------------------------------------------------
VARIANTS = [
    ("@biu++ 给陈潘的机器人取个名字", "bot_naming"),
    ("@biubiubiu 根据张三画风给机器人起名", "bot_naming"),
    ("总结一下陈潘画风", "style_summary"),
    ("@biu++ 评价一下李四的风格", "style_summary"),
    ("@biu++ 吐槽下这需求", "roast"),
    ("@biu++ dev 构建", "jenkins"),
    ("@biu++ 11月月报", "monthly_report"),
]
for t, want in VARIANTS:
    got = engine_type(t)
    check("B-variant", want + ":" + t[:16], got == want, f"{t!r} -> {got} (want {want})")

# ---------------------------------------------------------------------------
# C. 交叉歧义：这是历次事故的高发区
# ---------------------------------------------------------------------------
AMBIGUOUS = [
    # 取名必须压过画像（bot_naming priority 90 > style_summary 60 + veto）
    ("根据陈潘的画风给他的机器人取个名字", "bot_naming"),
    ("按张三的风格给机器人起个外号", "bot_naming"),
    ("总结陈潘的画风。然后给机器人取个名字", "bot_naming"),
    # 画像不能被取名词误抢
    ("总结一下陈潘的聊天画风", "style_summary"),
    ("分析一下陈潘这个人的风格", "style_summary"),
    # 吐槽 vs 画像
    ("吐槽一下今天的画风", "roast"),
    ("说说今天的槽点", "roast"),
    # 多 @ 提问不得误判为 bot_calls（16:25 事故）
    ("@小bug @智能小助手2 @biu++ 对于员工劳动合同关系转移这件事怎么看？", None),
    ("看到连着两条：话筒交给 @智能小助手2 和 @biu++", None),
    ("@biu++ @小bug 你们俩周末干嘛", None),
    # 单纯 @ 机器人提问不是 bot_calls
    ("@智能小助手2 你觉得呢", None),
]
for t, want in AMBIGUOUS:
    got = engine_type(t)
    check("C-ambiguous", t[:20], (got == want) if want else (got != "bot_calls"),
          f"{t!r} -> {got} (want {want})")

# ---------------------------------------------------------------------------
# D. 应回落 LLM：本地引擎不得误抢（这些应该 None）
# ---------------------------------------------------------------------------
FALLTHROUGH = [
    "公司今年的营收数据是多少",
    "报销审批流程是怎么规定的",
    "研发部的负责人是谁",
    "大家中午吃什么",
    "帮我查一下这个月的考勤",
    "把这个文件发到群里",
    "解释一下这段代码",
    # 日历是只读的，创建/取消类操作不应被 calendar 意图误抢
    "约个会议",
    "帮我创建个会议",
]
for t in FALLTHROUGH:
    got = engine_type(t)
    check("D-fallthrough", t[:18], got is None, f"{t!r} -> {got} (want None)")

# D2. P1 新增高精度本地预分类：这些不再回落 LLM，但仍走各自执行链
FAST_LOCAL = [
    ("对于员工劳动合同关系转移这件事怎么看？", "chat"),
    ("你怎么看最近的价格战", "chat"),
    ("上海今天天气怎么样", "websearch"),
]
for t, want in FAST_LOCAL:
    got = engine_type(t)
    check("D2-fast-local", t[:18], got == want, f"{t!r} -> {got} (want {want})")

# ---------------------------------------------------------------------------
# E. 边界与噪声：不应崩溃
# ---------------------------------------------------------------------------
EDGE = ["", "   ", "@biu++", "???", "😂", "a" * 500, "@" * 20, "给取个名字", "画风"]
for t in EDGE:
    try:
        got = engine_type(t)
        check("E-edge", repr(t[:10]), True, f"-> {got}")
    except Exception as exc:
        check("E-edge", repr(t[:10]), False, f"CRASH {type(exc).__name__}: {exc}")

# ---------------------------------------------------------------------------
# F. 引擎 vs 本地 handler 一致性：local 能认的，引擎绝不漏判
#    这次自测暴露过「分析李四的性格」「明天几场会议」两处引擎漏判，
#    固化检查防止改了 local 正则忘改引擎 triggers（两处维护的历史痛点）。
# ---------------------------------------------------------------------------
_HANDLERS = {
    "style_summary": g.local_style_summary_intent,
    "roast": g.local_roast_intent,
    "bot_naming": g.local_bot_naming_intent,
    "calendar": g.local_calendar_intent,
    "jenkins": g.local_jenkins_intent,
    "monthly_report": g.local_monthly_report_intent,
}
COVERAGE_PROBES = [
    "评价张三", "点评一下李四", "说说王五的为人", "聊天画风",
    "吐槽一下需求", "吐个槽", "这个 bug 太离谱", "可笑之处",
    "给它取个名", "帮机器人想个称号", "根据陈潘画风取名",
    "查查日程", "今天有什么会", "明天几场会议", "本周的日程",
    "构建一下", "dev构建", "test状态", "jenkins构建",
    "11月月报", "月度总结", "工作总结",
    "昨天有人叫你做什么", "谁安排的",
]
for t in COVERAGE_PROBES:
    local_hit = None
    for _name, _fn in _HANDLERS.items():
        try:
            if _fn(t):
                local_hit = _name
                break
        except Exception:
            pass
    if local_hit:
        got = engine_type(t)
        check("F-coverage", t[:18], bool(got),
              f"local={local_hit} but engine={got} (engine gap)")

print(f"TOTAL pass={stats['pass']} fail={stats['fail']}")
if fails:
    print("FAILED CASES:")
    for f in fails:
        print("  -", f)
print("RESULT:", "ALL PASS" if not fails else f"FAILED {len(fails)}")
sys.exit(0 if not fails else 1)
