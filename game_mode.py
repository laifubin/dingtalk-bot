#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""群聊游戏模式（owner 2026-12-15，同日按评审意见重构为机器人当裁判）。

三种轻量多人游戏：成语接龙 / 猜数字 / 脑筋急转弯抢答。

设计要点：
  * 机器人全权当裁判：出题（猜数字随机出题、脑筋急转弯内置题库）、判定
    合规/对错、宣布胜负与计分。发起人只负责开局，不再人工裁决。
  * 答案绝不公开：猜数字答案由 random 生成、只存 game_state.json；脑筋
    急转弯标准答案也只在判对后揭晓。不接受群消息里指定答案。
  * 开局即发完整规则（RULES），并同步进 /游戏 帮助 与 /帮助 游戏。
  * 防重复开局：同群已有活跃游戏（同玩法或不同玩法）一律拒绝覆盖。
  * 不做全群屏蔽：只有符合玩法形态的输入才进状态机，其它提问 fall
    through 回原链路；@ 本机器人视为向机器人提问，@ 本机器人以外的对象
    （其它机器人 / 群友）一律不进游戏引擎。
  * 状态按 conversation_id 隔离，idle TTL + 显式退出；并发 reply worker
    下用 RLock 串行化读写，原子落盘到 game_state.json。
  * 机器人不代发红包、不代做认错，只宣布「按规则由谁执行」。

命令（不要求 @ 机器人）：
  /游戏 成语接龙 [首个成语]      /游戏 猜数字
  /游戏 脑筋急转弯                /游戏 状态
  /游戏 帮助                      /游戏 结束
