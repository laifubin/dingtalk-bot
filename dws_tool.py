#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用钉钉只读工具能力（dws_tool 兜底路由的执行引擎）。

设计目标（owner 2026-12-21）：
    当群聊问题没有命中任何专项能力（通讯录/日程/OA/打卡等），
    但语义上属于「查询钉钉组织能力」时，由两级 LLM 驱动：
      ① 能力路由命中 dws_tool（规范词组，见 llm_capability_router.py）
      ② 本模块用 dws schema --compact 的能力目录，让 LLM 把原始问题
         翻译成结构化 dws 命令，再经三层校验后才执行。

三条硬约束（对应用户要求的执行顺序）：
    1. 只读白名单 + 强制 dry-run：绝不放写操作（发消息/审批/改配置）。
    2. schema 校验：命令必须在 dws schema 目录里存在、effect=read、
       risk 低、参数格式合法，把 LLM 幻觉挡在执行前。
    3. 兜底优先级：本模块只在专项能力之后被调用，不在路由层抢占。

本模块不 import bot.py，避免循环依赖；dws 执行用subprocess直接调用，
复用 dws_direct 的只读白名单和 cmd 构造（dws_direct 也不依赖 bot）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import dws_direct
except Exception:  # pragma: no cover
    dws_direct = None

__all__ = [
    "load_catalog", "catalog_summary", "validate_command", "execute",
    "build_product_prompt", "build_command_prompt", "parse_product_output",
    "parse_command_output", "complete_command_args", "self_user_id",
    "describe_execute_error", "missing_required_flag", "execute_with_autofill",
    "compact_data_for_llm", "ValidationError",
    # 通用动作通道（基于 dws schema 动态能力目录，无业务硬编码）
    "action_products", "action_catalog_summary", "build_action_product_prompt",
    "parse_action_product", "load_action_tools", "build_action_command_prompt",
    "validate_action", "preview_action", "execute_action",
    # 动作契约层（参数定义/枚举/必填/使用约束来自 --help 与 schema）
    "load_action_contract", "contract_summary", "check_action_flags",
    "build_action_flags_prompt", "parse_action_flags", "apply_action_flags",
    "action_command_path", "build_action_lookup_prompt",
    "build_action_verify_prompt", "build_action_impact_prompt",
    "parse_impact_output",
]

# 允许的 dws 产品（只读查询类）。写操作产品（chat 发消息、oa 审批写、
# 各种 setting save）一律不进这个集合。
ALLOWED_PRODUCTS = {
    "attendance", "contact", "calendar", "drive", "sheet",
    "event", "aisearch", "doc", "wiki", "report", "todo",
}

# schema 目录缓存（进程内），按产品缓存 tools 列表。
_CATALOG_LOCK = threading.Lock()
_CATALOG: Dict[str, Any] = {"ts": 0.0, "products": None, "tools": {}}
_CATALOG_TTL = 900.0  # 15 分钟，schema 变化不频繁


class ValidationError(Exception):
    """命令未通过只读/schema 校验，禁止执行。"""


def _dws_entry() -> List[str]:
    """Return [dws] command (prefer .CMD shim present on PATH)."""
    dws = shutil.which("dws") or "dws"
    return [dws]


def _run_schema(args: Sequence[str], timeout: float = 30.0) -> Dict[str, Any]:
    """Run ``dws schema ...`` and parse JSON. No service-discovery writes.

    Prefer dws_direct's node.exe+dws.js entry to bypass the flaky .CMD shim
    (which swallows stdout under CREATE_NO_WINDOW); fall back to the shim with
    shell=True on Windows if the direct entry is unavailable.
    """
    full = list(args) + ["--format", "json"]
    kwargs: Dict[str, Any] = {"capture_output": True, "text": True,
                              "encoding": "utf-8", "timeout": timeout}
    entry = dws_direct.resolve_entry() if dws_direct is not None else []
    if entry:
        cmd = entry + full
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        cmd = _dws_entry() + full
        if os.name == "nt":
            kwargs["shell"] = True
    proc = subprocess.run(cmd, **kwargs)
    out = (proc.stdout or "").strip()
    if not out:
        raise ValidationError(f"empty schema output (rc={proc.returncode})")
    try:
        return json.loads(out)
    except Exception:
        # Some CLI builds print a preamble/warning before the JSON body.
        start, end = out.find("{"), out.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(out[start:end + 1])
            except Exception as exc:
                raise ValidationError(f"schema JSON parse failed: {exc}")
        raise ValidationError(f"schema output is not JSON (rc={proc.returncode}): "
                              f"{out[:120]}")


def load_catalog(force: bool = False) -> Dict[str, Any]:
    """Load the full product catalog (id, agent_summary, tool_count)."""
    now = time.time()
    with _CATALOG_LOCK:
        if (not force and _CATALOG["products"]
                and now - float(_CATALOG["ts"]) < _CATALOG_TTL):
            return _CATALOG["products"]
    data = _run_schema(["schema"])
    products = data.get("products") or []
    with _CATALOG_LOCK:
        _CATALOG["products"] = products
        _CATALOG["ts"] = now
    return products


def load_tools(product: str, force: bool = False) -> List[Dict[str, Any]]:
    """Load compact tool specs for one product (cached)."""
    product = str(product or "").strip().lower()
    if product not in ALLOWED_PRODUCTS:
        raise ValidationError(f"product not allowed: {product}")
    now = time.time()
    with _CATALOG_LOCK:
        cached = _CATALOG["tools"].get(product)
        if (not force and cached and now - float(cached[0]) < _CATALOG_TTL):
            return cached[1]
    data = _run_schema(["schema", product, "--compact"])
    p = data.get("product") or {}
    tools = p.get("tools") or []
    with _CATALOG_LOCK:
        _CATALOG["tools"][product] = (now, tools)
    return tools


def catalog_summary() -> str:
    """Short, LLM-friendly list of allowed products for the command prompt."""
    try:
        products = load_catalog()
    except Exception:
        products = []
    lines = []
    for p in products:
        pid = str(p.get("id") or "")
        if pid not in ALLOWED_PRODUCTS:
            continue
        summary = str(p.get("agent_summary") or p.get("description") or "").strip()
        count = p.get("tool_count")
        lines.append(f"- {pid} ({count} tools): {summary[:120]}")
    return "\n".join(lines)


def build_product_prompt(question: str) -> str:
    """Step 2a: ask the LLM which dws product best fits the question."""
    return (
        "用户想查钉钉组织内部系统的实时数据。从下面的产品目录里选出"
        "唯一一个最相关的产品 id，只输出严格 JSON，不要解释：\n"
        '{"product": "产品id", "reason": "为什么选它"}\n'
        "product 必须是目录里真实存在的 id，不要编造。\n"
        "\n【产品目录】\n" + catalog_summary() +
        "\n\n【用户问题】\n" + str(question or "").strip()
    )


def parse_product_output(raw: Any) -> str:
    """Parse step 2a output into a product id."""
    text = str(raw or "").strip()
    if text.lower().startswith("json"):
        text = text[4:].strip()
    text = text.strip("`").strip()
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValidationError("product output is not an object")
    product = str(obj.get("product") or "").strip().lower()
    if product not in ALLOWED_PRODUCTS:
        raise ValidationError(f"product not allowed: {product}")
    return product


