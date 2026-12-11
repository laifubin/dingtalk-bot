#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""声明式意图分析引擎（intent engine）。

设计目标（owner 2026-12-11）：
    旧架构里每加一个意图都要改 6 处：写 local_xxx_intent() → 加正则常量 →
    插进 analyse_intent_for_mode 的 OR 链 → 加 classify_intent 白名单 →
    加 _ACTION_INTENTS / _QUOTED_ACTION_TYPES → 写提示词规则。
    顺序还敏感（bot_naming 必须排在 style_summary 前面），换个说法就打架。

    本引擎把「是什么意图」变成**数据声明**（IntentSpec），并提供：
      1. 分句 + 整句双通道分析（clause / whole）——一句话里的多个动作不再丢；
      2. 声明式规格：触发词、否决词、必需要素、槽位提取、优先级；
      3. 候选打分 + 否决 + 优先级仲裁——不再依赖 OR 链的排列顺序；
      4. 白名单单一数据源——类型集合由注册表导出，不再手工同步；
      5. 通用槽位抽取器——人名/天数/数量/关键词等复用，不重复写正则；
      6. 决策链 trace——记录子句、候选、命中词、否决原因，可 grep 可回放。

    新增一个意图 = 追加一条 IntentSpec（通常 3~8 行），不需要改任何分发代码。

模块不依赖 bot.py，避免循环导入；handler 由调用方注册进来。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

__all__ = [
    "IntentSpec", "IntentMatch", "Analysis", "IntentRegistry",
    "split_clauses", "extract_person", "extract_persons", "extract_days",
    "extract_count", "extract_keyword", "default_registry",
]


# ---------------------------------------------------------------------------
# 1) 通用槽位抽取器（优化点 5：一次编写，所有意图共享）
# ---------------------------------------------------------------------------

_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

# 名字候选字符集：中文/字母/数字/间隔号/中英文括号
_NAME_CHARS = r"[\u4e00-\u9fa5A-Za-z0-9·（）()_\-+]{2,20}"
_AT_NAME_RE = re.compile(r"@(" + _NAME_CHARS + r")")


def _strip_mentions(text: str, bot_names: Optional[List[str]] = None) -> str:
    """去掉开头的机器人 @名，避免把机器人名当成被分析的人名。

    无空格的写法（@biu++根据…）不能用贪婪的 @\\S+ 一路吃掉整句，
    所以只按已知的 bot 名（长的优先）逐个剥离。
    """
    out = str(text or "").strip()
    for name in sorted(set(bot_names or []), key=len, reverse=True):
        if not name:
            continue
        if out.lower().startswith("@" + name.lower()):
            out = out[1 + len(name):].strip()
            break
    return out


def extract_persons(text: str, bot_names: Optional[List[str]] = None,
                    exclude: Optional[set] = None) -> List[str]:
    """按出现顺序抽取人名：优先 @姓名，其次「根据/按XX的画风/风格」句式。"""
    raw = _strip_mentions(text, bot_names)
    excluded = set(bot_names or []) | set(exclude or ()) | {"机器人", "小助手", "助手"}
    out: List[str] = []
    for token in _AT_NAME_RE.findall(raw):
        name = token.strip(" 的，,。")
        if not name or name.lower() in excluded:
            continue
        if name not in out:
            out.append(name)
    if not out:
        m = re.search(
            r"(?:根据|按|仿|照|像|参考|依据|给|帮(?:我)?|为)\s*"
            r"([\u4e00-\u9fa5A-Za-z·（）()]{2,12}?)(?:的)?"
            r"(?:画风|风格|说话|语言|发言|性格|聊天|口吻|语气)",
            raw,
        )
        if m:
            name = m.group(1).strip(" 的")
            if name and name.lower() not in excluded and name not in out:
                out.append(name)
    return out


def extract_person(text: str, bot_names: Optional[List[str]] = None,
                   exclude: Optional[set] = None) -> str:
    persons = extract_persons(text, bot_names, exclude)
    return persons[0] if persons else ""


_DAYS_RE = re.compile(r"(?:最近|近|过去)\s*(\d+)\s*天|(\d+)\s*天内|最近\s*([一二三四五六七八九十两])\s*周")