"""
from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE_DIR, "game_state.json")

try:
    with open(os.path.join(BASE_DIR, "config.json"), encoding="utf-8") as _f:
        GAME_CFG = json.load(_f).get("game") or {}
except Exception:
    GAME_CFG = {}

ENABLED = bool(GAME_CFG.get("enabled", True))
COMMAND = str(GAME_CFG.get("command") or "/游戏")
IDLE_TIMEOUT = max(60, int(GAME_CFG.get("idle_timeout_seconds", 600)))
MAX_TURNS = max(5, int(GAME_CFG.get("max_turns", 60)))
RIDDLE_ROUNDS = min(20, max(1, int(GAME_CFG.get("riddle_rounds", 5))))
ALLOW_NON_MENTION_INPUT = bool(GAME_CFG.get("allow_non_mention_input", True))
RIDDLE_SEEN_PATH = os.path.join(BASE_DIR, "game_riddle_seen.json")
# 近期出过的题不再抽（按群记忆）。默认 24 ≈ 连续 5 局不重题；
# 超过上限后回收最旧的一半，保证题库不会被 seen 永久锁死。
RIDDLE_SEEN_LIMIT = int(GAME_CFG.get("riddle_seen_limit", 24))

_LOCK = threading.RLock()
_STATE: Dict[str, Dict[str, Any]] = {}
_SEEN: Dict[str, List[str]] = {}          # cid -> 最近出过的题 id（尾部最新）

KINDS = {
    "idiom": "成语接龙",
    "guess": "猜数字",
    "riddle": "脑筋急转弯抢答",
}
_KIND_ALIASES = {
    "成语接龙": "idiom", "接龙": "idiom", "成语": "idiom", "idiom": "idiom",
    "猜数字": "guess", "猜数": "guess", "数字": "guess", "guess": "guess",
    "脑筋急转弯": "riddle", "急转弯": "riddle", "抢答": "riddle",
    "脑筋": "riddle", "riddle": "riddle",
}
_EXIT_WORDS = {"不玩了", "结束游戏", "不玩了算了", "收摊", "退出游戏", "散场"}
_IDIOM_RE = re.compile(r"^[\u4e00-\u9fff]{4}$")
_GUESS_RE = re.compile(r"^(?:我猜\s*)?(\d{1,3})$")
_CMD_RE = re.compile(r"^" + re.escape(COMMAND) + r"\s*(.*)$", re.I)
_PUNCT_RE = re.compile(r"[\s，。！？、；：,.!?~～…·]")

# 内置成语词典：idioms.txt 每行「成语<TAB>拼音」，拼音是 4 个无声调音节
# （空格分隔，如 yi xin yi yi）。提取自开源 chinese-xinhua 成语数据，
# 保留纯四字汉字条目；声调符号/数字声调已归一化，用于同音字接龙判定。
# 零 LLM 调用、O(1) 判定、可离线。
IDIOM_DICT_PATH = os.path.join(BASE_DIR, "idioms.txt")
_FALLBACK_IDIOMS = {
    "一心一意", "意气风发", "发扬光大", "大显身手", "手到擒来", "来日方长",
    "画龙点睛", "龙飞凤舞", "乱七八糟", "一心一德", "万事如意", "心想事成",
    "开门见山", "山清水秀", "秀外慧中", "中流砥柱", "画蛇添足", "足智多谋",
    "谋事在人", "人山人海", "海阔天空", "空前绝后", "后来居上", "上行下效",
    "效犬马力", "力大无穷", "无穷无尽", "尽善尽美", "美中不足", "足不出户",
}


def _load_idiom_dict():
    """Return (words, pinyin_map).  Lines without a TAB stay valid but have
    no pinyin, so they degrade to same-character-only matching."""
    words, pinyin = set(), {}
    try:
        with open(IDIOM_DICT_PATH, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                parts = ln.split("\t", 1)
                w = parts[0].strip()
                if w:
                    words.add(w)
                    if len(parts) > 1 and parts[1].strip():
                        pinyin[w] = parts[1].strip()
    except Exception:
        pass
    return words, pinyin


_words, _IDIOM_PINYIN = _load_idiom_dict()
_IDIOM_VALID = _words | _FALLBACK_IDIOMS
_IDIOM_BY_FIRST: Dict[str, List[str]] = {}
_IDIOM_BY_FIRST_PY: Dict[str, List[str]] = {}
for _w in _IDIOM_VALID:
    if len(_w) == 4:
        _IDIOM_BY_FIRST.setdefault(_w[0], []).append(_w)
    _py = _IDIOM_PINYIN.get(_w) or ""
    if _py:
        _head = _py.split()[0]
        _IDIOM_BY_FIRST_PY.setdefault(_head, []).append(_w)


def _is_real_idiom(word: str) -> bool:
    """只有词典收录的四字成语才算接上，任意四字词语不再判正确。"""
    w = str(word or "").strip()
    return bool(_IDIOM_RE.match(w) and w in _IDIOM_VALID)


def _idiom_syllables(word: str) -> List[str]:
    return (_IDIOM_PINYIN.get(str(word or "").strip()) or "").split()


def _idiom_first_pinyin(word: str) -> str:
    sy = _idiom_syllables(word)
    return sy[0] if sy else ""


def _idiom_last_pinyin(word: str) -> str:
    sy = _idiom_syllables(word)
    return sy[-1] if len(sy) == 4 else ""


def _state_last_pinyin(item: Dict[str, Any]) -> str:
    """末字读音从本局最后一个成语的拼音取，兼容未存读音的旧状态。"""
    for w in reversed(list(item.get("used") or [])):
        py = _idiom_last_pinyin(str(w))
        if py:
            return py
    return ""


def _idiom_can_continue(ch: str, py: str = "") -> bool:
    """该字（或同音字）开头是否还有可接的成语（用于避免死局）。"""
    if _IDIOM_BY_FIRST.get(str(ch or "")):
        return True
    return bool(py and _IDIOM_BY_FIRST_PY.get(py))


def _mentions_other_target(content: str) -> bool:
    """@ 本机器人以外的对象（其它机器人 / 群友）都不算游戏输入。

    clean 已由 _strip_mentions() 剥掉本机器人 token；这里只要还残留 @，
    就说明是「对某个具体对象说话」，不该被形态闸门吞成抢答 / 接龙 /
    猜数，应交回原链路做 relay / 正常问答。刻意不猜机器人名：群里实测
    出现过 @智能小助手2、@小bug、@Carter（邹京龙） 这类未登记在
    relay.bots 里的对象，配置别名表覆盖不全，通用 @ 形态才稳。
    """
    return "@" in str(content or "")

# 内置题库：稳定 id + 题目 + 标准答案（判对后才揭晓）+ 可接受答案关键词。
# 关键词判定零延迟、零 LLM 成本，且标准答案不会在开局时泄露、不写进游戏状态。
# owner 2026-12-15：原题库只有 8 题且固定 idx=0 顺序循环，多局必重；
# 现扩到 52 题并由 _pick_riddle() 随机抽取 + 按群持久化「近期已出题」去重。
RIDDLE_BANK: List[Dict[str, Any]] = [
    {"id": "r01", "q": "什么东西越洗越脏？", "a": "水", "accept": ["水", "清水"]},
    {"id": "r02", "q": "什么门永远关不上？", "a": "球门", "accept": ["球门"]},
    {"id": "r03", "q": "什么书买不到？", "a": "秘书", "accept": ["秘书", "遗书", "情书"]},
    {"id": "r04", "q": "什么东西有头无脚？", "a": "砖头", "accept": ["砖头", "木头", "石头"]},
    {"id": "r05", "q": "什么车寸步难行？", "a": "风车", "accept": ["风车", "停车"]},
    {"id": "r06", "q": "什么人一年只工作一天？", "a": "圣诞老人", "accept": ["圣诞老人", "耶诞老人"]},
    {"id": "r07", "q": "什么东西越热越爱出来？", "a": "汗", "accept": ["汗", "汗水"]},
    {"id": "r08", "q": "什么锁没有孔？", "a": "圆锁", "accept": ["圆锁", "连环锁", "密码锁"]},
    {"id": "r09", "q": "什么东西人们都不喜欢吃？", "a": "吃亏", "accept": ["吃亏", "亏本", "亏损"]},
    {"id": "r10", "q": "什么帽子不能戴在头上？", "a": "螺帽", "accept": ["螺帽", "螺丝帽", "螺母"]},
    {"id": "r11", "q": "什么牛不会吃草？", "a": "蜗牛", "accept": ["蜗牛", "铁牛"]},
    {"id": "r12", "q": "什么马不会跑？", "a": "木马", "accept": ["木马", "旋转木马"]},
    {"id": "r13", "q": "什么鱼不能吃？", "a": "木鱼", "accept": ["木鱼"]},
    {"id": "r14", "q": "什么虎不吃人？", "a": "壁虎", "accept": ["壁虎", "纸老虎", "马虎"]},
    {"id": "r15", "q": "什么蛋只能看不能吃？", "a": "脸蛋", "accept": ["脸蛋"]},
    {"id": "r16", "q": "什么东西越剪越大？", "a": "洞", "accept": ["洞口", "窟窿", "破洞"]},
    {"id": "r17", "q": "什么东西属于你，但别人用得比你多？", "a": "名字", "accept": ["名字", "姓名"]},
    {"id": "r18", "q": "什么东西打破了大家反而叫好？", "a": "纪录", "accept": ["纪录", "记录", "世界纪录"]},
    {"id": "r19", "q": "什么东西只能加不能减？", "a": "年龄", "accept": ["年龄", "岁数", "年纪"]},
    {"id": "r20", "q": "什么杯子不能装水？", "a": "奖杯", "accept": ["奖杯"]},
    {"id": "r21", "q": "什么布剪不断？", "a": "瀑布", "accept": ["瀑布"]},
    {"id": "r22", "q": "什么河没有水？", "a": "银河", "accept": ["银河", "星河"]},
    {"id": "r23", "q": "什么海没有鱼？", "a": "人海", "accept": ["人海", "火海", "辞海", "脑海"]},
    {"id": "r24", "q": "什么山不长树？", "a": "冰山", "accept": ["冰山"]},
    {"id": "r25", "q": "什么路不能走？", "a": "电路", "accept": ["电路", "思路", "门路", "套路", "财路"]},
    {"id": "r26", "q": "什么房不能住人？", "a": "心房", "accept": ["心房"]},
    {"id": "r27", "q": "什么床不能睡？", "a": "河床", "accept": ["河床", "车床", "苗床"]},
    {"id": "r28", "q": "什么针不能缝衣服？", "a": "指南针", "accept": ["指南针", "时针", "分针", "秒针"]},
    {"id": "r29", "q": "什么线剪不断？", "a": "视线", "accept": ["视线", "光线", "地平线"]},
    {"id": "r30", "q": "什么球不能踢？", "a": "眼球", "accept": ["眼球", "地球", "月球"]},
    {"id": "r31", "q": "什么花不能摘？", "a": "雪花", "accept": ["雪花", "火花", "浪花", "烟花"]},
    {"id": "r32", "q": "什么果子不能吃？", "a": "后果", "accept": ["后果", "苦果", "禁果"]},
    {"id": "r33", "q": "什么瓜不能吃？", "a": "傻瓜", "accept": ["傻瓜"]},
    {"id": "r34", "q": "什么米不能煮饭？", "a": "厘米", "accept": ["厘米", "毫米", "分米"]},
    {"id": "r35", "q": "什么酒不能喝？", "a": "碘酒", "accept": ["碘酒"]},
    {"id": "r36", "q": "什么东西天气越冷它越厚？", "a": "冰", "accept": ["冰层", "结冰", "冰块", "厚冰"]},
    {"id": "r37", "q": "什么东西有嘴不会说话？", "a": "茶壶", "accept": ["茶壶", "壶嘴"]},
    {"id": "r38", "q": "什么东西有眼看不见？", "a": "针眼", "accept": ["针眼", "针孔", "台风眼"]},
    {"id": "r39", "q": "什么东西有脚不会走？", "a": "桌子", "accept": ["桌子", "椅子", "凳子"]},
    {"id": "r40", "q": "什么东西有牙不能咬？", "a": "梳子", "accept": ["梳子", "锯子", "齿轮"]},
    {"id": "r41", "q": "什么东西白天看不见、晚上才出来？", "a": "星星", "accept": ["星星", "月亮", "星光"]},
    {"id": "r42", "q": "什么东西你一叫它它就破？", "a": "沉默", "accept": ["沉默", "寂静"]},
    {"id": "r43", "q": "什么东西越擦越小？", "a": "橡皮", "accept": ["橡皮", "橡皮擦"]},
    {"id": "r44", "q": "什么人始终不敢洗澡？", "a": "泥人", "accept": ["泥人", "纸人", "雪人"]},
    {"id": "r45", "q": "什么动物最没有方向感？", "a": "麋鹿（迷路）", "accept": ["麋鹿", "迷路"]},
    {"id": "r46", "q": "什么动物你打死了它却流了你的血？", "a": "蚊子", "accept": ["蚊子", "跳蚤", "虱子"]},
    {"id": "r47", "q": "一年四季都盛开的花是什么花？", "a": "塑料花", "accept": ["塑料花", "假花"]},
    {"id": "r48", "q": "什么东西比乌鸦更讨厌？", "a": "乌鸦嘴", "accept": ["乌鸦嘴"]},
    {"id": "r49", "q": "什么东西看不见摸不着，却能推倒大树？", "a": "风", "accept": ["大风", "风力", "狂风", "台风"]},
    {"id": "r50", "q": "什么东西越洗越少？", "a": "肥皂", "accept": ["肥皂", "香皂"]},
    {"id": "r51", "q": "什么鸡不会下蛋？", "a": "公鸡", "accept": ["公鸡", "雄鸡"]},
    {"id": "r52", "q": "什么数字倒过来还是一样？", "a": "8", "accept": ["8", "八", "0", "零"]},
]
_RIDDLE_BY_ID: Dict[str, Dict[str, Any]] = {e["id"]: e for e in RIDDLE_BANK}

_TTL_MIN = IDLE_TIMEOUT // 60
RULES = {
    "idiom": (
        "【规则·成语接龙｜我当裁判】\n"
        "- 目标：用上一个成语的**末字**接下一个**真成语**，"
        "**同字或同音字都算**（拼音相同、不计声调，按词库读音判定）。\n"
        f"- 参与：直接发四字成语即可，不用 @ 我；@ 我发纯四字成语也算接龙。"
        f"我按内置成语词典（{len(_IDIOM_VALID)} 条，带拼音）校验，"
        "**不是成语的四字词语不算接上**，只提示换一个（不算犯规）。"
        "@ 其它机器人或群友不算游戏输入。\n"
        "- 判定：首字既不同字也不同音、或不是四个汉字 → 我判犯规并点名；"
        "**本局说过的词不判犯规**，只提示换一个（继续接，不用发红包）。\n"
        "- 胜负：接上就继续；被判犯规或超时无人接上，按约定由对应的人"
        "发红包或认错一句（我不代发、不代做）。若某个字（含同音字）在词典里"
        "没有可接的成语，我直接宣布上一位获胜收摊，不让游戏卡死。\n"
        f"- 收摊：{COMMAND} 结束；{_TTL_MIN} 分钟没有有效接龙自动收摊，"
        "我宣布最后接上的人获胜。"
    ),
    "guess": (
        "【规则·猜数字｜我出题并当裁判】\n"
        "- 我在 **1~100** 里随机想一个数，**答案只有我知道**，不会发到群里。\n"
        "- 参与：直接发 1~100 的数字（或「我猜 50」），不用 @ 我。\n"
        "- 判定：我回「大了 / 小了 / 猜对了」并收窄范围；"
        "猜对即本局结束，猜对者得 1 分。\n"
        f"- 收摊：{COMMAND} 结束；{_TTL_MIN} 分钟没人猜自动收摊"
        "（收摊也不公布答案）。"
    ),
    "riddle": (
        "【规则·脑筋急转弯抢答｜我出题并当裁判】\n"
        f"- 我从 {len(RIDDLE_BANK)} 题的题库里随机出题，标准答案**不公开**；"
        f"共 {RIDDLE_ROUNDS} 题，大家直接发答案抢答（不用 @ 我）。\n"
        "- 判定：我按标准答案关键词判对错，答错就提示「不对，继续抢」，"
        "答对即揭晓答案、宣布得分并自动出下一题。\n"
        "- 不重题：本局不重复出题，近期出过的题也会避开（按群记忆），"
        "连续多局不会撞题。\n"
        f"- 计分：第一个答对的人得 1 分，{COMMAND} 状态 可查积分。\n"
        f"- 收摊：{COMMAND} 结束；{_TTL_MIN} 分钟没人答自动收摊。"
    ),
}


# ---------------------------------------------------------------------------
# 状态存取
# ---------------------------------------------------------------------------
def _load() -> Dict[str, Dict[str, Any]]:
    global _STATE
    if _STATE:
        return _STATE
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            _STATE = {str(k): v for k, v in data.items() if isinstance(v, dict)}
    except Exception:
        _STATE = {}
    return _STATE


def _save() -> None:
    import bot as g
    try:
        g.atomic_write_json(STATE_PATH, _STATE)
    except Exception as exc:
        g.log("WARN", f"game state save failed: {type(exc).__name__}: {exc}")


def active(cid: str) -> Optional[Dict[str, Any]]:
    """Return the live game for this group, purging expired ones."""
    cid = str(cid or "")
    if not cid:
        return None
    with _LOCK:
        state = _load()
        item = state.get(cid)
        if not item:
            return None
        if float(item.get("expires") or 0) < time.time():
            state.pop(cid, None)
            _save()
            import bot as g
            g.log("INFO", f"game expired cid={cid[:12]}… kind={item.get('kind')}")
            return None
        return item


def take_expired(cid: str) -> Optional[Dict[str, Any]]:
    """Pop and return an expired game so the caller can announce the result."""
    with _LOCK:
        state = _load()
        item = state.get(str(cid or ""))
        if item and float(item.get("expires") or 0) < time.time():
            state.pop(str(cid), None)
            _save()
            return item
    return None


def _expiry_notice(item: Dict[str, Any]) -> str:
    kind = item.get("kind")
    name = KINDS.get(kind, "游戏")
    head = f"【{name}·超时收摊】{_TTL_MIN} 分钟没有有效输入，本局自动结束。"
    if kind == "idiom":
        last = str(item.get("last_player") or "")
        if last:
            return (head + f"最后接上的是 {_at(last)}，"
                    f"**{_at(last)} 获胜**～ 想再玩 {COMMAND} 成语接龙 开局。")
    if kind == "guess":
        return head + "答案没有公布，想再玩 /游戏 猜数字 开局～"
    scores = item.get("scores") or {}
    if scores:
        rank = sorted(scores.items(), key=lambda x: -x[1])[:3]
        return head + "本局积分：" + "、".join(
            f"{_at(n)} {s} 分" for n, s in rank) + "。"
    return head


def _touch(cid: str, item: Dict[str, Any]) -> None:
    item["updated"] = time.time()
    item["expires"] = time.time() + IDLE_TIMEOUT
    _load()[str(cid)] = item
    _save()


def _send(text: str) -> None:
    import bot as g
    g.send_webhook(text)


def _at(name: str) -> str:
    """Plain-text @ (no userId needed): consistent with existing @小bug style."""
    return "@" + str(name or "").strip().lstrip("@")


def _log(msg: str) -> None:
    import bot as g
    g.log("INFO", "game " + msg)


def _is_admin(event: Dict[str, Any]) -> bool:
    import bot as g
    try:
        return bool(g.is_group_member_allowed(event))
    except Exception:
        return False


def _score_text(scores: Dict[str, Any]) -> str:
    if not scores:
        return ""
    rank = sorted(scores.items(), key=lambda x: -int(x[1] or 0))[:3]
    return "积分：" + "、".join(f"{_at(n)} {int(s)} 分" for n, s in rank) + "。"


# ---------------------------------------------------------------------------
# 谜语选题：随机抽取 + 按群持久化「近期已出题」去重
# ---------------------------------------------------------------------------
def _load_riddle_seen() -> Dict[str, List[str]]:
    global _SEEN
    if _SEEN:
        return _SEEN
    try:
        with open(RIDDLE_SEEN_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            _SEEN = {str(k): [str(x) for x in v]
                     for k, v in data.items() if isinstance(v, list)}
    except Exception:
        _SEEN = {}
    return _SEEN


def _save_riddle_seen() -> None:
    import bot as g
    try:
        g.atomic_write_json(RIDDLE_SEEN_PATH, _SEEN)
    except Exception as exc:
        g.log("WARN", f"game riddle seen save failed: {type(exc).__name__}: {exc}")


def _riddle_entry_by_id(rid: str) -> Optional[Dict[str, Any]]:
    """Look the entry up from the bank; standard answers never live in state."""
    return _RIDDLE_BY_ID.get(str(rid or ""))


def _pick_riddle(cid: str, exclude: Optional[List[str]] = None) -> Dict[str, Any]:
    """Random unseen riddle, persisted per conversation_id.

    Avoids ids used in this game (``exclude``) and recently used in this
    group (``seen``).  When the bank is nearly exhausted the oldest half of
    ``seen`` is recycled, so a long-running group can always continue.
    Must be called while holding _LOCK.
    """
    with _LOCK:
        seen = _load_riddle_seen()
        key = str(cid or "")
        used = list(seen.get(key) or [])
        extra = {str(x) for x in (exclude or [])}
        pool = [e for e in RIDDLE_BANK if e["id"] not in set(used) | extra]
        limit = min(len(RIDDLE_BANK) - 1, max(RIDDLE_ROUNDS, RIDDLE_SEEN_LIMIT))
        if not pool:
            # 题库接近耗尽：回收最旧的一半，仍保留最近的题做回避。
            used = used[max(1, len(used) // 2):]
            pool = [e for e in RIDDLE_BANK if e["id"] not in set(used) | extra]
        if not pool:
            pool = list(RIDDLE_BANK)
        entry = random.choice(pool)
        used.append(entry["id"])
        seen[key] = used[-limit:] if limit > 0 else []
        _save_riddle_seen()
        _log(f"riddle pick cid={key[:12]}… id={entry['id']} "
             f"seen={len(seen[key])} pool={len(pool)}")
        return entry


# ---------------------------------------------------------------------------
# 开局 / 结束 / 状态
# ---------------------------------------------------------------------------
def _brief_status(item: Dict[str, Any]) -> str:
    kind = item.get("kind")
    if kind == "idiom":
        return (f"当前要接「{item.get('last_char')}」或同音字开头的成语。"
                if item.get("last_char") else "等待发起人起头。")
    if kind == "guess":
        return f"当前范围 {item.get('low')}~{item.get('high')}，已猜 {item.get('guesses')} 次。"
    return f"当前题目：{str(item.get('question') or '')[:60]}"


def start_game(cid: str, kind: str, host: str, host_id: str = "",
               args: str = "") -> str:
    """Start a game.  Refuses to overwrite an active game in the same group."""
    kind = _KIND_ALIASES.get(str(kind or "").strip().lower(), "")
    if not kind:
        return (f"暂不支持这个玩法～目前有：{'、'.join(KINDS.values())}。"
                f"用 {COMMAND} 玩法名 开局，例如 {COMMAND} 猜数字")
    current = active(cid)
    if current:
        cur_name = KINDS.get(current.get("kind"), "游戏")
        if current.get("kind") == kind:
            return (f"【{KINDS[kind]}】这局还在进行中，不能重复开局～"
                    f"{_brief_status(current)}\n"
                    f"先看 {COMMAND} 状态，或 {COMMAND} 结束 收摊后再开。")
        return (f"当前群有进行中的【{cur_name}】，先 {COMMAND} 结束 收摊，"
                f"再开【{KINDS[kind]}】～（同一时间只跑一局）")
    with _LOCK:
        item: Dict[str, Any] = {
            "kind": kind,
            "host": str(host or ""),
            "host_id": str(host_id or ""),
            "started": time.time(),
            "updated": time.time(),
            "expires": time.time() + IDLE_TIMEOUT,
            "turn": 0,
            "players": [],
            "scores": {},
            "last_player": "",
        }
        detail = ""
        if kind == "idiom":
            item.update({"phase": "wait_first", "last_char": "", "used": []})
            first = str(args or "").strip()
            if (_is_real_idiom(first) and
                    _idiom_can_continue(first[-1], _idiom_last_pinyin(first))):
                item.update({"last_char": first[-1], "used": [first],
                             "phase": "answering", "start_idiom": first,
                             "last_player": str(host or "")})
                detail = (f"\n首词「{first}」，下一位请接"
                          f"「{first[-1]}」或同音字开头的成语～")
            elif first and not _is_real_idiom(first):
                detail = (f"\n「{first}」不是词典收录的成语，"
                          f"请发起人 {_at(host)} 换个真成语起头～")
            elif first:
                detail = (f"\n「{first}」末字「{first[-1]}」及同音字在词典里"
                          f"没有可接的成语，换个首词吧（例如 一心一意）～")
            else:
                detail = f"\n请发起人 {_at(host)} 直接发一个四字成语起头～"
        elif kind == "guess":
            # owner 2026-12-15 评审：绝不从群消息读取答案，群里所有人都
            # 看得见命令，出题人指定答案等于直接公布答案。答案只由机器人
            # 随机生成，仅存状态文件、永不回显。
            item.update({"answer": random.randint(1, 100), "low": 1,
                         "high": 100, "guesses": 0})
            detail = "\n数我已经想好了，直接发数字开猜吧～"
        else:  # riddle
            # owner 2026-12-15：不再固定 idx=0 顺序循环，随机抽 + 跨局去重。
            # 状态里只存题号 id 与题面；标准答案仍在题库里，判对后才揭晓。
            entry = _pick_riddle(cid)
            item.update({"phase": "answering", "riddle_id": entry["id"],
                         "question": entry["q"], "riddle_used": [entry["id"]],
                         "wrong": []})
            detail = f"\n第 1 题：{entry['q']}\n直接发答案抢答～"
        _touch(cid, item)
    _log(f"start cid={str(cid)[:12]}… kind={kind} host={host}")
    return (f"【{KINDS[kind]}·开局】发起人 {_at(host)}\n"
            f"{RULES[kind]}{detail}")


def end_game(cid: str, sender: str = "", force: bool = False) -> str:
    """End the game.  Only the host (or an admin/force) may stop it."""
    with _LOCK:
        item = active(cid)
        if not item:
            return "当前群没有正在进行的游戏～"
        if not force and sender and item.get("host") and sender != item.get("host"):
            return (f"这局是 {_at(item['host'])} 发起的，"
                    f"让发起人发 {COMMAND} 结束，或等 {_TTL_MIN} 分钟自动收摊～")
        _load().pop(str(cid), None)
        _save()
    _log(f"end cid={str(cid)[:12]}… kind={item.get('kind')} by={sender}")
    tail = _score_text(item.get("scores") or {})
    return f"【{KINDS.get(item.get('kind'), '游戏')}·收摊】{tail}想再玩随时 {COMMAND} 开局～"


def status_text(cid: str) -> str:
    item = active(cid)
    if not item:
        return (f"当前群没有正在进行的游戏。可用玩法：{'、'.join(KINDS.values())}；"
                f"{COMMAND} 玩法名 开局，{COMMAND} 帮助 看规则。")
    kind = item["kind"]
    left = max(0, int(float(item.get("expires") or 0) - time.time()))
    players = list(item.get("players") or [])
    base = (f"【{KINDS[kind]}】发起人 {_at(item.get('host'))}，"
            f"第 {int(item.get('turn') or 0)} 轮，剩余 {left // 60} 分钟，"
            f"参与 {len(players)} 人。\n{_brief_status(item)}")
    tail = _score_text(item.get("scores") or {})
    return base + ("\n" + tail if tail else "")


def rules_text(kind: str = "") -> str:
    """Full rules for /游戏 帮助."""
    kind = _KIND_ALIASES.get(str(kind or "").strip().lower(), "")
    if kind:
        return RULES[kind]
    return (f"【可用玩法与规则】{COMMAND} 玩法名 开局\n\n"
            + "\n\n".join(RULES[k] for k in ("idiom", "guess", "riddle"))
            + f"\n\n通用：{COMMAND} 状态 查进度，{COMMAND} 结束 收摊；"
              "游戏期间其它提问照常回答，不会屏蔽业务功能。")


# ---------------------------------------------------------------------------
# 形态闸门：决定「这条消息是不是游戏输入」
# ---------------------------------------------------------------------------
def _looks_like_input(item: Dict[str, Any], clean: str, mentioned: bool) -> bool:
    """Strict shape gate.  Everything else falls through to the normal chain."""
    kind = item.get("kind")
    if not clean or len(clean) > 80:
        return False
    if _CMD_RE.match(clean) or clean in _EXIT_WORDS:
        return False
    if kind == "guess":
        m = _GUESS_RE.match(clean)
        return bool(m and 1 <= int(m.group(1)) <= 100)
    if kind == "idiom":
        return bool(_IDIOM_RE.match(clean))
    if kind == "riddle":
        # 抢答默认是不 @ 机器人的短发言；@ 机器人视为向机器人提问
        return (not mentioned) and ALLOW_NON_MENTION_INPUT
    return False


# ---------------------------------------------------------------------------
# 三种游戏的一回合处理（全部由机器人判定）
# ---------------------------------------------------------------------------
def _add_player(item: Dict[str, Any], sender: str) -> None:
    players = list(item.get("players") or [])
    if sender not in players:
        players.append(sender)
    item["players"] = players


def _on_idiom(cid: str, item: Dict[str, Any], clean: str,
              sender: str) -> str:
    with _LOCK:
        word = clean
        if item.get("phase") == "wait_first":
            if sender != item.get("host"):
                return f"等发起人 {_at(item['host'])} 先起头～"
            if not _is_real_idiom(word):
                return (f"【成语接龙】{_at(sender)}「{word}」不是词典收录的成语，"
                        "换个真成语起头～（不算犯规）")
            if not _idiom_can_continue(word[-1], _idiom_last_pinyin(word)):
                return (f"【成语接龙】{_at(sender)}「{word}」末字「{word[-1]}」"
                        "及同音字在词典里没有可接的成语，换个首词吧～（不算犯规）")
            item.update({"last_char": word[-1], "used": [word],
                         "phase": "answering", "last_player": sender})
            _touch(cid, item)
            return (f"【成语接龙】首词「{word}」✅ 下一位请用"
                    f"「{word[-1]}」或同音字开头的成语接上～")
        last = str(item.get("last_char") or "")
        # owner 2026-12-15：同字或同音字（拼音相同、不计声调）都算接上。
        # 末字读音从本局最后一个成语的拼音取，兼容旧状态、也避免多音字误判。
        last_py = _state_last_pinyin(item)
        first_py = _idiom_first_pinyin(word)
        head_hint = f"「{last}」或同音字开头" if last else ""
        # owner 2026-12-15：只有词典收录的成语才算接上，任意四字词语不再
        # 判正确；与重复词一样只提示换一个，不算犯规、不改动状态。
        if not _is_real_idiom(word):
            hint = f"换一个{head_hint}的真成语" if head_hint else "换一个真成语"
            return (f"【裁判判定】🔁 {_at(sender)}「{word}」不是词典收录的成语，"
                    f"{hint}～（不算犯规，继续接，不用发红包）")
        same_head = (word[0] == last or bool(last_py and first_py == last_py))
        if last and not same_head:
            need = f"要用「{last}」或同音字（读 {last_py}）开头" if last_py \
                else f"要用「{last}」开头"
            return (f"【裁判判定】{_at(sender)} ❌ 接龙失败："
                    f"{need}。按规则请 {_at(sender)} "
                    f"发红包或认错一句～（我不代发）")
        used = list(item.get("used") or [])
        if word in used:
            # owner 2026-12-15：重复词只提示换一个，不算犯规、不惩罚、
            # 不结束本局，且不改动 last_char / used / turn / last_player。
            hint = f"换一个{head_hint}的成语" if head_hint else "换一个成语"
            return (f"【裁判判定】🔁 {_at(sender)}「{word}」这一局已经说过啦，"
                    f"{hint}～（不算犯规，继续接，不用发红包）")
        used.append(word)
        next_char = word[-1]
        item.update({"last_char": next_char, "used": used,
                     "last_player": sender,
                     "turn": int(item.get("turn") or 0) + 1})
        _add_player(item, sender)
        _touch(cid, item)
        if item["turn"] >= MAX_TURNS:
            _load().pop(str(cid), None)
            _save()
            return (f"【裁判判定】{_at(sender)} ✅「{word}」接上了！"
                    f"已经接满 {MAX_TURNS} 轮，**{_at(sender)} 获胜**，收摊～")
        if not _idiom_can_continue(next_char, _idiom_last_pinyin(word)):
            # 末字（含同音字）没有可接成语：不让游戏卡死，直接宣布获胜。
            _load().pop(str(cid), None)
            _save()
            return (f"【裁判判定】{_at(sender)} ✅「{word}」接上了！"
                    f"不过「{next_char}」及同音字开头词典里没有成语了，"
                    f"**{_at(sender)} 获胜**，本局收摊～")
        return (f"【裁判判定】{_at(sender)} ✅「{word}」接上了，"
                f"轮到「{next_char}」或同音字开头～")


def _on_guess(cid: str, item: Dict[str, Any], clean: str,
              sender: str) -> str:
    m = _GUESS_RE.match(clean)
    n = int(m.group(1))
    with _LOCK:
        answer = int(item.get("answer") or 0)
        item["guesses"] = int(item.get("guesses") or 0) + 1
        _add_player(item, sender)
        if n == answer:
            scores = dict(item.get("scores") or {})
            scores[sender] = int(scores.get(sender) or 0) + 1
            item["scores"] = scores
            _load().pop(str(cid), None)
            _save()
            return (f"【裁判判定·猜数字】{_at(sender)} 猜 **{n}** —— 🎉 猜对了！"
                    f"总共 {item['guesses']} 次猜中，**{_at(sender)} 获胜**，本局结束～")
        if n < answer:
            item["low"] = max(int(item.get("low") or 1), n + 1)
            hint = "小了"
        else:
            item["high"] = min(int(item.get("high") or 100), n - 1)
            hint = "大了"
        _touch(cid, item)
        return (f"【裁判判定·猜数字】{_at(sender)} 猜 **{n}** —— {hint}。"
                f"现在范围 {item['low']}~{item['high']}，继续～")


def _judge_riddle(accept: List[str], text: str) -> bool:
    """Keyword-based verdict; no LLM call, so no answer leak and no latency."""
    t = _PUNCT_RE.sub("", str(text or "")).lower()
    if not t or len(t) > 20:
        return False
    for a in accept or []:
        a2 = _PUNCT_RE.sub("", str(a or "")).lower()
        if a2 and (a2 in t or t in a2):
            return True
    return False


def _on_riddle(cid: str, item: Dict[str, Any], clean: str,
               sender: str) -> str:
    with _LOCK:
        if item.get("phase") != "answering":
            return ""
        used = list(item.get("riddle_used") or [])
        entry = _riddle_entry_by_id(str(item.get("riddle_id") or ""))
        if not entry:
            # 题库热更新后旧 id 失效：安全换题，不让这一局卡死。
            entry = _pick_riddle(cid, used)
            used.append(entry["id"])
            item.update({"riddle_id": entry["id"], "question": entry["q"],
                         "riddle_used": used, "wrong": []})
            _touch(cid, item)
            return (f"【裁判判定】题库更新了，换一题～\n"
                    f"第 {int(item.get('turn') or 0) + 1} 题：{entry['q']}\n"
                    "直接发答案抢答～")
        if not _judge_riddle(entry.get("accept"), clean):
            wrong = list(item.get("wrong") or [])
            if sender not in wrong:
                wrong.append(sender)
            item["wrong"] = wrong
            _touch(cid, item)
            return (f"【裁判判定】❌ {_at(sender)} 答得不对，继续抢答～"
                    f"（题目：{entry['q']}）")
        scores = dict(item.get("scores") or {})
        scores[sender] = int(scores.get(sender) or 0) + 1
        item["scores"] = scores
        item["turn"] = int(item.get("turn") or 0) + 1
        _add_player(item, sender)
        head = (f"【裁判判定】🎉 {_at(sender)} 答对了！"
                f"标准答案是「{entry['a']}」，得 1 分（累计 {scores[sender]} 分）。")
        if item["turn"] >= RIDDLE_ROUNDS:
            _load().pop(str(cid), None)
            _save()
            return head + f"\n{RIDDLE_ROUNDS} 题全部答完，收摊～ " + _score_text(scores)
        nxt = _pick_riddle(cid, used)
        used.append(nxt["id"])
        item.update({"riddle_id": nxt["id"], "question": nxt["q"],
                     "riddle_used": used, "wrong": []})
        _touch(cid, item)
        return (head + f"\n第 {item['turn'] + 1} 题：{nxt['q']}"
                "\n直接发答案抢答～")


# ---------------------------------------------------------------------------
# 统一入口：命令 + 形态闸门，返回 True 表示「已处理，不再走原链路」
# ---------------------------------------------------------------------------
def handle_message(event: Dict[str, Any], content: str,
                   sender: str) -> bool:
    """Return True when this message belongs to the game engine."""
    if not ENABLED:
        return False
    import bot as g
    cid = str(event.get("conversation_id") or "")
    if not cid:
        return False
    clean = g._strip_mentions(content or "").strip()
    mentioned = bool(g.is_genuine_mention(event))
    host_id = str(event.get("sender_open_dingtalk_id") or "")

    # 超时收摊公告：只在有人发言时触发一次，不额外起后台定时器。
    expired = take_expired(cid)
    if expired:
        _send(_expiry_notice(expired))
        _log(f"expire notice cid={cid[:12]}… kind={expired.get('kind')}")

    # owner 2026-12-15：@ 群里其它机器人 / 群友不算游戏输入，交回原链路
    # 做 relay / 正常问答，避免被当抢答或接龙。已 @ 本机器人时检查剥离后
    # 的文本，本机器人 token 不算「其它对象」。
    if _mentions_other_target(clean if mentioned else (content or "")):
        return False

    cmd = _CMD_RE.match(clean)
    if cmd:
        sub = str(cmd.group(1) or "").strip()
        if sub.startswith(("结束", "收摊", "退出", "stop", "end")):
            _send(end_game(cid, sender, force=_is_admin(event)))
            return True
        if sub.startswith(("状态", "status", "进度")):
            _send(status_text(cid))
            return True
        if not sub or sub.startswith(("帮助", "help", "规则", "玩法")):
            _send(rules_text(sub))
            return True
        if sub.startswith(("对了", "不对", "正确", "答对", "答错")):
            _send("现在由我当裁判自动判定，不需要人工判对错～"
                  f"用 {COMMAND} 状态 查看进度。")
            return True
        # 开局：玩法名 + 可选参数（仅成语接龙首词；猜数字不接受答案）
        parts = sub.split(None, 1)
        kind = parts[0].lower()
        args = parts[1] if len(parts) > 1 else ""
        if kind in ("guess", "猜数字", "猜数", "数字") and args.strip():
            args = ""      # 静默丢弃任何群内明文答案
        _send(start_game(cid, kind, sender, host_id, args))
        return True

    item = active(cid)
    if not item:
        return False                     # 没有游戏 → 完全不干预
    if clean in _EXIT_WORDS:
        _send(end_game(cid, sender, force=_is_admin(event)))
        return True
    if not _looks_like_input(item, clean, mentioned):
        return False                     # 关键：不屏蔽其它提问
    kind = item.get("kind")
    if kind == "idiom":
        text = _on_idiom(cid, item, clean, sender)
    elif kind == "guess":
        text = _on_guess(cid, item, clean, sender)
    else:
        text = _on_riddle(cid, item, clean, sender)
    if text:
        _send(text)
        _log(f"turn cid={cid[:12]}… kind={kind} sender={sender} "
             f"text={str(clean)[:40]}")
    return bool(text)


def parse_game_intent(words: str) -> Tuple[str, str]:
    """Map a natural-language capability-router request to (kind, args).

    Never extracts a numeric answer: the answer must never travel in a group
    message, and start_game() ignores guess args entirely.
    """
    t = str(words or "").strip()
    for name, kind in _KIND_ALIASES.items():
        if name in t:
            return kind, ""
    return "", ""