def build_command_prompt(question: str, product: str = "") -> str:
    """Step 2b: ask the LLM to pick a real command from the product's tool list.

    The tool list (cli_path + agent_summary + description constraints) is
    injected so the LLM cannot invent command names — a key anti-hallucination
    measure.  Only read-effect tools are shown.
    """
    product = str(product or "").strip().lower()
    if product not in ALLOWED_PRODUCTS:
        raise ValidationError(f"product not allowed: {product}")
    tools = load_tools(product)
    lines = []
    for spec in tools:
        if str(spec.get("effect") or "").lower() not in ("read", ""):
            continue
        cli = str(spec.get("cli_path") or "").strip()
        summary = str(spec.get("agent_summary") or "").strip()
        if not cli:
            continue
        # Keep description short but include parameter constraints if present.
        desc = str(spec.get("description") or "").strip().replace("\n", " ")
        lines.append(f"- {cli} :: {summary[:60]} | {desc[:120]}")
    tool_list = "\n".join(lines)
    return (
        "把下面的中文问题翻译成一条钉钉 dws 只读查询命令。\n"
        "只输出严格 JSON，不要解释或代码块：\n"
        '{"command": "dws 子命令及参数（不含 dws 前缀和 --format）", '
        '"reason": "为什么这条命令能回答该问题"}\n'
        "硬性要求：\n"
        "- command 必须以【可用命令清单】里的某一行 cli_path 开头，"
        "绝不允许编造清单里没有的命令名。\n"
        "- 【必填参数】命令列出的必填参数（描述里写「必填」或 Flags 标注 required）"
        "必须全部给出，缺一个就换一条能免参或参数更少的命令，"
        "绝不允许输出缺必填参数的命令——那样执行一定失败。\n"
        "- 【查自己】用户说「我/我的/本月我的」时，优先选【无需 userId】的"
        "命令（如查自己今天的打卡流水用 +my-attendance），避免选需要 --users 的命令。\n"
        "- 【查自己·周期统计】问「我本月/本周迟到几次、出勤几天」这类周期统计，"
        "+my-attendance 只能查今天、回答不了，必须用 attendance +get-summary，"
        "并填 --user SELF（执行层自动换成当前用户）、--date 当天、"
        "--stats-type month/week（本月填 month、本周填 week）。\n"
        "- 【必填参数】任何命令的必填参数拿不到具体值时（如当前用户写 --user SELF、"
        "日期用 YYYY-MM-DD），不要省略——执行层会自动补 SELF 和日期区间，"
        "但名称/ID 类参数无法自动补，须从问题里抽取或换免参命令。\n"
        "- 【年假/调休余额】问「还有多少天/余额」要选返回 balance/remainQuota 的"
        "命令（如 approve leave-types、vacation balance），"
        "不要选只列类型名称的 +list-leave-types。\n"
        "- 【排班】问「我的排班」时，若只有需要 --users 的命令，"
        "把 --users 留空并在 command 里写 --users SELF（执行层会自动填入当前用户）。\n"
        "- 参数值从问题里抽取；时间词（本月剩余天数/今天/本月）要换算成"
        " YYYY-MM-DD 的 --start/--end。\n"
        "- 只能查询，不能发消息/审批/修改/删除/保存任何东西。\n"
        f"\n【产品】{product}\n"
        f"\n【可用命令清单（cli_path :: 说明 | 参数约束）】\n{tool_list}\n"
        "\n【用户问题】\n" + str(question or "").strip()
    )


def parse_command_output(raw: Any) -> Dict[str, str]:
    """Parse the command-generation LLM output into {command, reason}."""
    text = str(raw or "").strip()
    if text.lower().startswith("json"):
        text = text[4:].strip()
    text = text.strip("`").strip()
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValidationError("command output is not an object")
    cmd = str(obj.get("command") or "").strip()
    # Strip a leading 'dws' and any --format flag the LLM may have added.
    # 只成对删除 --format 及其值，避免误删其它位置恰好叫 "json" 的合法参数值。
    toks = cmd.split()
    if toks and toks[0].lower() == "dws":
        toks = toks[1:]
    cleaned = []
    skip_value = False
    for t in toks:
        if skip_value:
            skip_value = False
            continue
        if t == "--format" or t.startswith("--format="):
            skip_value = (t == "--format")
            continue
        cleaned.append(t)
    return {"command": " ".join(cleaned).strip(),
            "reason": str(obj.get("reason") or "").strip()[:200]}


_SELF_ID_CACHE: Dict[str, Any] = {"ts": 0.0, "value": ""}
_SELF_ID_TTL = 600.0


def self_user_id() -> str:
    """Resolve the current logged-in user's userId via contact user get-self.

    Cached briefly.  Used to fill ``--users SELF`` / ``--user SELF`` placeholders
    so "查我的排班/余额" commands work without the LLM knowing the raw id.
    """
    now = time.time()
    if (_SELF_ID_CACHE["value"]
            and now - float(_SELF_ID_CACHE["ts"]) < _SELF_ID_TTL):
        return _SELF_ID_CACHE["value"]
    full = ["contact", "user", "get-self", "--format", "json"]
    kwargs: Dict[str, Any] = {"capture_output": True, "text": True,
                              "encoding": "utf-8", "timeout": 30}
    entry = dws_direct.resolve_entry() if dws_direct is not None else []
    if entry:
        cmd = entry + full
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        cmd = _dws_entry() + full
        if os.name == "nt":
            kwargs["shell"] = True
    try:
        proc = subprocess.run(cmd, **kwargs)
        data = json.loads((proc.stdout or "").strip())
        rows = data.get("result") or []
        uid = ""
        if rows:
            emp = rows[0].get("orgEmployeeModel") or rows[0]
            uid = str(emp.get("userId") or "")
        if uid:
            _SELF_ID_CACHE.update(ts=now, value=uid)
        return uid
    except Exception:
        return ""


def complete_command_args(command: str, question: str = "") -> str:
    """Fill SELF placeholders and add missing date range for month queries.

    - ``--users SELF`` / ``--user SELF`` -> real current-user id.
    - If the question mentions 本月/这个月 and the command has --start/--end
      placeholders or lacks them, fill today..month-end.
    Returns the (possibly rewritten) command string.
    """
    toks = [str(t) for t in str(command or "").strip().split() if t.strip()]
    if not toks:
        return command

    # Fill SELF placeholder with the current user's id.
    if any(t == "SELF" for t in toks):
        uid = self_user_id()
        if uid:
            toks = [uid if t == "SELF" else t for t in toks]
        else:
            # Cannot resolve -> drop the placeholder so validation fails cleanly
            # rather than passing a literal "SELF" to dws.
            toks = [t for t in toks if t != "SELF"]

    # 周期类查询的日期参数幻觉纠偏（--start/--end）：按问题里的周期词确定
    # 合法窗口，只纠偏占位符/越界值，周期内的合法值保留。月度+周度统一处理。
    toks = _align_period_dates(toks, question)
    # 考勤周期统计（attendance +get-summary）的 --date 幻觉纠偏。
    # 该命令 --date 语义是「所在周期内的任意日期」，LLM 容易填成示例/历史日期
    # （owner 2026-12-22 实测：12-22 问「这个月加班时长」生成 --date 2026-03-01，
    # 钉钉返回 business error，被兜底话术误报成「没权限」）。按命令里的
    # --stats-type 确定周期，--date 越界就拉回今天：确定性纠偏，不依赖 LLM 自觉。
    toks = _align_summary_date(toks)
    return " ".join(toks)


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 周期词：用于把 --start/--end/--date 限定到问题所指的自然周期内。
_MONTH_WORDS_RE = r"(本月|这个月|当月|本月内|这个月内|整月|月内)"
_WEEK_WORDS_RE = r"(本周|这周|这一周|当周|周内)"


def _period_window(question: str) -> Tuple[str, str, str]:
    """根据问题里的周期词返回 (kind, win_start, win_end)。

    win_start/win_end 是该自然周期的完整起止日（含未来日期），用于判断
    参数值是否越界。无周期词返回 ('', '', '')，此时不纠偏（保护合法历史查询）。
    """
    q = str(question or "")
    import datetime as _dt
    today = _dt.date.today()
    if re.search(_MONTH_WORDS_RE, q):
        import calendar as _cal
        first = today.replace(day=1)
        last = today.replace(day=_cal.monthrange(today.year, today.month)[1])
        return "month", first.isoformat(), last.isoformat()
    if re.search(_WEEK_WORDS_RE, q):
        monday = today - _dt.timedelta(days=today.weekday())
        return "week", monday.isoformat(), (monday + _dt.timedelta(days=6)).isoformat()
    return "", "", ""