def extract_days(text: str, default: int = 30, max_days: int = 365) -> int:
    m = _DAYS_RE.search(str(text or ""))
    if not m:
        return default
    token = next((g for g in m.groups() if g), None)
    if token is None:
        return default
    n = int(token) if token.isdigit() else _CN_DIGITS.get(token, default)
    return max(1, min(n, max_days))


_COUNT_RE = re.compile(r"(\d+|[一两二三四五六七八九十])\s*[张幅个条份]")


def extract_count(text: str, default: int = 0, cap: int = 10) -> int:
    m = _COUNT_RE.search(str(text or ""))
    if not m:
        return default
    token = m.group(1)
    n = int(token) if token.isdigit() else _CN_DIGITS.get(token, 0)
    return max(1, min(n or default or 1, cap))


_NOISE_RE = re.compile(
    r"^(?:帮我|请|麻烦|给我|给我|给他|给她|帮|给|为|查一下|查询|查|搜一下|"
    r"看一下|来|发|来点|来张|发我|发群里|看看|一下|说说|讲讲|总结|分析|"
    r"评价|点评|归纳)+"
)


def extract_keyword(text: str, bot_names: Optional[List[str]] = None) -> str:
    """从请求里提取一个搜索关键词（尽力而为，LLM 可覆盖）。"""
    raw = _strip_mentions(text, bot_names)
    raw = re.sub(r"[?？!！。,.，、]", " ", raw)
    raw = _NOISE_RE.sub("", raw.strip())
    raw = re.sub(r"(?:的)?(?:画风|风格|简历|资料|信息|怎么样|是什么|吗|呢)$", "", raw).strip()
    return raw[:40]


# ---------------------------------------------------------------------------
# 2) 分句（优化点 1a：拆分语句）
# ---------------------------------------------------------------------------

_CLAUSE_SPLIT_RE = re.compile(
    r"[。！？!?；;]+|(?<=[，,])(?=(?:然后|接着|再|另外|同时|并且|以及|还有|顺便|随后|之后))"
)


def split_clauses(text: str, max_clauses: int = 8) -> List[str]:
    """把一条消息拆成语义子句，供逐句分析；空片段丢弃。"""
    raw = str(text or "").strip()
    if not raw:
        return []
    parts = [p.strip(" ，,、\n\t") for p in _CLAUSE_SPLIT_RE.split(raw)]
    parts = [p for p in parts if p]
    return parts[:max_clauses] or [raw]


# ---------------------------------------------------------------------------
# 3) 声明式意图规格（优化点 2：新增场景只加一条 spec）
# ---------------------------------------------------------------------------

@dataclass
class IntentSpec:
    """一条意图声明。

    triggers : [(pattern, weight), ...]  命中加分，weight 越大越「决定性」
    vetoes   : [pattern, ...]             任一命中则本意图出局（消歧用）
    requires : [pattern, ...]             若非空，必须全部命中才成立
    slots    : {name: callable(text)->value}  通用槽位抽取
    priority : int                        同分时优先级高者胜
    handler  : callable(text, slots)->dict|None  可选；返回 None 表示不接受
    scope    : "both"|"whole"|"clause"    参与哪个通道
    min_score: float                      低于此分不出候选
    desc     : str                        说明，进决策日志
    """
    type: str
    triggers: List[Tuple[str, float]] = field(default_factory=list)
    vetoes: List[str] = field(default_factory=list)
    requires: List[str] = field(default_factory=list)
    slots: Dict[str, Callable[[str], Any]] = field(default_factory=dict)
    priority: int = 0
    handler: Optional[Callable[[str, Dict[str, Any]], Optional[dict]]] = None
    scope: str = "both"
    min_score: float = 1.0
    desc: str = ""
    actions: bool = False       # 是否为可执行动作（供白名单导出）

    def match(self, text: str) -> Tuple[float, List[str], List[str]]:
        """返回 (score, hit_terms, veto_terms)。"""
        score = 0.0
        hits: List[str] = []
        for pattern, weight in self.triggers:
            m = re.search(pattern, text, re.I)
            if m:
                score += weight
                hits.append(m.group(0))
        if score <= 0:
            return 0.0, hits, []
        for pattern in self.vetoes:
            m = re.search(pattern, text, re.I)
            if m:
                return 0.0, hits, [m.group(0)]
        for pattern in self.requires:
            if not re.search(pattern, text, re.I):
                return 0.0, hits, ["缺少必需要素:" + pattern]
        return score, hits, []


