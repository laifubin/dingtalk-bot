# -*- coding: utf-8 -*-
"""Cron-based scheduled tasks for the DingTalk bot.

Runs as a thread inside unified_workers.py. A pure-polling design (no dws event
subscription) consistent with the other workers.

Design:
  * Job definitions live in ``scheduler_jobs.json`` (hot-reloaded on mtime
    change, no restart needed).  Each job: id / enabled / cron / target_kind /
    target / message / optional at_user_ids.
  * Runtime state (last successful fire time per job) lives in
    ``scheduler_state.json`` so restarts do not re-fire past occurrences.
  * Execution counts for ``max_runs`` jobs live in ``scheduler_runs.json``.
    A recurring job with max_runs=N fires at most N times and then disables
    itself; the count is persisted so a worker restart cannot reset it.
  * Cron parsing uses ``croniter`` (5-field, standard).  A due occurrence older
    than ``grace_seconds`` (default 300) is treated as MISSED and skipped —
    no catch-up burst after a restart.
  * Sending reuses the same dws CLI call as forward_msg (chat +messages-send,
    --as user) so scheduled pushes go to an arbitrary group/person by name.

Public functions are kept small and side-effect-light for unit testing.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from croniter import croniter

import content_generator as cg

BASE_DIR = Path(__file__).resolve().parent
JOBS_PATH = BASE_DIR / "scheduler_jobs.json"
STATE_PATH = BASE_DIR / "scheduler_state.json"
RUNS_PATH = BASE_DIR / "scheduler_runs.json"
LOG_PATH = BASE_DIR / "scheduler.log"
CONTENT_PATH = BASE_DIR / "scheduler_content.json"
CONTENT_CAP = 100
_PENDING: Dict[Tuple[str, str], Dict[str, Any]] = {}
_PENDING_TTL = 300.0

DEFAULT_JOBS = {
    "enabled": True,
    "jobs": [
        {
            "id": "example_daily",
            "enabled": False,
            "cron": "0 9 * * 1-5",
            "target_kind": "group",
            "target": "示例群",
            "message": "早上好，这是定时任务示例（默认关闭，改 enabled=true 生效）",
            "at_user_ids": [],
        }
    ],
}

_running = True
_log_lock = threading.Lock()
_DWS_LOCK = threading.Lock()
# Jobs whose (generation + send) is running in a background thread. Keeps a
# slow generator (websearch can take >90s) from blocking the whole scheduler
# loop and delaying every other job.
_INFLIGHT: set = set()
_INFLIGHT_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()
_RUNS_LOCK = threading.Lock()
_ID_SEQ = 0
_ID_SEQ_LOCK = threading.Lock()
MAX_RUNS_CAP = 1000


def stop() -> None:
    global _running
    _running = False


def log(level: str, text: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} [{level}] {text}\n"
    with _log_lock:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass
    print(line, end="")


# --------------------------------------------------------------------------- state
def atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    last_exc: Optional[Exception] = None
    for i in range(5):
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, path)
            return
        except OSError as exc:
            last_exc = exc
            time.sleep(0.1 * (i + 1))
    if last_exc:
        raise last_exc


def load_config() -> Dict[str, Any]:
    """Read unified_workers config (scheduler section returned by caller)."""
    path = BASE_DIR / "config.json"
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        return {}
    return cfg.get("unified_workers", {}).get("scheduler", {}) or {}


def read_jobs() -> Dict[str, Any]:
    if not JOBS_PATH.exists():
        return dict(DEFAULT_JOBS)
    try:
        with open(JOBS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("jobs"), list):
            return data
    except Exception as exc:
        log("WARN", f"read jobs failed: {type(exc).__name__}: {exc}")
    return {"enabled": False, "jobs": []}


def read_state() -> Dict[str, str]:
    if not STATE_PATH.exists():
        return {}
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("jobs"), dict):
            return {str(k): str(v) for k, v in data["jobs"].items()}
    except Exception as exc:
        log("WARN", f"read state failed: {type(exc).__name__}: {exc}")
    return {}


def write_state(state: Dict[str, str]) -> None:
    atomic_write_json(STATE_PATH, {"jobs": state})


# --------------------------------------------------------------------------- runs
def read_runs() -> Dict[str, int]:
    """Per-job fire counts for max_runs limits, persisted across restarts."""
    if not RUNS_PATH.exists():
        return {}
    try:
        with open(RUNS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("jobs"), dict):
            out: Dict[str, int] = {}
            for k, v in data["jobs"].items():
                try:
                    n = int(v)
                except (TypeError, ValueError):
                    continue
                if n >= 0:
                    out[str(k)] = n
            return out
    except Exception as exc:
        log("WARN", f"read runs failed: {type(exc).__name__}: {exc}")
    return {}


def write_runs(runs: Dict[str, int]) -> None:
    clean: Dict[str, int] = {}
    for k, v in (runs or {}).items():
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n >= 0:
            clean[str(k)] = n
    atomic_write_json(RUNS_PATH, {"jobs": clean})


def job_max_runs(job: Dict[str, Any]) -> int:
    """Normalized max_runs for a job (0 = unlimited)."""
    raw = job.get("max_runs")
    if raw in (None, ""):
        return 0
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return 0
    return max(0, min(n, MAX_RUNS_CAP))


def run_count(jid: str) -> int:
    with _RUNS_LOCK:
        return int(read_runs().get(str(jid or ""), 0) or 0)


def bump_run_count(jid: str) -> int:
    """Atomically record one fire and return the new count."""
    key = str(jid or "")
    with _RUNS_LOCK:
        runs = read_runs()
        n = int(runs.get(key, 0) or 0) + 1
        runs[key] = n
        write_runs(runs)
    return n


def clear_run_count(jid: str) -> None:
    """Drop a stale count (new job with a reused id / removed job)."""
    key = str(jid or "")
    with _RUNS_LOCK:
        runs = read_runs()
        if key not in runs:
            return
        runs.pop(key, None)
        write_runs(runs)


def remaining_runs(job: Dict[str, Any]) -> Optional[int]:
    """None = unlimited; otherwise how many fires are left."""
    limit = job_max_runs(job)
    if not limit:
        return None
    return max(0, limit - run_count(str(job.get("id") or "")))


def read_content() -> Dict[str, Any]:
    """Last generated text per job id, for followup generators."""
    if not CONTENT_PATH.exists():
        return {}
    try:
        with open(CONTENT_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("content"), dict):
            return data["content"]
    except Exception as exc:
        log("WARN", f"read content failed: {type(exc).__name__}: {exc}")
    return {}


def write_content(content: Dict[str, Any]) -> None:
    atomic_write_json(CONTENT_PATH, {"content": content})


def record_content(jid: str, text: str) -> None:
    """Persist generated text so a followup job can reference it."""
    content = read_content()
    content[str(jid)] = {"text": str(text or "")[:8000], "ts": time.time()}
    if len(content) > CONTENT_CAP:
        for k in sorted(content, key=lambda x: content[x].get("ts", 0))[:len(content) - CONTENT_CAP]:
            content.pop(k, None)
    write_content(content)


# --------------------------------------------------------------------------- cron
def next_due(cron_expr: str, after: datetime) -> Optional[datetime]:
    """Next fire time strictly after ``after``; None for invalid expression."""
    try:
        return croniter(cron_expr, after).get_next(datetime)
    except Exception:
        return None


def is_due(job: Dict[str, Any], now: datetime, last: Optional[datetime],
           grace_seconds: int) -> Tuple[bool, str]:
    """Decide whether a job should fire now.

    Returns (should_fire, reason).  ``last`` is the last scheduled fire time
    (not the actual execution time) so cadence stays anchored to the cron grid.
    """
    cron_expr = str(job.get("cron") or "").strip()
    if not cron_expr:
        return False, "no cron", None
    base = last or now
    due = next_due(cron_expr, base)
    if due is None:
        return False, "bad cron", None
    if now < due:
        return False, "not yet", due
    late = (now - due).total_seconds()
    if late > grace_seconds:
        return False, f"missed ({int(late)}s ago)", due
    return True, "due", due


# --------------------------------------------------------------------------- sending
def _dws_cmd(args: List[str]) -> Tuple[Any, Dict[str, Any]]:
    dws = shutil.which("dws") or "dws"
    kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # The worker process has no console (CREATE_NO_WINDOW). The npm-generated
    # dws.CMD contains a `title %COMSPEC%` line that fails with rc=5 (and
    # swallows all output) when run from such a process — intermittent and
    # impossible to see in stderr. Bypass the CMD shim entirely and invoke
    # the underlying JS entry point with node.exe directly.
    if str(dws).lower().endswith((".cmd", ".bat")):
        pkg = Path(dws).resolve().parent
        js = pkg / "node_modules" / "dingtalk-workspace-cli" / "bin" / "dws.js"
        node = shutil.which("node") or "node"
        if js.exists():
            return [node, str(js)] + list(args), kwargs
    return [dws] + list(args), kwargs


def _dws_json(args: List[str]) -> Dict[str, Any]:
    cmd, kwargs = _dws_cmd(list(args) + ["-f", "json"])
    try:
        proc = subprocess.run(cmd, text=True, encoding="utf-8",
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=30, **kwargs)
        if proc.returncode != 0:
            return {}
        return json.loads(proc.stdout or "{}")
    except Exception as exc:
        log("WARN", f"dws json failed: {type(exc).__name__}")
        return {}


def resolve_at_open_ids(values: List[str]) -> List[str]:
    """Legacy at_user_ids (person names) -> openDingTalkId list.

    Never fails the whole send: an unresolvable name is warned and dropped.
    """
    out: List[str] = []
    for raw in values or []:
        name = str(raw or "").strip()
        if not name:
            continue
        data = _dws_json(["contact", "user", "search", "--query", name])
        rows = (data or {}).get("result") or []
        if len(rows) == 1 and isinstance(rows[0], dict):
            oid = rows[0].get("openDingTalkId")
            if oid:
                out.append(str(oid))
                continue
        log("WARN", f"at name '{name}' not resolved to a unique openDingTalkId, skip")
    return out


def _full_config() -> Dict[str, Any]:
    path = BASE_DIR / "config.json"
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _group_bot(group_name: str) -> Optional[Dict[str, Any]]:
    """Find the bot instance bound to ``group_name`` by exact match.

    Each bot in config.json carries its own webhook + secret for one group, so
    sending through it is inherently bound to that group — it can never leak
    a scheduled message into a different group, unlike ``--as user
    --chat-query <name>`` which resolves by a mutable display name.
    """
    name = str(group_name or "").strip()
    if not name:
        return None
    cfg = _full_config()
    for b in cfg.get("bots") or []:
        if str(b.get("group_name") or "").strip() == name:
            return b
    # Fallback: single-bot config has group_name at top level.
    if str(cfg.get("group_name") or "").strip() == name:
        return cfg
    return None


def _signed_webhook_url(webhook: str, secret: str) -> str:
    if not secret:
        return webhook
    ts = str(round(time.time() * 1000))
    string_to_sign = ts + "\n" + secret
    sign = urllib.parse.quote_plus(
        base64.b64encode(
            hmac.new(secret.encode(), string_to_sign.encode(), hashlib.sha256).digest()
        ).decode())
    sep = "&" if "?" in webhook else "?"
    return webhook + sep + "timestamp=" + ts + "&sign=" + sign


def send_group_webhook(group_name: str, message: str,
                       at_user_ids: Optional[List[str]] = None,
                       at_all: bool = False) -> bool:
    """Send a scheduled message via the group-bound bot webhook (as a bot).

    Webhooks are per-group, so this guarantees the message lands only in the
    group the job belongs to. Runs over plain HTTP — no dws CLI, no rc=5.
    """
    bot_cfg = _group_bot(group_name)
    if not bot_cfg:
        log("WARN", f"no bot webhook bound to group '{group_name}'")
        return False
    webhook = str(bot_cfg.get("webhook") or "").strip()
    if not webhook:
        log("WARN", f"bot for group '{group_name}' has no webhook")
        return False
    secret = str(bot_cfg.get("secret") or "")
    ids = [str(x).strip() for x in (at_user_ids or []) if str(x).strip()]
    payload: Dict[str, Any] = {
        "msgtype": "markdown",
        "markdown": {"title": "定时提醒", "text": str(message or "")},
    }
    if ids or at_all:
        payload["at"] = {"atUserIds": ids, "isAtAll": bool(at_all)}
    url = _signed_webhook_url(webhook, secret)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        log("WARN", f"webhook send failed group='{group_name}': {type(exc).__name__}: {exc}")
        return False
    if result.get("errcode") != 0:
        log("WARN", f"webhook rejected group='{group_name}': {str(result)[:200]}")
        return False
    log("INFO", f"sent (bot webhook) to group:{group_name}")
    return True


AI_ECHO_MARK = "🤖 [AI 发送]"


def _owner_identities() -> set:
    """Owner names / open-ids whose self-chat is the bot command console.

    Config-driven (direct_reply.self_open_dingtalk_id + query_whitelist
    entries), so no names are hardcoded here.
    """
    try:
        with open(BASE_DIR / "config.json", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        return set()
    ids = set()
    dr = cfg.get("direct_reply") or {}
    sid = str(dr.get("self_open_dingtalk_id") or "").strip()
    if sid:
        ids.add(sid)
    for x in (cfg.get("query_whitelist") or []):
        s = str(x or "").strip()
        if s:
            ids.add(s)
    return ids


def _mark_owner_echo(target: str, message: str) -> str:
    """Prefix the AI echo mark for scheduled person messages to the owner.

    A message sent ``--as user`` to the owner lands in the owner's self-chat
    and echoes back to the o2o listener as a ``self=True`` event. The marker
    makes the listener ignore it instead of treating its body as a new owner
    command (e.g. a generated daily report containing words like 输入/运行).
    """
    text = str(message or "")
    if text.startswith(AI_ECHO_MARK):
        return text
    if str(target or "").strip() in _owner_identities():
        return f"{AI_ECHO_MARK}\n{text}"
    return text


def send_message(target_kind: str, target: str, message: str,
                 at_user_ids: Optional[List[str]] = None,
                 at_open_dingtalk_ids: Optional[List[str]] = None,
                 at_all: bool = False) -> bool:
    """Send a plain/markdown message to a group or person via dws CLI.

    ``--as user`` only accepts ``--at-open-dingtalk-ids`` (NOT
    ``--at-user-ids``, which is bot/webhook-only). Legacy ``at_user_ids``
    are treated as person names and resolved through contact search;
    explicit open ids take precedence.
    """
    kind = "person" if str(target_kind or "").strip() in ("person", "user", "个人") else "group"
    if kind == "person":
        message = _mark_owner_echo(target, message)

    # Group jobs are delivered by the group's own bot webhook. The webhook is
    # bound to exactly one group, so a scheduled push can never be misrouted
    # to another group, and it avoids the flaky ``--as user --chat-query`` dws
    # path (rc=5) entirely. at names can't be resolved to webhook userIds, so
    # pass through explicit open ids only; the message still reaches the group.
    if kind == "group":
        at_ids = [str(x).strip() for x in (at_open_dingtalk_ids or []) if str(x).strip()]
        return send_group_webhook(target, message, at_ids, bool(at_all))

    flag = "--user-query" if kind == "person" else "--chat-query"
    args = [
        "chat", "+messages-send",
        "--as", "user",
        flag, str(target or "").strip(),
        "--body-stdin",
        "--markdown", "-",
        "--yes", "-f", "json",
    ]
    ids = [str(x).strip() for x in (at_open_dingtalk_ids or []) if str(x).strip()]
    if not ids and at_user_ids:
        ids = resolve_at_open_ids(at_user_ids)
    if at_all:
        args += ["--at-all"]
    if ids:
        args += ["--at-open-dingtalk-ids", ",".join(ids)]
    cmd, kwargs = _dws_cmd(args)
    # dws.exe occasionally exits rc=5 with no output from the detached worker
    # process (intermittent; always succeeds on an immediate retry in tests).
    # Serialize dws spawns within this process and retry a few times so a
    # transient failure never silently drops a scheduled push.
    for attempt in range(1, 4):
        try:
            with _DWS_LOCK:
                proc = subprocess.run(
                    cmd, input=str(message or ""), text=True, encoding="utf-8",
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, **kwargs)
        except Exception as exc:
            log("WARN", f"send failed {target_kind}:{target} attempt={attempt}: "
                        f"{type(exc).__name__}: {exc}")
            if attempt < 3:
                time.sleep(2)
                continue
            return False
        if proc.returncode != 0:
            log("WARN", f"send failed {target_kind}:{target} attempt={attempt} "
                        f"rc={proc.returncode} stderr={(proc.stderr or '')[:300]}")
            if attempt < 3:
                time.sleep(2)
                continue
            return False
        out = (proc.stdout or "").strip()
        try:
            data = json.loads(out)
            if isinstance(data, dict) and (data.get("ok") is False or data.get("success") is False):
                log("WARN", f"send rejected {target_kind}:{target}: {str(data)[:200]}")
                return False
        except Exception:
            pass
        if attempt > 1:
            log("INFO", f"sent to {kind}:{target} (retry {attempt})")
        else:
            log("INFO", f"sent to {kind}:{target}")
        return True
    return False


# --------------------------------------------------------------------------- commands
CMD = "/定时"

PARSE_SYSTEM = """你是定时任务解析器。把用户的话抽成 JSON，只输出严格 JSON，不要解释。
单任务字段：
- cron：标准 5 段 cron（分 时 日 月 周）。「每天9点」→"0 9 * * *"；「工作日18:30」→"30 18 * * 1-5"；「每周一10点」→"0 10 * * 1"；「每小时」→"0 * * * *"；「每5分钟」→"*/5 * * * *"；「每隔10分钟」→"*/10 * * * *"
- once：一次性任务填 true（只执行一次，到点后自动关闭）。周期任务不要填
- max_runs：正整数，周期任务最多执行几次，到次数后自动关闭。「只执行2次/共发2次/最多执行3次/发2次就停」→2、3、2；没说次数就不要填。一次性任务（once=true）不要填
- in_minutes：相对当前时间的分钟数，用于一次性任务。「立即/马上/现在」→0；「5分钟后」→5；「10分钟后」→10。与 once=true 配合，此时 cron 留空
- message：固定文案任务填要推送的内容原文（去掉时间措辞和@机器人名）；动态任务填一句简短说明
- target：要发给的群名或人名；没指定就留空
- target_kind：group 或 person；没指定就留空
- at_names：数组，用户说「艾特/@某人」时填被 @ 的人名；此时 target 仍是群名，不要改成 person
- generator：可选对象，仅当用户要「到点再查/再生成/再整理」内容时给出；固定文案提醒不要给
  格式 {"type":"websearch|llm|image|text2image|file_items","prompt":"优化后的清晰提示词","keyword":"检索词","answer_mode":"general"}
  选型：websearch=天气/新闻等需联网查证并整理的内容；llm=总结/咨询/文案生成；image=搜图；text2image=文生图；file_items=读取本地 JSON 文件按顺序逐条推送
  file_items 专用格式 {"type":"file_items","path":"绝对路径","items_key":"items","field":"card"}，items_key 默认 items，field 留空时自动取 card/text/content/t 等文本字段；不需要 prompt
  当任务带 file_items 且用户没说次数时，不要填 max_runs（由程序按文件条目数自动设置）
  prompt 必须把用户口语需求优化成清晰、可直接执行的提示词，不要保留「每天/几点」等时间措辞