def _align_period_dates(toks: List[str], question: str) -> List[str]:
    """把 --start/--end 的占位符或越界(幻觉)日期纠偏到问题所指周期内。

    LLM 常把周期类查询的日期填成示例/历史日期（如 2026-03-01），CLI 不会报
    缺参、autofill 也够不着，钉钉直接返回 business_error，被上层误报成「没权限」。
    这里按 question 的周期词确定窗口，只纠偏非法值/占位符/越界值，周期内的
    合法值一律保留，避免误伤「查本月 12-01~12-10」这类精确区间；缺失的
    --start/--end 仍由 execute_with_autofill 补齐，职责不重叠。
    --date 由 _align_summary_date 专管（基于 --stats-type），这里不动。
    """
    kind, win_start, win_end = _period_window(question)
    if not kind:
        return toks
    out = list(toks)
    for flag, boundary in (("--start", win_start), ("--end", win_end)):
        if flag not in out:
            continue
        i = out.index(flag)
        if i + 1 >= len(out):
            continue
        val = str(out[i + 1])
        # 非法格式/占位符，或落在周期窗口之外（幻觉历史日期）→ 拉回边界
        if (not _DATE_RE.match(val)) or not (win_start <= val <= win_end):
            out[i + 1] = boundary
    return out


def _align_summary_date(toks: List[str]) -> List[str]:
    """把考勤周期统计命令里越界的 --date 拉回目标周期（今天）。

    仅对带 --stats-type month/week 的命令（attendance +get-summary）生效：
    该命令 --date 表示「所在周期内的任意日期」，LLM 会幻觉成示例/历史日期，
    导致钉钉 business_error。这里按周期确定合法区间，越界则改为今天。
    其它命令（calendar +agenda 等）的 --date 一律不动，避免误伤。
    """
    low = [str(t).lower() for t in toks]
    if "--stats-type" not in low or "--date" not in toks:
        return toks
    try:
        st = low[low.index("--stats-type") + 1]
    except IndexError:
        return toks
    if st not in ("month", "week"):
        return toks
    i = toks.index("--date")
    if i + 1 >= len(toks):
        return toks
    val = str(toks[i + 1])
    if not _DATE_RE.match(val):
        return toks
    today = time.strftime("%Y-%m-%d")
    if st == "month":
        in_period = val[:7] == today[:7] and val <= today
    else:
        import datetime as _dt
        try:
            d = _dt.date.fromisoformat(val)
        except ValueError:
            return toks
        t = _dt.date.today()
        monday = t - _dt.timedelta(days=t.weekday())
        in_period = monday <= d <= t
    if not in_period:
        toks = list(toks)
        toks[i + 1] = today
    return toks


def _cli_path_of(args: Sequence[str]) -> str:
    """Normalise a command to the schema cli_path form (first 2 tokens)."""
    toks = [str(a) for a in args if str(a).strip()]
    if len(toks) < 2:
        return " ".join(toks)
    # schema cli_path uses the shortcut form: 'attendance +check-result'.
    return f"{toks[0].lower()} {toks[1]}"


def validate_command(command: str) -> Tuple[List[str], Dict[str, Any]]:
    """Validate a generated command against three gates.

    Returns (tokens, matched_tool_spec) on success; raises ValidationError
    otherwise.  Gates: write-deny → read-whitelist → schema existence + effect.
    """
    toks = [t for t in str(command or "").strip().split() if t.strip()]
    if not toks:
        raise ValidationError("empty command")

    # Gate 0: no shell metacharacters (defence against injection via LLM).
    bad = [t for t in toks if any(c in t for c in (";", "|", "&", ">", "<", "`", "$", "\n"))]
    if bad:
        raise ValidationError("command contains unsafe shell characters")

    # Gate 1: hard write deny (last line of defence).  Use dws_direct's
    # position-aware check (approve/reject are group names, not always writes).
    # The schema effect check below is the authoritative gate.
    if dws_direct is not None and dws_direct.is_write_command(toks):
        raise ValidationError("command matched write-operation denylist")

    # Gate 2: read-only whitelist.
    if dws_direct is not None and not dws_direct.is_read_command(toks):
        raise ValidationError("command not in read-only whitelist")

    # Gate 3: schema existence + effect=risk check.
    product = toks[0].lower()
    if product not in ALLOWED_PRODUCTS:
        raise ValidationError(f"product not allowed: {product}")
    # Match the longest cli_path prefix (2..4 tokens) against the schema.
    # e.g. 'contact user get-self' (3 tokens) vs 'attendance +check-result' (2).
    tools = load_tools(product)
    by_path = {str(s.get("cli_path") or "").strip().lower(): s for s in tools}
    matched = None
    matched_path = ""
    for n in range(min(4, len(toks)), 1, -1):
        candidate = " ".join(toks[:n]).lower()
        if candidate in by_path:
            matched, matched_path = by_path[candidate], candidate
            break
    if matched is None:
        raise ValidationError(f"command not found in schema: {' '.join(toks[:3])}")
    effect = str(matched.get("effect") or "").lower()
    if effect and effect != "read":
        raise ValidationError(f"command effect is not read: {effect}")
    risk = str(matched.get("risk") or "").lower()
    if risk in ("high", "critical"):
        raise ValidationError(f"command risk too high: {risk}")
    confirmation = str(matched.get("confirmation") or "").lower()
    if confirmation in ("required", "always"):
        raise ValidationError(f"command requires confirmation: {confirmation}")

    return toks, matched


def execute(command: str, *, dry_run: bool = True,
            timeout: float = 60.0) -> Dict[str, Any]:
    """Validate then execute a dws read command.

    ``dry_run=True`` (default) only validates and returns a preview — no real
    dws query is issued.  Set False only after the caller has confirmed the
    command is safe (used by the production route after validation passes).
    """
    toks, spec = validate_command(command)
    preview = {
        "ok": True,
        "dry_run": bool(dry_run),
        "command": " ".join(toks),
        "cli_path": spec.get("cli_path"),
        "effect": spec.get("effect"),
        "risk": spec.get("risk"),
        "agent_summary": spec.get("agent_summary"),
    }
    if dry_run:
        return preview

    # Real read-only execution. Add --format json, build cmd via dws_direct
    # when available so the shim's rc=5 issue is avoided on Windows.
    full = toks + ["--format", "json"]
    if dws_direct is not None:
        cmd, kwargs, _used = dws_direct.build_cmd(full, scope="read")
    else:
        cmd = _dws_entry() + full
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8",
        timeout=timeout, **kwargs)
    out = (proc.stdout or "").strip()
    preview["returncode"] = proc.returncode
    if proc.returncode != 0:
        preview["ok"] = False
        preview["error"] = (proc.stderr or out or "")[:400]
        return preview
    try:
        preview["data"] = json.loads(out) if out else None
    except Exception:
        preview["data"] = out[:4000]
    return preview


# error 里 dws CLI 用多种说法表达「命令缺必填参数」，统一识别后给用户明确提示，
# 而不是含糊的「可能没权限」。owner 2026-12-21。
_MISSING_ARG_RE = re.compile(
    r"(?:缺少必填参数|缺少参数|必填参数|missing required (?:parameter|argument)|"
    r"required (?:parameter|argument).{0,20}missing)"
    # 优先匹配带 -- 的参数名（如 --user），避免把后面的中文说明「钉钉用户」
    # 误当成 flag；没有 -- 时才退化为普通 token。
    r"[\s:：]*--([A-Za-z][\w-]*)",
    re.I,
)