@dataclass
class IntentMatch:
    type: str
    score: float
    clause: str
    channel: str           # whole | clause
    hits: List[str]
    spec: IntentSpec
    intent: Optional[dict] = None

    def as_dict(self) -> dict:
        return {
            "type": self.type, "score": round(self.score, 2),
            "channel": self.channel, "clause": self.clause[:60],
            "hits": self.hits[:6],
        }


@dataclass
class Analysis:
    intent: Optional[dict]
    best: Optional[IntentMatch]
    candidates: List[IntentMatch]
    clauses: List[str]
    whole: str
    trace: List[str]
    multi: bool = False        # 是否检测到多个动作（分句级）

    def trace_text(self) -> str:
        return " | ".join(self.trace)


# ---------------------------------------------------------------------------
# 4) 注册表 + 仲裁（优化点 3/4/6）
# ---------------------------------------------------------------------------

class IntentRegistry:
    def __init__(self) -> None:
        self._specs: Dict[str, IntentSpec] = {}
        self.bot_names: List[str] = []
        self.whole_bonus: float = 0.35      # 整句通道基础加权（整句解读优先）
        self.clause_bonus: float = 0.0

    def register(self, spec: IntentSpec) -> "IntentRegistry":
        self._specs[spec.type] = spec
        return self

    def unregister(self, type_name: str) -> None:
        self._specs.pop(type_name, None)

    def specs(self) -> List[IntentSpec]:
        return list(self._specs.values())

    def all_types(self) -> Tuple[str, ...]:
        """单一数据源：所有意图类型（供 classify_intent 白名单导出）。"""
        return tuple(self._specs.keys())

    def action_types(self) -> set:
        return {s.type for s in self._specs.values() if s.actions}

    def analyse(self, text: str) -> Analysis:
        """分句 + 整句双通道分析，返回仲裁后的最佳意图与完整决策链。"""
        raw = str(text or "").strip()
        clauses = split_clauses(raw)
        whole = raw
        trace: List[str] = [f"clauses={len(clauses)}"]

        candidates: List[IntentMatch] = []
        # 通道 A：整句解读（保住全局语义，如「根据陈潘画风给机器人取名」）
        if whole:
            candidates += self._score_channel(whole, "whole", trace)
        # 通道 B：逐句分析（保住子句里的独立动作）
        for idx, clause in enumerate(clauses):
            if len(clauses) == 1 and clause == whole:
                continue    # 单句时整句通道已覆盖，不重复计分
            candidates += self._score_channel(clause, f"clause[{idx}]", trace)

        if not candidates:
            trace.append("no_candidate")
            return Analysis(None, None, [], clauses, whole, trace)

        # 仲裁：先按类型取最高分，再按分数+优先级排序
        best_by_type: Dict[str, IntentMatch] = {}
        for c in candidates:
            prev = best_by_type.get(c.type)
            if prev is None or self._rank(c) > self._rank(prev):
                best_by_type[c.type] = c
        ranked = sorted(best_by_type.values(), key=self._rank, reverse=True)
        best = ranked[0]
        trace.append("rank=" + ",".join(
            f"{c.type}:{c.score:.1f}" for c in ranked[:5]))

        # 多动作检测：分句通道里有两个以上不同的可执行意图且分数够高
        action_hits = {c.type for c in candidates
                       if c.channel.startswith("clause") and c.spec.actions
                       and c.score >= c.spec.min_score}
        multi = len(action_hits) >= 2
        if multi:
            trace.append("multi_actions=" + ",".join(sorted(action_hits)))

        # 构造最终 intent：优先用 handler 产物，否则用 {type, **slots}
        self._last_candidates = candidates
        intent = self._build(best, raw)
        return Analysis(intent, best, ranked, clauses, whole, trace, multi)

    # -- internal ----------------------------------------------------------
    def _rank(self, c: IntentMatch) -> float:
        bonus = self.whole_bonus if c.channel == "whole" else self.clause_bonus
        return c.score + bonus + c.spec.priority * 0.01

    def _all_of_type(self, type_name: str, exclude_clause: str = "") -> List[IntentMatch]:
        return [c for c in getattr(self, "_last_candidates", [])
                if c.type == type_name and c.clause != exclude_clause]

    def _score_channel(self, text: str, channel: str, trace: List[str]) -> List[IntentMatch]:
        out: List[IntentMatch] = []
        for spec in self.specs():
            if spec.scope == "whole" and channel.startswith("clause"):
                continue
            if spec.scope == "clause" and channel == "whole":
                continue
            score, hits, veto = spec.match(text)
            if score <= 0 or score < spec.min_score:
                continue
            if veto:
                trace.append(f"{channel}:{spec.type} vetoed by {veto[:2]}")
                continue
            out.append(IntentMatch(spec.type, score, text, channel, hits, spec))
            trace.append(f"{channel}:{spec.type}+{score:.1f}[{','.join(hits[:3])}]")
        return out

    def _build(self, best: IntentMatch, raw: str) -> Optional[dict]:
        spec = best.spec
        slots: Dict[str, Any] = {}
        for name, extractor in spec.slots.items():
            try:
                slots[name] = extractor(best.clause or raw)
            except Exception:
                slots[name] = None
        slots = {k: v for k, v in slots.items() if v not in (None, "", 0)}
        built = None
        if spec.handler:
            try:
                built = spec.handler(best.clause or raw, slots)
            except Exception:
                built = None
            # handler 拒绝常因整句含分句标点；用命中的子句再试一次取更准的参数。
            if not built:
                for c in sorted(self._all_of_type(best.type, best.clause),
                                key=self._rank, reverse=True):
                    try:
                        built = spec.handler(c.clause, slots)
                    except Exception:
                        built = None
                    if built:
                        best = c
                        break
        if built:
            built.setdefault("intent_words", _strip_mentions(raw, self.bot_names)[:80])
            built.setdefault("confidence", 0.95)
            built.setdefault("_engine", {"type": best.type, "score": round(best.score, 2),
                                         "channel": best.channel, "hits": best.hits[:6]})
            return built
        # handler 拒绝（例如整句里夹了分句标点）时，用通用槽位构造一个合法 intent，
        # 保证分句通道里抽出的动作不会丢失。
        if not spec.handler and not slots:
            return None
        built = {"type": spec.type, **slots,
                 "intent_words": _strip_mentions(raw, self.bot_names)[:80],
                 "confidence": 0.9,
                 "_engine": {"type": best.type, "score": round(best.score, 2),
                             "channel": best.channel, "hits": best.hits[:6]}}
        return built