多任务字段（用户一次要建多条、或带「延迟N分钟/然后」时必须用）：
- jobs：数组，每个元素是上面的单任务对象，并可额外带：
  - offset_minutes：整数，相对第 1 条任务 cron 的分钟偏移（「延迟2分钟」→2），不要自己算 cron
  - follow_ref：整数，1-based，表示本条要引用同批次第几条任务刚生成的内容（答案引用问题→1）
规则：
- 时间必须明确，含糊（如「以后」「有空」）时 cron 留空
- 「立即执行一次/马上发一次/现在发」→ once=true、in_minutes=0、cron 留空
- 「N分钟后执行/发」→ once=true、in_minutes=N、cron 留空
- 「立即/N分钟后发X，延迟M分钟再发Y」→ 两条 jobs 都带 once=true：第1条 in_minutes=0或N；第2条 offset_minutes=M、follow_ref=1（相对第1条的触发时间延迟M分钟，不要自己算时间）
- 固定文案任务中 message 必须保留用户要推送的原话，不要改写成命令
- 「艾特/@某人并说点什么」→ at_names 填人名、target 填群名（群聊默认当前群），不要把被 @ 的人当成 target_kind=person 私发
- 「每隔10分钟发一条十万个为什么，然后延迟2分钟告诉我们答案」→ 输出 jobs 两条：
  第1条 cron="*/10 * * * *" + generator.type=llm 出题；第2条 offset_minutes=2、follow_ref=1、generator.type=llm 且 prompt 写「给出上一题的答案并简要解释」