def _error_message(result: Dict[str, Any]) -> str:
    """从 execute() 的 error 字段里取出可读的 message 文本。"""
    raw = result.get("error") if isinstance(result, dict) else None
    if raw is None:
        return ""
    text = str(raw)
    msg = text
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else obj
            msg = str(err.get("message") or err.get("msg") or text)
    except Exception:
        pass
    return msg


def missing_required_flag(result: Dict[str, Any]) -> str:
    """返回 execute 失败里缺失的必填参数名（不含 --），没有则返回空串。

    这是自动补参的核心信号：dws CLI 每次只会报第一个缺失的必填参数，
    调用方补上后重试，直到没有缺参或补不动为止。
    """
    m = _MISSING_ARG_RE.search(_error_message(result))
    return m.group(1).strip().lstrip("-") if m else ""


# 参数名 -> 人话提示（既用于回复文案，也用于判断能否自动补）
_MISSING_ARG_HINT = {
    "user": "要查的成员（姓名或工号）",
    "users": "要查的成员（姓名或工号）",
    "userid": "要查的成员（姓名或工号）",
    "userids": "要查的成员（姓名或工号）",
    "user-id": "要查的成员（姓名或工号）",
    "date": "要查的日期",
    "start": "查询起始日期",
    "start-date": "查询起始日期",
    "from": "查询起始日期",
    "end": "查询结束日期",
    "end-date": "查询结束日期",
    "to": "查询结束日期",
    "stats-type": "统计周期（week 周 / month 月）",
    "statstype": "统计周期（week 周 / month 月）",
    "adjustment-id": "补卡规则 ID",
    "overtime-id": "加班规则 ID",
    "plan-id": "排班记录 ID",
    "result-id": "打卡结果 ID",
    "class-id": "班次 ID",
    "group-id": "考勤组 ID",
    "scope": "设置场景",
    "setting-scene": "设置场景",
    "node": "文档/文件节点 ID",
    "columns": "考勤报表字段 ID 列表",
    "leave-names": "假期类型名称",
    "query": "搜索关键词",
    "event": "日程 ID",
    "id": "对象 ID",
}


def _is_business_error(result: Dict[str, Any]) -> bool:
    """execute 失败是否为钉钉 API 的业务级错误（非缺参/非权限）。

    dws CLI 对业务错误有多种包装：category=api + reason=business_error、
    type=api + subtype=business_error，或 message 里带 'business error'。
    这类错误多半是参数值/日期范围对不上（如查了越界周期），不是「没权限」。
    """
    raw = result.get("error") if isinstance(result, dict) else None
    if raw is None:
        return False
    text = str(raw)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else obj
            cat = str(err.get("category") or err.get("type") or "").lower()
            reason = str(err.get("reason") or err.get("subtype") or "").lower()
            msg = str(err.get("message") or "").lower()
            if cat == "api" or "business" in reason or "business error" in msg:
                return True
    except Exception:
        pass
    return "business error" in text.lower() or "business_error" in text.lower()


def describe_execute_error(result: Dict[str, Any]) -> str:
    """把 execute() 的失败原因翻译成用户能看懂的中文提示。

    重点识别「命令漏填必填参数」（dws CLI 返回 category=validation 的
    '缺少必填参数 --user' 等），此时明确告诉用户缺哪个参数、该补什么；
    其次识别钉钉 API 业务错误，提示参数值/日期范围可能对不上，
    避免笼统地说「可能没权限」。返回空串表示没有可识别的特定原因。
    """
    flag = missing_required_flag(result)
    if flag:
        hint = _MISSING_ARG_HINT.get(flag.lower(), flag)
        return f"查询命令缺少必填参数 --{flag}（{hint}）"
    if _is_business_error(result):
        return ("钉钉接口返回业务错误，通常是查询的日期范围或参数值对不上"
                "（比如查了越界的周期），换个说法或把时间说具体点再试")
    return ""


# ---------------------------------------------------------------------------
# 通用自动补参（owner 2026-12-21）
# ---------------------------------------------------------------------------
# dws CLI 每次只报「第一个缺失的必填参数」。execute_with_autofill 反复执行：
# 缺什么补什么，能自动补的补上后重试，补不了的（ID/名称类）留给上层提示。
# 这样对「所有只读查询命令」通用，不依赖脆弱的 description 解析。
_AUTO_USER_FLAGS = {"user", "users", "userid", "userids", "user-id"}
_AUTO_DATE_FLAGS = {"date"}
_AUTO_START_FLAGS = {"start", "start-date", "from"}
_AUTO_END_FLAGS = {"end", "end-date", "to"}
_AUTO_STATS_FLAGS = {"stats-type", "statstype"}


def _period_from_question(question: str) -> Tuple[str, str, str]:
    """返回 (stats_type, start_date, end_date)，根据问题里的周期词推断。"""
    q = str(question or "")
    now_t = time.localtime()
    today = time.strftime("%Y-%m-%d")
    # 月度
    if re.search(r"(本月|这个月|当月|本月内|这个月内|整月|月内)", q):
        import calendar as _cal
        last = f"{now_t.tm_year:04d}-{now_t.tm_mon:02d}-{_cal.monthrange(now_t.tm_year, now_t.tm_mon)[1]:02d}"
        first = f"{now_t.tm_year:04d}-{now_t.tm_mon:02d}-01"
        return "month", first, today
    # 周度
    if re.search(r"(本周|这周|这一周|当周|周内)", q):
        import datetime as _dt
        d = _dt.date.today()
        monday = d - _dt.timedelta(days=d.weekday())
        return "week", monday.isoformat(), today
    # 默认按今天
    return "", today, today


def _autofill_flag_value(flag: str, question: str) -> Optional[str]:
    """按参数语义给出可自动补的值；无法自动补的返回 None。"""
    key = flag.strip().lstrip("-").lower()
    stats, start, end = _period_from_question(question)
    if key in _AUTO_USER_FLAGS:
        return self_user_id() or None
    if key in _AUTO_DATE_FLAGS:
        return time.strftime("%Y-%m-%d")
    if key in _AUTO_START_FLAGS:
        return start
    if key in _AUTO_END_FLAGS:
        return end
    if key in _AUTO_STATS_FLAGS:
        return stats or "month"
    return None


def execute_with_autofill(command: str, question: str = "",
                          max_retries: int = 6,
                          timeout: float = 60.0) -> Dict[str, Any]:
    """执行只读命令，遇到「缺必填参数」自动补齐后重试。

    对缺参类型按语义补值：用户类→当前用户ID，日期类→今天/本月区间，
    统计类型→从问题推断 month/week。ID/名称类无法凭空补，停止并原样返回，
    由上层 describe_execute_error 给出明确提示。每个 flag 最多补一次，
    总重试不超过 max_retries，避免循环。
    """
    cmd = str(command or "").strip()
    filled: set = set()
    autofilled: List[Dict[str, str]] = []
    last = execute(cmd, dry_run=False, timeout=timeout)
    for _ in range(max(0, int(max_retries))):
        if last.get("ok"):
            break
        flag = missing_required_flag(last)
        if not flag or flag.lower() in filled:
            break
        value = _autofill_flag_value(flag, question)
        if not value:
            break  # 补不了（ID/名称类），交给上层明确提示
        filled.add(flag.lower())
        autofilled.append({"flag": flag, "value": value})
        # 值直接跟在 flag 后追加（用户ID/日期/统计类型都是单 token）
        cmd = f"{cmd} --{flag} {value}"
        last = execute(cmd, dry_run=False, timeout=timeout)
    if isinstance(last, dict):
        last["command"] = cmd
        last["autofilled"] = autofilled
    return last


def parse_command_output_to_result(preview: Dict[str, Any]) -> str:
    """Turn an execute() result into a short human-readable line for logs."""
    if not preview.get("ok"):
        return f"dws_tool failed: {str(preview.get('error'))[:120]}"
    return (f"dws_tool ok cmd={preview.get('command')} "
            f"effect={preview.get('effect')} risk={preview.get('risk')} "
            f"dry_run={preview.get('dry_run')}")