# ---------------------------------------------------------------------------
# 5) 默认规格表：把现有 local_* 意图迁移为声明（handler 复用既有逻辑）
#    新增场景示例见文件末尾 register_custom()。
# ---------------------------------------------------------------------------

def default_registry() -> IntentRegistry:
    """返回空注册表；由 bot.py 注入 handler 后注册。

    之所以不在这里直接写死所有规格，是为了让引擎保持纯通用、可被单测独立
    验证；bot.py 的 build_intent_registry() 负责把 local handler 接进来。
    """
    return IntentRegistry()


def register_custom(registry: IntentRegistry, type_name: str, *,
                    triggers: List[Tuple[str, float]],
                    vetoes: Optional[List[str]] = None,
                    requires: Optional[List[str]] = None,
                    slots: Optional[Dict[str, Callable[[str], Any]]] = None,
                    priority: int = 0, handler=None, desc: str = "",
                    scope: str = "both", actions: bool = False) -> IntentRegistry:
    """新增意图的唯一入口：一条声明即可，无需改分发代码。"""
    registry.register(IntentSpec(
        type=type_name, triggers=triggers, vetoes=vetoes or [],
        requires=requires or [], slots=slots or {}, priority=priority,
        handler=handler, desc=desc, scope=scope, actions=actions,
    ))
    return registry