- 单任务输出 {"cron":"...","message":"...","target":"...","target_kind":"...","generator":{...}}（无 generator 时省略）；一次性任务输出 {"once":true,"in_minutes":0或N,"message":"...",...}
- 「立即执行一次」里的"立即"是触发时机，不要当成推送内容的一部分，从 message 里去掉
- 「只执行N次/一共N次/最多N次/N次后停止」是次数上限，填 max_runs=N 并保留周期 cron，不要改成 once=true、不要拆成多个一次性任务、不要把"N次"写进 message
- 例：「每隔2分钟私聊陈潘向他问好，只执行2次」→ {"jobs":[{"cron":"*/2 * * * *","message":"你好","target":"陈潘","target_kind":"person","max_runs":2}]}
- 用户说「读取电脑/本地目录里的文件 X，按 items 的顺序逐条发送」时用 file_items，path 原样保留绝对路径；不要把路径写进 prompt、不要选 llm/websearch，也不要拆成多条任务
- 例：「每隔2分钟 读取 D:/PhanthyWork/sources/ai-concepts-v1.json，依照items的顺序发送给我」→ {"jobs":[{"cron":"*/2 * * * *","message":"依次推送本地文件条目","target":"赖福彬","target_kind":"person","generator":{"type":"file_items","path":"D:/PhanthyWork/sources/ai-concepts-v1.json","items_key":"items","field":"card"}}]}
- 多任务输出 {"jobs":[{...},{...}]}；多任务里若整批有次数上限，给每条都填同样的 max_runs"""


def is_valid_cron(expr: str) -> bool:
    try:
        return bool(croniter.is_valid(str(expr or "")))
    except Exception:
        return False


def _shift_minute_field(field: str, off: int) -> str:
    """Shift a cron minute field by `off` minutes (mod 60)."""
    out = []
    for part in str(field).split(","):
        part = part.strip()
        if not part:
            continue
        if "/" in part:
            base, step = part.split("/", 1)
            step_n = int(step)
            if base == "*":
                start = 0
            elif "-" in base:
                start = int(base.split("-", 1)[0])
            else:
                start = int(base)
            out.append(f"{(start + off) % 60}-59/{step_n}")
        elif "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
            a, b = a + off, b + off
            if b < 60:
                out.append(f"{a}-{b}")
            else:
                out.append(f"{a}-59")
                out.append(f"0-{b - 60}")
        elif part == "*":
            out.append("*")
        else:
            out.append(str((int(part) + off) % 60))
    return ",".join(out)


def shift_cron_minutes(expr: str, offset: Any) -> Tuple[str, str]:
    """Shift the minute field of a 5-field cron; keep the other 4 fields."""
    parts = str(expr or "").split()
    if len(parts) != 5 or not is_valid_cron(expr):
        return "", "cron 表达式不合法"
    try:
        off = int(offset) % 60
    except (TypeError, ValueError):
        return "", "offset 无效"
    if off == 0:
        return " ".join(parts), ""
    shifted = " ".join([_shift_minute_field(parts[0], off)] + parts[1:])
    if not is_valid_cron(shifted):
        return "", f"偏移后 cron 不合法：{shifted}"
    return shifted, ""


def add_job(job: Dict[str, Any]) -> Tuple[bool, str]:
    """Append a job atomically; dedupe by (target_kind, target, cron, message).

    Returns (added, job_id_or_reason).
    """
    data = read_jobs()
    jobs = data.get("jobs", [])
    # One-shot jobs are never deduped: each "立即执行一次" must create a fresh
    # run even if the wording repeats.
    once = bool(job.get("once"))
    key = (str(job.get("target_kind") or "group"), str(job.get("target") or ""),
           str(job.get("cron") or ""), str(job.get("message") or ""),
           cg.dedupe_key(job.get("generator")), job_max_runs(job))
    if not once:
        for exist in jobs:
            if exist.get("once"):
                continue
            ek = (str(exist.get("target_kind") or "group"), str(exist.get("target") or ""),
                  str(exist.get("cron") or ""), str(exist.get("message") or ""),
                  cg.dedupe_key(exist.get("generator")), job_max_runs(exist))
            if ek == key and exist.get("enabled", False):
                return False, str(exist.get("id") or "duplicate")
    jid = str(job.get("id") or "").strip() or f"job_{int(time.time())}"
    record = {
        "id": jid,
        "enabled": True,
        "cron": str(job.get("cron") or ""),
        "target_kind": str(job.get("target_kind") or "group"),
        "target": str(job.get("target") or ""),
        "message": str(job.get("message") or ""),
        "at_user_ids": job.get("at_user_ids") or [],
        "at_open_dingtalk_ids": job.get("at_open_dingtalk_ids") or [],
        "at_all": bool(job.get("at_all") or False),
        "generator": cg.normalize(job.get("generator")),
    }
    limit = 0 if once else job_max_runs(job)
    gen_spec = cg.normalize(job.get("generator"))
    if not once and gen_spec.get("type") == "file_items" and not limit:
        # One fire per item, in file order; stop automatically after the last.
        total, ferr = cg.file_items_count(job.get("generator"))
        if ferr or total <= 0:
            return False, f"本地文件任务不可用：{ferr or '文件里没有条目'}"
        limit = min(total, MAX_RUNS_CAP)
        log("INFO", f"file_items auto max_runs={limit} "
                    f"path={gen_spec.get('path')}")
    if limit:
        record["max_runs"] = limit
    if once:
        record["once"] = True
        record["in_minutes"] = int(job.get("in_minutes") or 0)
        record["run_at"] = str(job.get("run_at") or "")
    jobs.append(record)
    data["jobs"] = jobs
    atomic_write_json(JOBS_PATH, data)
    # A job id may be reused (imports/manual edits) while an old count is
    # still on disk; start the new job from zero.
    try:
        clear_run_count(jid)
    except Exception as exc:
        log("WARN", f"clear runs for {jid} failed: {type(exc).__name__}: {exc}")
    return True, jid


def disable_job(jid: str) -> bool:
    """Mark a job disabled (used after a one-shot fires). Keeps it in the list
    so the user can see it ran, but it will never fire again."""
    data = read_jobs()
    jobs = data.get("jobs", [])
    changed = False
    for j in jobs:
        if str(j.get("id") or "") == str(jid or ""):
            j["enabled"] = False
            changed = True
            break
    if changed:
        atomic_write_json(JOBS_PATH, data)
    return changed


def remove_job(jid: str) -> bool:
    data = read_jobs()
    jobs = data.get("jobs", [])
    kept = [j for j in jobs if str(j.get("id") or "") != str(jid or "")]
    if len(kept) == len(jobs):
        return False
    data["jobs"] = kept
    atomic_write_json(JOBS_PATH, data)
    state = read_state()
    state.pop(str(jid or ""), None)
    write_state(state)
    content = read_content()
    if content.pop(str(jid or ""), None) is not None:
        write_content(content)
    try:
        clear_run_count(str(jid or ""))
    except Exception:
        pass
    return True


def list_jobs() -> List[Dict[str, Any]]:
    return [j for j in read_jobs().get("jobs", []) if isinstance(j, dict)]


_WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def cron_human_text(expr: str) -> str:
    """把标准 5 段 cron 翻成大白话（如 '每天 09:38'）。"""
    raw = str(expr or "").strip()
    if not raw or not is_valid_cron(raw):
        return "时间无效"
    parts = raw.split()
    if len(parts) != 5:
        return f"按 cron {raw}"
    minute, hour, dom, month, dow = parts

    def _weekday_names():
        if dom == "*" and month == "*" and re.match(r"^[0-7](?:,[0-7])*$", dow):
            return "、".join(_WEEKDAY_CN[6 if int(d) == 0 else int(d) - 1]
                             for d in dow.split(","))
        return ""

    if dom == "*" and month == "*" and dow == "*":
        day_text = "每天"
    elif dom == "*" and month == "*" and dow in ("1-5", "1,2,3,4,5"):
        day_text = "工作日"
    elif dom == "*" and month == "*" and dow in ("0,6", "6,0", "0,7", "7,0"):
        day_text = "周末"
    elif dom == "*" and month == "*" and _weekday_names():
        day_text = f"每{_weekday_names()}"
    elif dom.isdigit() and month == "*" and dow == "*":
        day_text = f"每月 {int(dom)} 日"
    elif dom.isdigit() and month.isdigit() and dow == "*":
        day_text = f"每年 {int(month)} 月 {int(dom)} 日"
    else:
        day_text = ""

    if minute.startswith("*/") and hour == "*" and dom == "*" and month == "*" and dow == "*":
        n = minute[2:]
        return f"每 {n} 分钟" if n.isdigit() else f"按 cron {raw}"
    if minute == "*" and hour == "*" and dom == "*" and month == "*" and dow == "*":
        return "每分钟"
    if minute.isdigit() and hour == "*" and dom == "*" and month == "*" and dow == "*":
        return f"每小时的第 {int(minute)} 分"
    if minute.isdigit() and hour.startswith("*/") and dom == "*" and month == "*" and dow == "*":
        n = hour[2:]
        return f"每 {n} 小时的第 {int(minute)} 分" if n.isdigit() else f"按 cron {raw}"
    if minute.isdigit() and hour.isdigit() and day_text:
        return f"{day_text} {int(hour):02d}:{int(minute):02d}"
    if minute.isdigit() and re.match(r"^\d+(?:,\d+)*$", hour) and day_text:
        joined = "、".join(f"{int(h):02d}:{int(minute):02d}" for h in hour.split(","))
        return f"{day_text} {joined}"
    return f"按 cron {raw}"


def job_target_text(job: Dict[str, Any]) -> str:
    kind = str(job.get("target_kind") or "group").strip()
    target = str(job.get("target") or "").strip()
    if kind == "person":
        return f"私聊发给「{target}」" if target else "私聊发送"
    return f"发到群「{target}」" if target else "发到群"


def job_next_text(job: Dict[str, Any]) -> str:
    if job.get("once"):
        run_at_raw = str(job.get("run_at") or "")
        try:
            run_at = datetime.fromisoformat(run_at_raw)
        except Exception:
            return "一次性（时间异常）"
        delta = (run_at - datetime.now()).total_seconds()
        if delta <= 5:
            return "立即执行一次"
        return f"{run_at.strftime('%Y-%m-%d %H:%M')} 一次性"
    expr = str(job.get("cron") or "")
    nxt = next_due(expr, datetime.now()) if is_valid_cron(expr) else None
    base = nxt.strftime("%Y-%m-%d %H:%M") if nxt else "无效 cron"
    left = remaining_runs(job)
    return f"{base}（还剩 {left} 次）" if left is not None else base


def _normalize_job_dict(obj: Any, default_target: str,
                        self_target: str = "") -> Tuple[Optional[Dict[str, Any]], str]:
    """Validate one raw LLM job object -> ready-to-add job dict."""
    if not isinstance(obj, dict):
        return None, "解析结果格式错误"
    cron_expr = str(obj.get("cron") or "").strip()
    has_offset = obj.get("offset_minutes") not in (None, "")
    once = bool(obj.get("once"))
    in_minutes_raw = obj.get("in_minutes")
    has_in_minutes = in_minutes_raw not in (None, "")
    # A job needs either a cron (recurring) or a relative/once trigger.
    if not cron_expr and not has_offset and not once and not has_in_minutes:
        return None, "没识别出明确时间，请说清「每天几点/每周几」或「N分钟后/立即」"
    if cron_expr and not is_valid_cron(cron_expr):
        return None, "cron 表达式不合法"
    in_minutes: Optional[int] = None
    if has_in_minutes:
        try:
            in_minutes = int(in_minutes_raw)
            if in_minutes < 0:
                raise ValueError
        except (TypeError, ValueError):
            return None, "in_minutes 必须是非负整数"
        once = True  # in_minutes always means one-shot
    max_runs = 0
    raw_max = obj.get("max_runs")
    if raw_max is not None and str(raw_max).strip():
        raw_s = str(raw_max).strip()
        # digit-only keeps "2" / 2 valid while rejecting 1.5, -1, True, "2次".
        # Note: 0 must NOT be treated as False here (0 == False in Python).
        if not raw_s.isdigit():
            return None, f"max_runs 必须是 1~{MAX_RUNS_CAP} 的整数"
        max_runs = int(raw_s)
        if max_runs <= 0 or max_runs > MAX_RUNS_CAP:
            return None, f"max_runs 必须是 1~{MAX_RUNS_CAP} 的整数"
    if once:
        max_runs = 0  # a one-shot is already a single run
    message = str(obj.get("message") or "").strip()
    kind = str(obj.get("target_kind") or "").strip()
    if kind not in ("group", "person"):
        kind = "group"
    # A job created in a group MUST post back to that same group. Never let
    # the LLM's parsed target redirect it (that is how scheduled pushes end up
    # in the wrong group). Only private-chat jobs (no default_target) may use
    # an explicitly stated target.
    default = str(default_target or "").strip()
    if kind == "group" and default:
        target = default
    else:
        target = str(obj.get("target") or "").strip() or default
    if not target and str(self_target or "").strip():
        # 「发给我」: the caller resolved the current speaker as the DM target.
        target, kind = str(self_target).strip(), "person"
    if not target:
        return None, "没指定发到哪个群/人（私聊时需写明目标）"
    out: Dict[str, Any] = {"cron": cron_expr, "message": message,
                           "target": target, "target_kind": kind}
    if max_runs:
        out["max_runs"] = max_runs
    if once:
        out["once"] = True
        out["in_minutes"] = int(in_minutes or 0)
    at_names = obj.get("at_names")
    if isinstance(at_names, list):
        names = [str(x).strip() for x in at_names if str(x).strip()]
        if names:
            out["at_user_ids"] = names
    gen = cg.normalize(obj.get("generator"))
    if gen and gen.get("type") != "text":
        is_file = gen.get("type") == "file_items"
        if is_file:
            if not str(gen.get("path") or "").strip():
                return None, "本地文件任务缺少 path"
        elif not str(gen.get("prompt") or gen.get("keyword") or "").strip():
            return None, "动态任务缺少生成提示词"
        out["generator"] = gen
        # Dynamic jobs generate their content at fire time; message may be empty.
        if not message:
            raw = Path(str(gen.get("path") or "")).name if is_file else str(gen.get("prompt") or "")
            out["message"] = raw[:40]
    elif not message:
        return None, "没识别出要推送的内容"
    if obj.get("offset_minutes") not in (None, ""):
        try:
            out["offset_minutes"] = int(obj["offset_minutes"])
        except (TypeError, ValueError):
            return None, "offset_minutes 必须是整数"
    if obj.get("follow_ref") not in (None, ""):
        try:
            out["follow_ref"] = int(obj["follow_ref"])
        except (TypeError, ValueError):
            return None, "follow_ref 必须是整数"
    return out, ""


def parse_nl_jobs(text: str, llm_fn, default_target: str = "",
                  self_target: str = "") -> Tuple[List[Dict[str, Any]], str]:
    """Extract one or many jobs from natural language. Returns (jobs, error)."""
    if not callable(llm_fn):
        return [], "解析器未就绪"
    try:
        raw = llm_fn(
            [{"role": "system", "content": PARSE_SYSTEM},
             {"role": "user", "content": str(text or "")[:500]}],
            max_tokens=600, temperature=0,
        )
    except Exception as exc:
        return [], f"解析失败：{type(exc).__name__}"
    raw = str(raw or "").strip().strip("`")
    if raw.lower().startswith("json"):
        raw = raw[4:].strip()
    import re as _re
    m = _re.search(r"\{.*\}", raw, _re.S)
    if not m:
        return [], "没听懂，试试「每天9点提醒群里发日报」"
    try:
        obj = json.loads(m.group(0))
    except Exception:
        return [], "解析结果格式错误"
    raws = obj.get("jobs") if isinstance(obj, dict) and isinstance(obj.get("jobs"), list) else [obj]
    jobs: List[Dict[str, Any]] = []
    for r in raws:
        j, err = _normalize_job_dict(r, default_target, self_target)
        if err:
            return [], err
        jobs.append(j)
    if not jobs:
        return [], "没解析出任务"
    return jobs, ""


def parse_nl_job(text: str, llm_fn, default_target: str = "",
                 self_target: str = "") -> Tuple[Optional[Dict[str, Any]], str]:
    """Backward-compatible single-job wrapper around parse_nl_jobs()."""
    jobs, err = parse_nl_jobs(text, llm_fn, default_target, self_target)
    if err:
        return None, err
    return jobs[0], ""


def resolve_batch(jobs: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], str]:
    """Assign ids, apply offsets, resolve follow_ref -> follow_job.

    Recurring jobs: offset_minutes shifts the cron minute field.
    One-shot jobs: in_minutes/offset_minutes are resolved into an absolute
    ``run_at`` timestamp (offset is relative to the first job's trigger time).
    """
    out = [dict(j) for j in jobs]
    # A batch-level "只执行N次" applies to every linked job, so a followup
    # (e.g. the delayed answer) stops together with the job that triggers it.
    limits = [job_max_runs(j) for j in out if j.get("max_runs")]
    shared = limits[0] if limits else 0
    if shared:
        for j in out:
            if not j.get("max_runs") and not j.get("once"):
                j["max_runs"] = shared
    # Millisecond stamp + monotonic sequence: two batches created within the
    # same millisecond must not collide (they would share in-flight state and
    # one would be dropped).
    global _ID_SEQ
    with _ID_SEQ_LOCK:
        _ID_SEQ += 1
        seq = _ID_SEQ
    stamp = int(time.time() * 1000)
    for i, j in enumerate(out):
        j["id"] = f"job_{stamp}_{seq}_{i + 1}"

    # Compute absolute trigger times for one-shot jobs. The first job anchors
    # at now+in_minutes; later jobs are now_first + offset_minutes, so
    # "5分钟后发题，延迟2分钟发答案" -> t+5 and t+7.
    created = datetime.now()
    first_trigger: Optional[datetime] = None
    for i, j in enumerate(out):
        if not j.get("once"):
            continue
        off = int(j.get("offset_minutes") or 0)
        if i == 0:
            base_min = int(j.get("in_minutes") or 0)
            trigger = created + timedelta(minutes=base_min)
            first_trigger = trigger
        else:
            anchor = first_trigger if first_trigger is not None else created
            trigger = anchor + timedelta(minutes=off)
        j["run_at"] = trigger.isoformat(timespec="seconds")
        j["cron"] = ""

    base = out[0].get("cron") if out else ""
    for j in out:
        off = int(j.pop("offset_minutes", 0) or 0)
        if off and not j.get("once"):
            # recurring offset only
            expr, err = shift_cron_minutes(base, off)
            if err:
                return [], err
            j["cron"] = expr
    for i, j in enumerate(out):
        ref = int(j.pop("follow_ref", 0) or 0)
        if ref:
            if not (1 <= ref <= len(out)) or ref == i + 1:
                return [], f"follow_ref {ref} 无效（只能引用同批次更早的任务）"
            gen = dict(j.get("generator") or {})
            gen["type"] = "followup"
            gen["follow_job"] = out[ref - 1]["id"]
            if not str(gen.get("prompt") or "").strip():
                gen["prompt"] = "根据参考内容给出答案并简要说明"
            j["generator"] = cg.normalize(gen)
    return out, ""


def _create_jobs_reply(jobs: List[Dict[str, Any]]) -> str:
    lines = [f"批量创建结果（{len(jobs)} 条）："] if len(jobs) > 1 else []
    for job in jobs:
        added, jid = add_job(dict(job))
        if not added:
            if str(jid).startswith("本地文件任务不可用"):
                lines.append(f"- 创建失败：{jid}")
            else:
                lines.append(f"- 已有相同任务（ID={jid}），未重复创建")
        else:
            # Read back the persisted record: file_items jobs get an automatic
            # max_runs (item count) that is not present in the pre-add dict.
            created = next((j for j in list_jobs()
                            if str(j.get("id")) == str(jid)), None) or job
            when = "一次性" if job.get("once") else str(job.get("cron") or "")
            limit = 0 if job.get("once") else job_max_runs(created)
            if limit:
                when += f"（最多 {limit} 次）"
            lines.append(f"- 已创建 ID={jid}：{when} → {job['target_kind']}:{job['target']}"
                         f"，内容「{job['message'][:40]}」，下次 {job_next_text(created)}")
    return "\n".join(lines)


def _pending_key(cid, sender):
    return (str(cid or ""), str(sender or ""))


def _prune_pending():
    now_ts = time.time()
    for key in list(_PENDING):
        if now_ts - float(_PENDING[key].get("ts", 0)) > _PENDING_TTL:
            _PENDING.pop(key, None)

# 「发给我 / 发送给我 / 推送给我 / 私聊我」in a private chat means the speaker.
# Rewrite to an explicit person name before parsing and also pass a fallback
# target, because an LLM parser may still leave target empty.
_SELF_TARGET_RE = re.compile(
    r"(发送给我|推送给我|发给我|私聊发给我|私聊我|发到我|发我|给我)")


def handle_command(sender: str, sender_id: str, conversation_id: str,
                   content: str, reply, llm_fn=None, default_target: str = "",
                   require_confirm: bool = False) -> bool:
    """Route /定时 commands from group or private chat. Returns True if consumed.

    Permission: create/delete/list/next are admin-only (reuse feedback_patch_ctl.is_admin).
    ``default_target`` is the current group name in group chats.
    ``require_confirm`` holds NL-routed create commands for an explicit
    ``/定时 确认`` so casual chat cannot silently create a job.
    """
    from feedback_patch_ctl import is_admin as _is_admin
    raw = str(content or "").strip()
    if not (raw == CMD or raw.startswith(CMD + " ") or raw.startswith(CMD + "\t")):
        return False
    if not _is_admin(sender, sender_id):
        reply("只有管理员能操作定时任务。")
        return True

    arg = raw[len(CMD):].strip()
    if not arg or arg == "帮助":
        reply(f"用法：\n{CMD} 每天9点 提醒群里发日报（周期）\n"
              f"{CMD} 立即执行一次 xxx（一次性）\n"
              f"{CMD} 5分钟后 xxx（一次性）\n"
              f"{CMD} 立即发一道题，延迟2分钟给答案（联动）\n"
              f"{CMD} 每隔2分钟私聊陈潘问好，只执行2次（次数上限）\n"
              f"{CMD} 每隔2分钟 读取本地文件 X，按 items 顺序发给我（逐条推送）\n"
              f"{CMD} 列表｜{CMD} 删除 <ID>｜{CMD} 下次 <ID>")
        return True

    if arg == "列表":
        jobs = list_jobs()
        if not jobs:
            reply("当前没有定时任务。")
        else:
            lines = [f"定时任务（{len(jobs)} 个）："]
            for j in jobs:
                limit = job_max_runs(j)
                cap = f"｜最多 {limit} 次（剩 {remaining_runs(j)} 次）" if limit else ""
                desc = str(j.get("message") or "").strip() or cg.describe(j.get("generator"))
                when = "一次性" if j.get("once") else cron_human_text(j.get("cron"))
                lines.append(f"- {j.get('id')}｜{when}，{job_target_text(j)}"
                             f"｜下次 {job_next_text(j)}｜{'已开启' if j.get('enabled') else '已关闭'}"
                             f"｜{desc}{cap}")
            reply("\n".join(lines))
        return True

    if arg.startswith("删除"):
        jid = arg[2:].strip()
        if not jid:
            reply(f"用法：{CMD} 删除 <ID>（先用「{CMD} 列表」看 ID）")
        else:
            reply(f"已删除任务 {jid}" if remove_job(jid) else f"没找到任务 {jid}")
        return True

    if arg.startswith("下次"):
        jid = arg[2:].strip()
        job = next((j for j in list_jobs() if str(j.get("id")) == jid), None)
        reply(f"{jid} 下次触发：{job_next_text(job)}" if job else f"没找到任务 {jid}")
        return True

    key = _pending_key(conversation_id, sender)
    _prune_pending()

    if arg in ("确认", "取消"):
        item = _PENDING.pop(key, None)
        if not item:
            reply("没有待确认的定时任务。")
            return True
        if arg == "取消":
            reply("已取消创建定时任务。")
            return True
        jobs = item.get("jobs") or ([item["job"]] if item.get("job") else [])
        reply(_create_jobs_reply([dict(j) for j in jobs]))
        return True

    # 创建：自然语言 → 一条或多条 cron 任务
    self_target = ""
    parse_text = arg
    if not default_target and str(sender or "").strip() and _SELF_TARGET_RE.search(arg):
        self_target = str(sender).strip()
        parse_text = _SELF_TARGET_RE.sub(f"私聊发给{self_target}", arg, count=1)
    jobs, err = parse_nl_jobs(parse_text, llm_fn, default_target, self_target)
    if err:
        reply(err)
        return True
    jobs, err = resolve_batch(jobs)
    if err:
        reply(err)
        return True
    if require_confirm:
        _PENDING[key] = {"jobs": jobs, "ts": time.time()}
        lines = [f"待确认定时任务（{len(jobs)} 条）："]
        for i, j in enumerate(jobs, 1):
            limit = 0 if j.get("once") else job_max_runs(j)
            cap = f"｜最多 {limit} 次" if limit else ("｜一次性" if j.get("once") else "")
            when = str(j.get("cron") or "") + cap
            lines.append(f"{i}. {when} → {j['target_kind']}:{j['target']}"
                         f"｜内容「{j['message'][:30]}」｜生成 {cg.describe(j.get('generator'))}")
        lines.append(f"回复「{CMD} 确认」创建，「{CMD} 取消」放弃。")
        reply("\n".join(lines))
        return True
    reply(_create_jobs_reply(jobs))
    return True


# --------------------------------------------------------------------------- daemon
def _deliver_job(job: Dict[str, Any], due_dt: Optional[datetime],
                 gen_timeout: int, once: bool, disable_after: bool = False) -> None:
    """Generate content and send, in a background thread.

    The scheduler loop must never wait on a slow generator (websearch/LLM) or
    on network I/O, otherwise every other job is delayed by up to gen_timeout.
    """
    jid = str(job.get("id") or "")
    try:
        target_kind = str(job.get("target_kind") or "group")
        target = str(job.get("target") or "").strip()
        message = str(job.get("message") or "").strip()
        gen = job.get("generator")
        if isinstance(gen, dict) and str(gen.get("type") or "text").lower() != "text":
            gen_job = job
            gtyp = str(gen.get("type") or "").lower()
            if gtyp == "followup":
                gen_job = dict(job)
                g2 = dict(gen)
                g2["follow_text"] = str(
                    (read_content().get(str(gen.get("follow_job") or "")) or {}).get("text") or "")
                gen_job["generator"] = g2
            elif gtyp == "file_items":
                # Persisted run count is the cursor: fire N -> items[N-1].
                gen_job = dict(job)
                g2 = dict(gen)
                g2["cursor"] = max(0, run_count(jid) - 1)
                gen_job["generator"] = g2
            text, gerr = cg.generate(gen_job, timeout=gen_timeout)
            if gerr:
                log("WARN", f"job {jid} generator failed: {gerr}")
            if gtyp == "file_items" and str(gerr or "").startswith("已发完"):
                # File shrank or max_runs was missing: stop instead of looping
                # forever and sending "content generation failed" each tick.
                disable_after = True
            message = str(text or gen.get("fallback") or "").strip()
            if text:
                record_content(jid, text)
            elif not message:
                # Never silently swallow a fired job: tell the group the
                # dynamic content could not be produced this time.
                message = f"⚠️ 定时任务内容生成失败，未能推送「{str(job.get('message') or '')[:60]}」"
                log("WARN", f"job {jid} generator empty, sending failure notice")
        if not target or not message:
            log("WARN", f"job {jid} missing target/message, skip")
            return
        ok = send_message(target_kind, target, message,
                          job.get("at_user_ids"),
                          job.get("at_open_dingtalk_ids"),
                          bool(job.get("at_all")))
        if not ok:
            log("WARN", f"job {jid} send failed, marked run to avoid retry storm")
    except Exception as exc:
        log("ERROR", f"job {jid} deliver crashed: {type(exc).__name__}: {exc}")
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.discard(jid)
        if once or disable_after:
            with _JOBS_LOCK:
                disable_job(jid)
            log("INFO", f"job {jid} "
                        f"{'one-shot' if once else 'max_runs reached'} fired, disabled")


def daemon(cfg: Dict[str, Any] | None = None) -> None:
    """Polling loop; registered as a thread in unified_workers.main()."""
    cfg = cfg or {}
    poll = max(5, int(cfg.get("poll_seconds", 20) or 20))
    grace = max(0, int(cfg.get("grace_seconds", 300) or 300))
    gen_timeout = max(10, int(cfg.get("generator_timeout_seconds", 90) or 90))
    log("INFO", f"scheduler started poll={poll}s grace={grace}s gen_timeout={gen_timeout}s jobs={JOBS_PATH.name}")
    last_mtime = 0.0
    jobs_cache: List[Dict[str, Any]] = []
    state = read_state()
    next_check: Dict[str, datetime] = {}

    while _running:
        start = time.time()
        try:
            mtime = JOBS_PATH.stat().st_mtime if JOBS_PATH.exists() else 0.0
            if mtime != last_mtime:
                data = read_jobs()
                jobs_cache = [j for j in data.get("jobs", []) if isinstance(j, dict)]
                last_mtime = mtime
                log("INFO", f"jobs reloaded: {len(jobs_cache)} job(s)")

            now = datetime.now()
            changed = False
            for job in jobs_cache:
                jid = str(job.get("id") or "").strip()
                if not jid or not job.get("enabled", False):
                    continue
                chk = next_check.get(jid)
                if chk and now < chk:
                    continue
                with _INFLIGHT_LOCK:
                    if jid in _INFLIGHT:
                        continue

                once = bool(job.get("once"))
                limit = 0 if once else job_max_runs(job)
                if limit and run_count(jid) >= limit:
                    # Persisted count says we are done (e.g. worker restarted
                    # after the last run, before the disable landed).
                    log("INFO", f"job {jid} reached max_runs={limit}, disable")
                    with _JOBS_LOCK:
                        disable_job(jid)
                    jobs_cache = [j for j in jobs_cache if str(j.get("id")) != jid]
                    continue
                if once:
                    # One-shot: fire at absolute run_at, then disable itself.
                    try:
                        run_at = datetime.fromisoformat(str(job.get("run_at") or ""))
                    except Exception:
                        log("WARN", f"job {jid} one-shot has bad run_at, disable")
                        disable_job(jid)
                        jobs_cache = [j for j in jobs_cache if str(j.get("id")) != jid]
                        continue
                    if now < run_at:
                        # Poll again exactly at run_at (immediate jobs: now).
                        next_check[jid] = run_at if (run_at - now).total_seconds() < poll else datetime.fromtimestamp(now.timestamp() + poll)
                        continue
                    late = (now - run_at).total_seconds()
                    if late > grace:
                        log("WARN", f"job {jid} one-shot overdue {int(late)}s, skip")
                        disable_job(jid)
                        jobs_cache = [j for j in jobs_cache if str(j.get("id")) != jid]
                        continue
                    fire, reason, due_dt = True, "due", run_at
                else:
                    last_raw = state.get(jid)
                    if not last_raw:
                        try:
                            itr = croniter(str(job.get("cron") or ""), now)
                            prev = itr.get_prev(datetime)
                            # If we are still inside the grace window of this
                            # cron slot (e.g. job created at 10:17:51, worker
                            # sees it at 10:18:05 for "18 10 * * *"), anchor
                            # one slot earlier so is_due() fires THIS slot.
                            # Otherwise the first run is wrongly skipped to
                            # tomorrow. Slots older than grace stay skipped.
                            if (now - prev).total_seconds() <= grace:
                                anchor = croniter(str(job.get("cron") or ""), prev).get_prev(datetime)
                            else:
                                anchor = prev
                            last_raw = anchor.isoformat(timespec="seconds")
                        except Exception:
                            last_raw = now.isoformat(timespec="seconds")
                        state[jid] = last_raw
                        changed = True
                        log("INFO", f"job {jid} anchored at {last_raw}")
                    fire, reason, due_dt = is_due(
                        job, now, datetime.fromisoformat(last_raw), grace)
                if not fire:
                    if reason.startswith("bad cron"):
                        log("WARN", f"job {jid} bad cron: {job.get('cron')}")
                    elif reason.startswith("missed"):
                        # last fire is far in the past (job was disabled, or
                        # the host was off for hours). Re-anchor to the current
                        # cron slot, otherwise `due` stays in the past forever
                        # and the job never fires again (stuck "missed").
                        try:
                            anchor = croniter(str(job.get("cron") or ""), now).get_prev(datetime)
                            state[jid] = anchor.isoformat(timespec="seconds")
                            changed = True
                            log("INFO", f"job {jid} re-anchored after long gap -> {state[jid]}")
                        except Exception:
                            pass
                    next_check[jid] = datetime.fromtimestamp(now.timestamp() + poll)
                    continue

                # Mark as fired immediately, then hand the slow part off to a
                # background thread so this loop stays responsive.
                mark = (due_dt or now).isoformat(timespec="seconds")
                state[jid] = mark
                changed = True
                with _INFLIGHT_LOCK:
                    if jid in _INFLIGHT:
                        continue
                    _INFLIGHT.add(jid)
                reached = False
                is_file_items = (isinstance(job.get("generator"), dict)
                                 and str(job["generator"].get("type") or "").lower()
                                 == "file_items")
                if limit or is_file_items:
                    count = bump_run_count(jid)
                    reached = bool(limit) and count >= limit
                    log("INFO", f"job {jid} run {count}"
                                + (f"/{limit}" if limit else " (file_items cursor)"))
                threading.Thread(
                    target=_deliver_job,
                    args=(dict(job), due_dt, gen_timeout, once, reached),
                    daemon=True, name=f"sched-deliver-{jid[-8:]}",
                ).start()
                if once or reached:
                    # Disabled by _deliver_job when it finishes; keep it out of
                    # this loop meanwhile so it cannot fire a second time.
                    jobs_cache = [j for j in jobs_cache if str(j.get("id")) != jid]
                    continue
                next_check[jid] = datetime.fromtimestamp(now.timestamp() + poll)
            if changed:
                write_state(state)
        except Exception as exc:
            log("ERROR", f"scheduler tick crashed: {type(exc).__name__}: {exc}")
        elapsed = time.time() - start
        for _ in range(max(1, poll - int(elapsed))):
            if not _running:
                break
            time.sleep(1)


if __name__ == "__main__":
    while _running:
        time.sleep(3600)