# ---------------------------------------------------------------------------
# 喂给 LLM 前精简原始数据（owner 2026-12-21）
# ---------------------------------------------------------------------------
# 打卡/考勤原始数据里 deviceSN、bizId、features(JSON字符串)、corpId 等字段
# 占了绝大部分体积，对用户毫无意义，却把真正要展示的记录挤出了 8000 字截断
# 窗口。这里按 key 删噪声、把毫秒时间戳转成可读时间，让 35 条记录能完整喂给
# LLM，不再出现「数据被截断只看到一部分」。
_NOISE_KEYS = {
    "bizid", "corpid", "devicesn", "macaddr", "basemacaddr", "features",
    "groupid", "classid", "planid", "id", "userid", "opendingingtalkid",
    "gmtcreate", "gmtmodified", "sourceid", " processid", "processinstanceid",
    "userinfo", "avatar", "avatarurl",
}
_TIME_HINT = ("time", "date", "at")


def _compact_value(key: str, value: Any) -> Any:
    """把单个字段值精简：毫秒时间戳转可读时间，其余原样。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # 13 位毫秒时间戳（1973~2286 年区间）
        if 1_000_000_000_000 <= value <= 3_000_000_000_000:
            try:
                return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value / 1000))
            except Exception:
                return value
    return value


def compact_data_for_llm(data: Any, _depth: int = 0) -> Any:
    """递归精简钉钉返回数据，去掉噪声字段、时间戳转可读，保留全部记录。

    只删 key 命中噪声黑名单的字段；list 里的每条记录都保留（不截断数量），
    这样 LLM 能看到完整数据，回答「列出所有下班打卡时间」时不再遗漏。
    """
    if _depth > 12:
        return data
    if isinstance(data, dict):
        out = {}
        for k, v in data.items():
            key_l = str(k).strip().lower()
            if key_l in _NOISE_KEYS:
                continue
            # features 等嵌套 JSON 字符串：不再展开，直接跳过超大字符串
            if isinstance(v, str) and len(v) > 500:
                continue
            out[k] = compact_data_for_llm(_compact_value(k, v), _depth + 1)
        return out
    if isinstance(data, list):
        return [compact_data_for_llm(x, _depth + 1) for x in data]
    return data


# --------------------------------------------------------------------------
# 通用动作通道（owner 2026-12-24）
#
# 不注册任何固定业务指令。产品、命令、参数约束、effect、risk、confirmation
# 全部由钉钉运行时的 `dws schema` 动态提供；LLM 只把自然语言动作映射到目录里
# 的一条命令。校验与执行按 schema 元数据做通用门禁，新增能力无需改代码。
# 现有只读查询路径（validate_command/execute）完全不受影响。
# --------------------------------------------------------------------------
_ACTION_CATALOG: Dict[str, Any] = {
    "ts": 0.0, "products": [], "tools": {}, "contracts": {},
}


def action_products(force: bool = False, denied=None) -> List[Dict[str, Any]]:
    """钉钉运行时提供的全部产品（动态目录，不写死业务清单）。"""
    now = time.time()
    with _CATALOG_LOCK:
        cached = _ACTION_CATALOG.get("products") or []
        fresh = cached and now - float(_ACTION_CATALOG.get("ts") or 0) < _CATALOG_TTL
        products = cached if (not force and fresh) else None
    if products is None:
        products = load_catalog(force=force) or []
        with _CATALOG_LOCK:
            _ACTION_CATALOG["products"] = products
            _ACTION_CATALOG["ts"] = now
    blocked = {str(x).strip().lower() for x in (denied or []) if str(x).strip()}
    return [p for p in products
            if str(p.get("id") or "").strip().lower() not in blocked]


def action_catalog_summary(denied=None) -> str:
    """LLM 友好的动态能力目录。"""
    lines = []
    for p in action_products(denied=denied):
        pid = str(p.get("id") or "").strip()
        if not pid:
            continue
        summary = str(p.get("agent_summary") or p.get("description") or "").strip()
        lines.append(f"- {pid} ({p.get('tool_count')} tools): {summary[:140]}")
    return "\n".join(lines)


def build_action_product_prompt(question: str, denied=None,
                                context: str = "") -> str:
    """Step A：从动态目录里选出最相关的钉钉产品（带前序步骤上下文）。"""
    return (
        "用户想在钉钉里完成一个动作。从下面【钉钉能力目录】里选出唯一一个最相关的"
        "产品 id，只输出严格 JSON，不要解释：\n"
        '{"product":"产品id","reason":"为什么选它"}\n'
        "product 必须是目录里真实存在的 id，不要编造。\n"
        "若【前序步骤结果】说明了动作针对的对象，优先按该对象所属领域选产品。\n"
        "\n【钉钉能力目录】\n" + action_catalog_summary(denied)
        + ("\n\n【前序步骤结果】\n" + str(context)[:1200] if context else "")
        + "\n\n【用户动作】\n" + str(question or "").strip()
    )


def parse_action_product(raw: Any, denied=None) -> str:
    """解析 Step A 输出，产品必须真实存在于动态目录且未被禁用。"""
    text = str(raw or "").strip()
    if text.lower().startswith("json"):
        text = text[4:].strip()
    text = text.strip("`").strip()
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValidationError("product output is not an object")
    product = str(obj.get("product") or "").strip().lower()
    ids = {str(p.get("id") or "").strip().lower() for p in action_products(denied=denied)}
    if product not in ids:
        raise ValidationError(f"product not in dws catalog: {product}")
    return product


def load_action_tools(product: str, force: bool = False) -> List[Dict[str, Any]]:
    """读取任一产品的完整工具清单（只读/写都包含），缓存复用。"""
    product = str(product or "").strip().lower()
    if not product:
        raise ValidationError("empty product")
    now = time.time()
    with _CATALOG_LOCK:
        cached = _ACTION_CATALOG["tools"].get(product)
        if (not force and cached
                and now - float(cached[0]) < _CATALOG_TTL):
            return cached[1]
    data = _run_schema(["schema", product, "--compact"])
    tools = (data.get("product") or {}).get("tools") or []
    with _CATALOG_LOCK:
        _ACTION_CATALOG["tools"][product] = (now, tools)
    return tools


# --------------------------------------------------------------------------
# 动作契约层：参数定义与使用约束全部来自 dws --help / schema 元数据
# --------------------------------------------------------------------------
_FLAG_LINE_RE = re.compile(
    r"^\s+(?:-(?P<short>[A-Za-z]),\s*)?--(?P<name>[A-Za-z0-9][A-Za-z0-9-]*)"
    r"(?:\s+(?P<type>[A-Za-z]+))?\s{2,}(?P<desc>.*)$")
_REQUIRED_RE = re.compile(r"必填|required", re.I)
_CHOICES_RE = re.compile(r"可选值[:：]\s*([^)）\n]+)", re.I)
_DEFAULT_RE = re.compile(r"默认[:：\s]*([^，,。;；)）\n]+)", re.I)
# 只认形态像标识符的值，避免把整段中文回复当成 ID。
_IDENT_RE = re.compile(r"^[A-Za-z0-9_\-=+/]{6,}$")


def load_action_contract(product: str, cli_path: str,
                         force: bool = False) -> Dict[str, Any]:
    """读 ``dws <cli_path> --help``，解析参数契约与使用约束（只读、带缓存）。

    dws schema --compact 不含参数定义，真正的必填项/枚举/默认值在 --help 里。
    解析不出时降级为空契约，绝不阻断既有链路。
    """
    key = (str(product or "").strip().lower(),
           " ".join(str(cli_path or "").strip().lower().split()))
    if not all(key):
        return {"product": key[0], "cli_path": key[1], "flags": [],
                "avoid_when": [], "use_when": [], "safety": {}, "raw": ""}
    now = time.time()
    with _CATALOG_LOCK:
        cached = _ACTION_CATALOG["contracts"].get(key)
        if (not force and cached
                and now - float(cached[0]) < _CATALOG_TTL):
            return cached[1]
    text = ""
    try:
        full = key[1].split() + ["--help"]
        if dws_direct is not None:
            cmd, kwargs, _used = dws_direct.build_cmd(full, scope="all")
        else:
            cmd, kwargs = _dws_entry() + full, {}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", timeout=30.0, **kwargs)
        if proc.returncode == 0:
            text = (proc.stdout or "")[:16000]
    except Exception:
        text = ""
    flags: List[Dict[str, Any]] = []
    avoid: List[str] = []
    use_when: List[str] = []
    safety: Dict[str, str] = {}
    section = ""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("Flags:"):
            section = "flags"
            continue
        if s.startswith("Global Flags:") or s in ("Usage:", "Related skills:",
                                                   "Documentation:"):
            section = "skip"
            continue
        if s.startswith("When to use:"):
            section = "use_when"
            continue
        if s.startswith("Avoid when:"):
            section = "avoid_when"
            continue
        if s.startswith("Safety:"):
            section = "safety"
            for k in ("effect", "risk", "confirmation", "idempotency"):
                m = re.search(k + r"=([A-Za-z_]+)", s)
                if m:
                    safety[k] = m.group(1)
            continue
        if section == "flags":
            m = _FLAG_LINE_RE.match(line)
            if not m or m.group("name") == "help":
                continue
            desc = (m.group("desc") or "").strip()
            cm = _CHOICES_RE.search(desc)
            choices = [x.strip() for x in re.split(r"[,，|/]", cm.group(1))
                       if x.strip()] if cm else []
            dm = _DEFAULT_RE.search(desc)
            flags.append({
                "name": m.group("name"),
                "type": (m.group("type") or "string").strip(),
                "required": bool(_REQUIRED_RE.search(desc)),
                "choices": choices,
                "default": (dm.group(1).strip() if dm else ""),
                "desc": desc,
            })
        elif section == "avoid_when" and s.startswith("- "):
            avoid.append(s[2:].strip())
        elif section == "use_when" and s.startswith("- "):
            use_when.append(s[2:].strip())
    contract = {"product": key[0], "cli_path": key[1], "flags": flags,
                "avoid_when": avoid, "use_when": use_when,
                "safety": safety, "raw": text[:8000]}
    with _CATALOG_LOCK:
        _ACTION_CATALOG["contracts"][key] = (now, contract)
    return contract


def contract_summary(contract, max_flags: int = 24) -> str:
    """LLM 友好的契约摘要：必填/枚举/默认/避免场景/安全元数据。"""
    c = contract or {}
    lines = [f"命令 {c.get('cli_path') or ''}"]
    for f in (c.get("flags") or [])[:max(1, int(max_flags or 24))]:
        bits = [f"--{f.get('name')} {f.get('type') or 'string'}"]
        if f.get("required"):
            bits.append("必填")
        if f.get("choices"):
            bits.append("可选值: " + ", ".join(str(x) for x in f["choices"]))
        if f.get("default"):
            bits.append("默认 " + str(f["default"]))
        if f.get("desc"):
            bits.append(str(f["desc"])[:100])
        lines.append("  - " + " | ".join(bits))
    for a in (c.get("avoid_when") or [])[:3]:
        lines.append("  避免场景: " + str(a)[:120])
    s = c.get("safety") or {}
    if s:
        lines.append("  安全元数据: " + " ".join(f"{k}={v}" for k, v in s.items()))
    return "\n".join(lines)


def check_action_flags(toks, contract):
    """按契约校验参数：返回 (缺必填, 值不在枚举, 未知参数)。"""
    c = contract or {}
    flags = {str(f.get("name")): f for f in (c.get("flags") or [])}
    if not flags:
        return [], [], []
    seen: Dict[str, str] = {}
    unknown: List[str] = []
    for i, t in enumerate(toks):
        if not str(t).startswith("--"):
            continue
        name = str(t)[2:].split("=", 1)[0]
        if name not in flags:
            unknown.append(name)
            continue
        val = str(t).split("=", 1)[1] if "=" in str(t) else ""
        if not val and i + 1 < len(toks) and not str(toks[i + 1]).startswith("-"):
            val = str(toks[i + 1])
        seen[name] = val.strip()
    missing = [n for n, f in flags.items() if f.get("required") and n not in seen]
    bad = []
    for n, v in seen.items():
        choices = [str(x).strip().lower() for x in
                   (flags[n].get("choices") or []) if str(x).strip()]
        if choices and v.lower() not in choices:
            bad.append((n, v, choices))
    return missing, bad, unknown


def build_action_flags_prompt(question: str, contract,
                              step_result=None, command: str = "") -> str:
    """参数专用提示词：命令已定，LLM 只按契约填值，不许再选命令或改诉求。"""
    c = contract or {}
    try:
        ctx = json.dumps(step_result, ensure_ascii=False, default=str)[:1500]
    except Exception:
        ctx = str(step_result or "")[:1500]
    return (
        "为下面这条钉钉命令补齐参数。只输出严格 JSON，不要解释或代码块：\n"
        '{"flags":{"参数名":"参数值"},"reason":"简短说明"}\n'
        "硬性要求：\n"
        "- flags 的键只能是【参数契约】里列出的名字，不要发明新参数。\n"
        "- 必填参数必须给出；值只从动作描述或【已知上下文】里取。\n"
        "- 有可选值的参数必须严格取其中一个值，且必须按【用户动作】明确表达的"
        "目标来取；不要因为缺其它参数就换成别的枚举值或用保守/默认值代替用户诉求。\n"
        "- 需要引用对象 ID 时，值一律填 RESULT，不要留空、不要填别的字符串；"
        "执行层会自动用只读命令查出真实 ID 再替换，缺 ID 不是拒绝填参数的理由。\n"
        "- 【当前命令候选】里的参数名可能不合法（会被清理），只作语义参考，"
        "不要照抄非法参数名，但要把其中表达的诉求沿用下来。\n"
        "- 不要把命令名、--yes、--format、--dry-run 写进 flags。\n"
        f"\n【用户动作】{str(question or '').strip()}\n"
        f"\n【当前命令候选】{str(command or '').strip()[:300]}\n"
        f"\n【参数契约】\n{contract_summary(c)}\n"
        f"\n【已知上下文】\n{ctx}\n"
    )


def parse_action_flags(raw: Any) -> Dict[str, str]:
    """解析参数补全输出。"""
    text = str(raw or "").strip()
    if text.lower().startswith("json"):
        text = text[4:].strip()
    text = text.strip("`").strip()
    s, e = text.find("{"), text.rfind("}")
    if s >= 0 and e > s:
        text = text[s:e + 1]
    obj = json.loads(text)
    flags = obj.get("flags") if isinstance(obj, dict) else None
    if not isinstance(flags, dict):
        raise ValidationError("flags output is not an object")
    return {str(k).lstrip("-"): ("" if v is None else str(v))
            for k, v in flags.items()}


def apply_action_flags(command: str, flags, contract) -> str:
    """按契约白名单清理并补全参数：契约是参数的唯一来源。"""
    c = contract or {}
    allowed = {str(f.get("name")) for f in (c.get("flags") or [])}
    toks = str(command or "").strip().split()
    if not allowed:
        return " ".join(toks)
    # 先剔除契约外的 --flag（连同它的值），LLM 编造的参数不留到执行层。
    clean: List[str] = []
    i = 0
    while i < len(toks):
        t = str(toks[i])
        if t.startswith("--"):
            name = t[2:].split("=", 1)[0]
            if name not in allowed:
                i += 1
                if ("=" not in t and i < len(toks)
                        and not str(toks[i]).startswith("-")):
                    i += 1
                continue
        clean.append(t)
        i += 1
    present = {str(t)[2:].split("=", 1)[0] for t in clean
               if str(t).startswith("--")}
    out = list(clean)
    for name, val in (flags or {}).items():
        if name not in allowed or name in present or not str(val).strip():
            continue
        out += [f"--{name}", str(val).strip()]
    return " ".join(out)


def action_command_path(command: str) -> str:
    """从命令里解析出目录中的 cli_path，供契约加载使用。"""
    toks = [t for t in str(command or "").strip().split() if t.strip()]
    if len(toks) < 2:
        return ""
    by_path = {str(s.get("cli_path") or "").strip().lower(): s
               for s in load_action_tools(toks[0].lower())}
    for n in range(min(4, len(toks)), 1, -1):
        cand = " ".join(toks[:n]).lower()
        if cand in by_path:
            return cand
    return ""


def build_action_lookup_prompt(question: str, product: str,
                               contract=None, context: str = "") -> str:
    """上下文缺对象 ID 时，从能力目录里选一条只读命令把它查出来。"""
    lines = []
    for s in load_action_tools(str(product or "").strip().lower()):
        if str(s.get("effect") or "").lower() != "read":
            continue
        cli = str(s.get("cli_path") or "").strip()
        if cli:
            lines.append(f"- {cli} :: {str(s.get('agent_summary') or '')[:60]}")
    return (
        "下面这个动作需要一个对象 ID，但上下文里没有。从【只读命令清单】里"
        "选一条能查出该对象 ID 的命令，只输出严格 JSON：\n"
        '{"command":"不含 dws 前缀和 --format 的完整命令","reason":"为什么"}\n'
        "- command 必须以清单里某一行的 cli_path 开头，不要编造命令名。\n"
        "- 只选只读命令，绝不选写命令；缺参数就换一条参数更少的。\n"
        f"\n【用户动作】{str(question or '').strip()}\n"
        f"\n【目标命令契约】\n{contract_summary(contract)}\n"
        + ("\n【前序步骤结果】\n" + str(context)[:1200] if context else "")
        + "\n【只读命令清单】\n" + "\n".join(lines[:80])
    )


def build_action_verify_prompt(question: str, product: str, command: str,
                               contract=None, context: str = "") -> str:
    """写命令执行后，从能力目录里选一条只读命令读回终态做核对。"""
    lines = []
    for s in load_action_tools(str(product or "").strip().lower()):
        if str(s.get("effect") or "").lower() != "read":
            continue
        cli = str(s.get("cli_path") or "").strip()
        if cli:
            lines.append(f"- {cli} :: {str(s.get('agent_summary') or '')[:60]}")
    return (
        "刚执行了一条会改动钉钉数据的写命令，需要从【只读命令清单】里选一条"
        "命令读回结果，用来确认改动是否真的生效。只输出严格 JSON，不要解释：\n"
        '{"command":"不含 dws 前缀和 --format 的完整命令","reason":"为什么"}\n'
        "- 只选只读命令，绝不选写命令；command 必须以清单里某行的 cli_path 开头。\n"
        "- 参数尽量从【刚执行的命令】里复用（比如同一个对象 ID）；"
        "缺参数就换一条参数更少的命令。\n"
        f"\n【用户动作】{str(question or '').strip()}\n"
        f"\n【刚执行的命令】{str(command or '').strip()}\n"
        f"\n【写命令契约】\n{contract_summary(contract)}\n"
        + ("\n【前序步骤结果】\n" + str(context)[:1200] if context else "")
        + "\n【只读命令清单】\n" + "\n".join(lines[:80])
    )


def build_action_impact_prompt(question: str, command: str, contract=None,
                               context: str = "") -> str:
    """把命令参数翻译成给用户看的中文说明（只做翻译，不执行、不推断结果）。

    语义来源全部是运行时数据：--help 契约的中文描述、能力目录摘要、
    前序步骤结果里的实体名；不含任何业务词表，换产品/换命令照样可用。
    """
    return (
        "把下面这条钉钉命令里实际指定的参数，翻译成给用户看的简短中文说明。"
        "只输出严格 JSON，不要解释或代码块：\n"
        '{"items":[{"label":"中文参数名","value":"中文语义值"}]}\n'
        "硬性要求：\n"
        "- 只处理命令里真正出现的 --参数，跳过与默认值相同的参数；最多 6 项。\n"
        "- label 用【参数契约】里的中文描述去掉括号注解得到"
        "（如「日程 eventId」→「日程」、「日历 ID」→「日历」）；"
        "绝不能出现英文参数名、flag 或命令名。\n"
        "- value 必须是人话：枚举值翻成中文动作（如 accept→接受、decline→拒绝）；"
        "对象 ID 用【前序步骤结果】里能唯一对应的名称替换（如日程标题、人名）；"
        "对应不上就写「该对象」，绝不输出原始 ID 串、英文枚举值或编码。\n"
        "- 只依据给定信息翻译，不许编造名称、状态或结果，也不许推断动作是否完成；"
        "没有把握的参数直接省略。\n"
        "- 输出里不得出现命令、--参数、原始 ID 或任何技术标识符。\n"
        f"\n【用户动作】{str(question or '').strip()}\n"
        f"\n【待说明的命令】{str(command or '').strip()}\n"
        f"\n【参数契约】\n{contract_summary(contract)}\n"
        + ("\n【前序步骤结果】\n" + str(context)[:1200] if context else "")
    )


def parse_impact_output(raw: Any, limit: int = 6) -> List[Dict[str, str]]:
    """解析影响说明 JSON；容忍代码块与多余文字，异常一律返回空列表。"""
    s = str(raw or "").strip()
    if not s:
        return []
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s,
                   flags=re.I | re.S).strip()
    try:
        data = json.loads(s)
    except Exception:
        m = re.search(r"\{.*\}", s, re.S)
        if not m:
            return []
        try:
            data = json.loads(m.group(0))
        except Exception:
            return []
    items = (data or {}).get("items") if isinstance(data, dict) else None
    out: List[Dict[str, str]] = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        label = str(it.get("label") or "").strip()
        value = str(it.get("value") or "").strip()
        if label and value:
            out.append({"label": label[:24], "value": value[:48]})
        if len(out) >= max(1, int(limit or 6)):
            break
    return out


def build_action_command_prompt(question: str, product: str,
                                max_tools: int = 120,
                                expected_effect: str = "",
                                contract=None, context: str = "",
                                selection_only: bool = False) -> str:
    """Step B：把自然语言动作翻译成目录里真实存在的一条命令。

    expected_effect 是上游确定性推断出的动作诉求性质（read/write），
    用来约束命令的 effect 必须与动作一致，避免把写诉求降级成只读命令。
    contract 是候选命令的参数契约摘要（来自 --help），让 LLM 知道必填项，
    避免选出参数无法满足的命令。
    """
    tools = load_action_tools(str(product or "").strip().lower())
    lines = []
    limit = max(10, int(max_tools or 120))
    for spec in tools:
        cli = str(spec.get("cli_path") or "").strip()
        if not cli:
            continue
        summary = str(spec.get("agent_summary") or "").strip()
        desc = str(spec.get("description") or "").strip().replace("\n", " ")
        use = "；".join(str(x) for x in (spec.get("use_when") or [])[:2])
        lines.append(
            f"- {cli} :: {summary[:60]} | effect={spec.get('effect')} "
            f"risk={spec.get('risk')} confirmation={spec.get('confirmation')} "
            f"| {desc[:150]} | 适用：{use[:120]}")
        if len(lines) >= limit:
            break
    return (
        "把下面的中文动作翻译成一条钉钉 dws 命令。只输出严格 JSON，不要解释或代码块：\n"
        '{"command":"dws 子命令及参数（不含 dws 前缀和 --format）",'
        '"reason":"为什么这条命令能完成该动作"}\n'
        "硬性要求：\n"
        "- command 必须以【可用命令清单】里某一行的 cli_path 开头，绝不允许编造命令名。\n"
        "- command 只需要选出命令名（cli_path），不必带齐参数；"
        "参数由执行层按该命令的 --help 契约在下一步补齐。\n"
        "- 缺对象 ID / 参数值 / 响应状态，都不算「没有能完成该动作的命令」："
        "照样输出该命令的 cli_path；需要引用前一步结果的 ID 时用 RESULT 占位，"
        "执行层会自动用只读命令查出真实 ID 再替换。\n"
        "- 命令的 effect 必须与动作本身一致：只查询/查看信息选 effect=read；"
        "凡会新增、修改、删除、提交、应答、发送等改变钉钉数据的动作，"
        "必须选 effect=write 的命令，不能拿只读命令代替。\n"
        "- 只有清单里确实没有任何语义对应的命令时，才把 command 留空并在 reason 说明；"
        "绝不因为「暂时缺参数/缺 ID/前序结果没给状态」而留空，"
        "也绝不退而选一条不相干的只读命令冒充完成动作。\n"
        "- 不要输出 --yes / --format / --dry-run，确认与格式由执行层统一处理。\n"
        + ("\n【本次只做命令选择】command 里只写 cli_path，不要带任何 --参数。\n"
           if selection_only else "")
        + ("\n【本次动作已判定为写操作】只允许选 effect=write 的命令；"
           "严禁用 effect=read 的命令代替。\n"
           if str(expected_effect or "").lower() == "write" else "")
        + ("\n【本次动作已判定为只读查询】只允许选 effect=read 的命令。\n"
           if str(expected_effect or "").lower() == "read" else "")
        + f"\n【产品】{product}\n"
        f"\n【可用命令清单（cli_path :: 说明 | 元数据 | 描述 | 适用场景）】\n"
        + "\n".join(lines)
        + ("\n\n【候选命令参数契约】\n" + contract_summary(contract)
           if contract else "")
        + ("\n\n【前序步骤结果】\n" + str(context)[:1200] if context else "")
        + "\n\n【用户动作】\n" + str(question or "").strip()
    )


def validate_action(command: str, denied=None,
                    max_risk: str = "medium",
                    expected_effect: str = "",
                    contract=None) -> Tuple[List[str], Dict[str, Any]]:
    """通用动作校验：shell 注入 → 动态目录 → schema 存在 → effect/risk
    → 诉求一致性 → 参数契约（传入契约时启用）。"""
    toks = [t for t in str(command or "").strip().split() if t.strip()]
    if not toks:
        raise ValidationError("empty command")
    bad = [t for t in toks if any(c in t for c in
                                  (";", "|", "&", ">", "<", "`", "$", "\n"))]
    if bad:
        raise ValidationError("command contains unsafe shell characters")
    product = toks[0].lower()
    ids = {str(p.get("id") or "").strip().lower()
           for p in action_products(denied=denied)}
    if product not in ids:
        raise ValidationError(f"product not in dws catalog: {product}")
    tools = load_action_tools(product)
    by_path = {str(s.get("cli_path") or "").strip().lower(): s for s in tools}
    matched, matched_path = None, ""
    for n in range(min(4, len(toks)), 1, -1):
        candidate = " ".join(toks[:n]).lower()
        if candidate in by_path:
            matched, matched_path = by_path[candidate], candidate
            break
    if matched is None:
        raise ValidationError(f"command not found in schema: {' '.join(toks[:3])}")
    effect = str(matched.get("effect") or "").lower()
    if effect not in ("read", "write", ""):
        raise ValidationError(f"command effect not allowed: {effect}")
    # 诉求一致性门禁：确定性推断出的写诉求绝不允许落到只读命令上。
    # 这是防「谎报执行成功」的核心闸门，命令选错在此被拦下而非静默执行。
    want = str(expected_effect or "").strip().lower()
    if want in ("read", "write") and effect and effect != want:
        raise ValidationError(
            f"action effect mismatch: requires {want} but command is {effect}")
    risk_order = {"low": 0, "medium": 1, "high": 2, "critical": 3}
    risk = str(matched.get("risk") or "").lower()
    if risk_order.get(risk, 0) > risk_order.get(str(max_risk).lower(), 1):
        raise ValidationError(f"command risk too high: {risk}")
    if contract is not None:
        missing, bad, unknown = check_action_flags(toks, contract)
        if missing:
            raise ValidationError("missing required flags: " + ", ".join(missing))
        if bad:
            raise ValidationError("invalid flag value: " + ", ".join(
                f"--{n}={v} (可选: {'/'.join(c)})" for n, v, c in bad))
        if unknown:
            raise ValidationError("unknown flags: " + ", ".join(unknown))
    return toks, matched


def action_needs_confirm(spec: Dict[str, Any], require_write: bool = True) -> bool:
    """是否需要群内二次确认：schema 元数据 + 写操作兜底，通用规则。"""
    conf = str((spec or {}).get("confirmation") or "").lower()
    if conf in ("user_required", "required", "always"):
        return True
    return bool(require_write) and str((spec or {}).get("effect") or "").lower() == "write"


def preview_action(command: str, denied=None, max_risk: str = "medium",
                   require_write_confirm: bool = True,
                   expected_effect: str = "", contract=None) -> Dict[str, Any]:
    """只校验并给出动作预览，绝不执行。"""
    toks, spec = validate_action(command, denied=denied, max_risk=max_risk,
                                 expected_effect=expected_effect,
                                 contract=contract)
    return {
        "ok": True,
        "command": " ".join(toks),
        "cli_path": spec.get("cli_path"),
        "effect": spec.get("effect"),
        "risk": spec.get("risk"),
        "confirmation": spec.get("confirmation"),
        "agent_summary": spec.get("agent_summary"),
        "needs_confirm": action_needs_confirm(spec, require_write_confirm),
    }


def execute_action(command: str, *, denied=None, max_risk: str = "medium",
                   confirmed: bool = False, timeout: float = 60.0,
                   expected_effect: str = "", contract=None,
                   require_write_confirm: bool = True) -> Dict[str, Any]:
    """真正执行动作。需要确认的命令必须 confirmed=True（由确认门保证）。"""
    toks, spec = validate_action(command, denied=denied, max_risk=max_risk,
                                 expected_effect=expected_effect,
                                 contract=contract)
    need = action_needs_confirm(spec, require_write_confirm)
    if need and not confirmed:
        return {"ok": False, "needs_confirm": True,
                "command": " ".join(toks), "cli_path": spec.get("cli_path"),
                "error": "该动作需要群内二次确认"}
    full = toks + ["--format", "json"]
    # schema 标 user_required/required 的命令在用户确认后补 --yes；其余不动。
    if confirmed and str(spec.get("confirmation") or "").lower() in (
            "user_required", "required", "always"):
        full.append("--yes")
    if dws_direct is not None:
        cmd, kwargs, _used = dws_direct.build_cmd(full, scope="all")
    else:
        cmd, kwargs = _dws_entry() + full, {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result: Dict[str, Any] = {
        "ok": True, "command": " ".join(toks), "cli_path": spec.get("cli_path"),
        "effect": spec.get("effect"), "risk": spec.get("risk"),
        "agent_summary": spec.get("agent_summary"), "data": None,
    }
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", timeout=timeout, **kwargs)
        out = (proc.stdout or "").strip()
        result["returncode"] = proc.returncode
        if proc.returncode != 0:
            result["ok"] = False
            result["error"] = ((proc.stderr or "") + " " + out).strip()[:400]
            return result
        try:
            result["data"] = json.loads(out) if out else None
        except Exception:
            result["data"] = out[:4000]
    except Exception as exc:
        result["ok"] = False
        result["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    return result
