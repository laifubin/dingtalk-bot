#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified group-chat service for 示例群聊.

Merges the three former group daemons into ONE process with ONE shared
message subscription plus per-group recall subscriptions:

  * bot.py          -> main @bot-a assistant (``g.process_event``)
  * group_chat.py   -> owner-identity "代聊" auto-chat
  * companion.py    -> webhook-identity "陪聊" auto-chat
  * recall events   -> one `--kind group --events recall` listener per group
    (`--kind all-group` rejects recall events, so the shared message stream
    cannot deliver them; without these listeners recalls rely on the slower
    local archive-vs-list diff scan in direct_reply.py).

Previously each daemon started its own Python process and its own
``dws event +listen-im --kind group`` listener; 代聊 and 陪聊 even subscribed
to the *exact same* full-group stream and coordinated via state files.  Now a
single full-group stream is de-duplicated once and dispatched to the right
handler, which removes duplicate replies and the cross-process state race.

Design notes / compatibility:
  * ``bot.py`` stays a pure library (imported as ``g``).  Its ``main()`` is no
    longer used here, but the file is kept so ``direct_reply.py`` (private
    chat, intentionally NOT merged) keeps working and rollback is trivial.
  * All original state / seen / log file paths are preserved, so the legacy
    three-daemon setup can be restored by simply launching the old files.
  * The main assistant keeps the server-side ``--query bot-a`` behaviour
    by filtering with ``g.is_genuine_mention`` locally.
  * Only ONE listener is spawned, with stdin held open (dws treats EOF as a
    shutdown signal).
"""
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import bot as g
import dws_direct
import oa_approval as oa_appr
import feedback_patch_ctl as fpc  # owner-only feedback patch review/merge + hot reload
import dev_request as dreq  # owner-only dev-request queue (/需求)
import forward_msg as fwd  # owner-only chat forwarding (/转发给 /发送)
import org_calendar as cal  # read-only organization calendar lookup (/日程)
import command_help as cmd_help  # unified "/指令 帮助" answers
import scheduler as sched  # /定时 cron scheduled tasks
# Recall events can only arrive on a GROUP subscription (`--kind all-direct`
# rejects `--events recall`).  The private-chat service owns the archive log,
# the recall record file and the DM delivery, so we import it as a library.
# Its signal handlers are registered in main(), not at import time, so this
# import cannot override ours.
import direct_reply as dr

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CFG = g.CFG
GROUP_ID = CFG["conversation_id"]

# owner 2026-12-08：巡检器 + 需求扫描曾是这里的后台线程，但群聊重启会连带
# 中断它们。现已拆到独立进程 unified_workers.py，群聊/私聊重启互不影响。
# owner 2026-12-04：多群多机器人——两个实例各管一个群。
GROUP_IDS = {
    str(b.get("conversation_id") or "").strip(): b
    for b in (CFG.get("bots") or [])
    if str(b.get("conversation_id") or "").strip()
}

# --- service-owned files (new) -------------------------------------------
LOG_PATH = os.path.join(BASE_DIR, "group_services.log")
STDERR_PATH = os.path.join(BASE_DIR, "group_services_listener_stderr.log")

# --- legacy state files (kept for compatibility / rollback) -------------
MAIN_SEEN_PATH = g.SEEN_PATH                       # seen.json
GROUP_CHAT_STATE = os.path.join(BASE_DIR, "group_chat_state.json")
GROUP_CHAT_SEEN = os.path.join(BASE_DIR, "group_chat_seen.json")
COMPANION_STATE = g.COMPANION_STATE_PATH          # companion_state.json
COMPANION_SEEN = os.path.join(
    BASE_DIR, (CFG.get("companion") or {}).get("seen_file", "companion_seen.json")
)

GC = CFG.get("group_chat") or {}
COMP = CFG.get("companion") or {}
GC_SELF_ID = GC.get("self_open_dingtalk_id") or CFG["query_whitelist"][0]
GC_ENABLE_CMD = GC.get("enable_command", "/开启滴滴代聊")
GC_DISABLE_CMD = GC.get("disable_command", "/关闭滴滴代聊")
GC_PER_USER_COOLDOWN = GC.get("per_user_cooldown_seconds", 30)
GC_MIN_INTERVAL = GC.get("min_reply_interval_seconds", 3)
GC_MAX_CHARS = GC.get("max_reply_chars", 100)
GC_SEEN_CAP = GC.get("seen_cap", 300)
COMP_PER_USER_COOLDOWN = COMP.get("per_user_cooldown_seconds", 15)
COMP_MIN_INTERVAL = COMP.get("min_reply_interval_seconds", 3)
COMP_MAX_CHARS = COMP.get("max_reply_chars", 80)
COMP_SEEN_CAP = COMP.get("seen_cap", 300)

# --- 群红包提醒 (red packet alert) --------------------------------------
# dws 只把红包消息投影成 `[红包]祝福语 url: url`（真实链接与红包 ID 被服务端
# 脱敏），chat 原子接口里也只有 mute-red-envelope（提醒开关），没有任何领取/
# 抢红包 API，官方开放平台的红包接口同样是「企业发红包」而非「个人领取」。
# 因此这里只做「秒级私聊提醒」，不伪造领取。
RP = CFG.get("red_packet_alert") or {}
RP_ENABLED = bool(RP.get("enabled", True))
RP_PATTERN = re.compile(RP.get("pattern", r"^\[红包\]"))
RP_NOTIFY_GROUP = bool(RP.get("notify_in_group", True))
RP_SILENT_IN_GROUP = bool(RP.get("silent_in_group", True))
MAIN_MIN_INTERVAL = float(CFG.get("min_reply_interval_seconds", 1.0))
SEEN_CAP = int(CFG.get("seen_cap", 500))
# dws 事件总线有时进程还活着但不再推送任何事件（实测静默 12 小时）。
# 这里做空闲看门狗：超过该时长没收到任何事件就重建监听器。
LISTENER_IDLE_RESTART = int(CFG.get("listener_idle_restart_seconds", 900))

SYSTEM_PREFIXES = (
    "[图片消息]", "[语音通话]", "[语音消息]", "[视频消息]",
    "[文件]", "[聊天记录]", "[分享]", "[位置]", "[红包]",
)

# owner 2026-12-14 (A)：多人同时 @ 时并行作答。
# 监听主循环仍单线程负责事件读取、去重与 seen 落盘（顺序敏感、状态必须串行），
# 只把 dispatch 提交给有界线程池；BoundedSemaphore 提供有界队列，满了才回压，
# 不会无界堆积任务。并发数刻意设小，避免同时打满模型链触发限流/冷却。
REPLY_WORKERS = max(1, int(CFG.get("reply_workers", 3)))
REPLY_QUEUE_SIZE = max(REPLY_WORKERS, int(CFG.get("reply_queue_size", 12)))
_REPLY_SEM = threading.BoundedSemaphore(REPLY_QUEUE_SIZE)
_REPLY_POOL = ThreadPoolExecutor(max_workers=REPLY_WORKERS,
                                 thread_name_prefix="reply")
_REPLY_GATE_LOCK = threading.Lock()

_running = True
_last_main_reply = 0.0
_last_gc_global = 0.0
_last_gc_by_user = {}
_last_comp_global = 0.0
_last_comp_by_user = {}


# ---------------------------------------------------------------------------
# logging & signals
# ---------------------------------------------------------------------------
def log(level, msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    g.safe_print(line)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def handle_signal(signum, frame):
    global _running
    _running = False
    log("INFO", f"received signal {signum}, shutting down")


# Register AFTER importing bot: bot.py registers its own handler at import
# time; ours must win so this process shuts down cleanly as one unit.
signal.signal(signal.SIGTERM, handle_signal)
signal.signal(signal.SIGINT, handle_signal)


# ---------------------------------------------------------------------------
# state helpers (file formats unchanged)
# ---------------------------------------------------------------------------
def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError, TypeError, OSError):
        return default


def _write_json(path, obj):
    """原子写；tmp 带 PID 避免重启/多进程共享 .tmp 造成 WinError 5。"""
    import time as _t
    tmp = f"{path}.tmp.{os.getpid()}"
    last = None
    for attempt in range(4):
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            return
        except OSError as exc:
            last = exc
            _t.sleep(0.05 * (attempt + 1))
    # 最终失败：不静默吞掉，保留原始数据，交上层记录。
    raise last


def group_chat_enabled():
    data = _read_json(GROUP_CHAT_STATE, None)
    if data is None:
        return bool(GC.get("default_enabled", False))
    return bool(data.get("enabled", False))


def set_group_chat_enabled(enabled):
    _write_json(GROUP_CHAT_STATE, {"enabled": bool(enabled), "updated_at": time.time()})


def companion_enabled(cid=""):
    """Per-group companion switch (owner 2026-12-04)."""
    return bool(g.load_companion_state(cid or g._active_conversation_id()))


def load_seen():
    """Union of all legacy seen ids, as an ORDERED dict (insertion order kept).

    A plain set has hash-ordered iteration, so truncating with
    ``list(seen)[-CAP:]`` could silently drop the message we just processed
    and cause a duplicate reply after a restart.  Dict keys preserve order
    while still giving O(1) membership checks.
    """
    seen = {}
    for path in (MAIN_SEEN_PATH, GROUP_CHAT_SEEN, COMPANION_SEEN):
        data = _read_json(path, {})
        ids = data.get("message_ids", []) if isinstance(data, dict) else []
        for mid in ids:
            seen[str(mid)] = None
    return seen


def save_seen(seen):
    """Keep all three legacy seen files in sync for instant rollback.

    ``seen`` is an ordered dict: ``list(seen)[-CAP:]`` therefore keeps the
    most recently processed ids, never an arbitrary hash-ordered subset.
    """
    ordered = list(seen)[-SEEN_CAP:]
    _write_json(MAIN_SEEN_PATH, {"message_ids": ordered})
    _write_json(GROUP_CHAT_SEEN, {"message_ids": ordered[-GC_SEEN_CAP:]})
    _write_json(COMPANION_SEEN, {"message_ids": ordered[-COMP_SEEN_CAP:]})


# ---------------------------------------------------------------------------
# dws helpers
# ---------------------------------------------------------------------------
def _dws_cmd(args):
    """Windows dws is a .CMD shim and needs shell=True."""
    dws = shutil.which("dws") or "dws"
    full = [dws] + list(args)
    if os.name == "nt" and dws.lower().endswith(".cmd"):
        # CREATE_NO_WINDOW works with shell=True; without it the detached
        # service flashes a console window on every dws call.
        return (" ".join('"' + str(a) + '"' for a in full),
                {"shell": True,
                 "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)})
    return full, {}


def _dws_listener_cmd(args):
    """Event listeners must bypass the .CMD shim (detached rc=5 / EOF)."""
    cmd, kwargs, used = dws_direct.build_cmd(
        args, scope="all", legacy_list=True)
    if used:
        return cmd, kwargs
    return _dws_cmd(args)


def send_group_text(text):
    """代聊: post as the owner, with the AI send tag disabled."""
    args = [
        "chat", "+messages-send", "--as", "user",
        "--group", GROUP_ID,
        "--text", "-", "--body-stdin",
        "--ai-tag=false", "--yes", "-f", "json",
    ]
    cmd, kwargs = _dws_cmd(args)
    proc = subprocess.run(
        cmd, input=text, text=True, encoding="utf-8",
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=45, **kwargs,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"dws group send failed rc={proc.returncode}: {(proc.stderr or '')[:200]}"
        )
    try:
        result = json.loads(proc.stdout.strip())
    except Exception:
        raise RuntimeError(f"bad dws output: {(proc.stdout or '')[:200]}")
    if not result.get("ok"):
        raise RuntimeError(f"dws group send not ok: {str(result)[:200]}")
    return result


GROUP_SYSTEM = (
    "你正在钉钉群「示例群聊」里代替管理员发言，像一个真人同事在群里聊天。\n"
    "要求：\n"
    "1. 用简短、口语化、自然的中文接话，一般 1-2 句，最多 80 字，像平时群里闲聊。\n"
    "2. 严禁提及 AI、人工智能、机器人、自动回复、代聊、大模型、bot-a 或任何身份说明。\n"
    "3. 不要 @ 任何人，用 **加粗** 美化关键词，不要用代码块包裹整段或括号说明。\n"
    "4. 针对刚才这条群消息的内容接话：可以附和、追问、简短回应、接梗；"
    "不要编造事实，不要替本人做承诺或安排。\n"
    "5. 拿不准就简短回应，不要长篇大论，不要解释自己在做什么。"
)

COMPANION_SYSTEM = (
    "你是钉钉群「示例群聊」里的 bot-a，正在陪聊模式。\n"
    f"当前实际调用的 AI 模型：{g.current_model_name()}。\n"
    "要求：\n"
    "1. 针对群里刚说的这句话，用一句自然、简短的中文接话，最多 80 字。\n"
    "2. 不要 @ 任何人，用 **加粗** 美化关键词，不要用代码块包裹整段或括号说明。\n"
    "3. 不要提 AI、人工智能、机器人、自动回复、大模型、bot-a 或任何身份说明；"
    "但如果对方直接问是什么模型，要如实简短回答当前模型。\n"
    "4. 可以附和、追问、接梗或简短回应；不要编造事实，不要替人承诺或安排。\n"
    "5. 只回一句话，不要长篇大论，不要解释自己在做什么。"
)


def is_system_message(content):
    return (content or "").strip().startswith(SYSTEM_PREFIXES)


# ---------------------------------------------------------------------------
# three handlers
# ---------------------------------------------------------------------------
def handle_approval_command(event, content):
    """Owner-only OA approval commands from a group chat.

    Uses the same snapshot/action engine as private chat.  Group replies are
    intentionally terse; no write action happens without an explicit reply.
    """
    if not oa_appr.ENABLED:
        return False
    sender = str((event or {}).get("sender") or "")
    sender_id = str((event or {}).get("sender_open_dingtalk_id") or "")
    if not oa_appr.is_admin(sender, sender_id):
        return False
    raw = g._strip_mentions(content).strip()
    scope = sender_id or str((event or {}).get("conversation_id") or "") or "default"
    if raw == oa_appr.LIST_CMD or raw.startswith(oa_appr.LIST_CMD + " ") \
            or raw.startswith(oa_appr.LIST_CMD + "\t"):
        try:
            items = oa_appr.list_pending()
            oa_appr.save_snapshot(scope, items)
            g.send_webhook(oa_appr.format_list(items))
            log("INFO", f"oa_approval list sent in group count={len(items)}")
        except Exception as exc:
            g.send_webhook(f"查询待审批失败：{type(exc).__name__}: {exc}")
            log("ERROR", f"oa_approval group list failed: {exc}")
        return True
    action = oa_appr.parse_action(raw)
    if action:
        try:
            result = oa_appr.act(scope, action, sender)
            g.send_webhook(result)
            log("INFO", f"oa_approval group action={action[0]} token={action[1]}")
        except Exception as exc:
            g.send_webhook(f"审批操作失败：{type(exc).__name__}: {exc}")
            log("ERROR", f"oa_approval group action failed: {exc}")
        return True
    return False


def handle_calendar_command(event, content):
    """Read-only organization calendar lookup from a group chat.

    Available to the same members as other group queries; never writes.
    """
    if not cal.ENABLED:
        return False
    raw = g._strip_mentions(content).strip()
    if not (raw == cal.LIST_CMD or raw.startswith(cal.LIST_CMD + " ")
            or raw.startswith(cal.LIST_CMD + "\t")):
        return False
    allowed = (g.is_group_member_allowed(event) if cal.ALLOW_ALL_MEMBERS
               else g.is_query_allowed(event))
    if not allowed:
        g.send_webhook("抱歉，查询日程属于受限功能，目前仅对管理员开放。")
        return True
    query = raw[len(cal.LIST_CMD):].strip()
    try:
        text = cal.answer(query)
        g.send_webhook(text)
        log("INFO", f"calendar list sent query={query[:40]}")
    except Exception as exc:
        g.send_webhook(f"查询日程失败：{type(exc).__name__}: {exc}")
        log("ERROR", f"calendar list failed: {exc}")
    return True


def handle_patch_command(event, content):
    """Owner-only feedback patch merge commands from a group chat."""
    try:
        return fpc.handle_command(
            str((event or {}).get("sender") or ""),
            str((event or {}).get("sender_open_dingtalk_id") or ""),
            content,
            lambda text: g.send_webhook(text),
        )
    except Exception as exc:
        g.send_webhook(f"补丁操作失败：{type(exc).__name__}: {exc}")
        log("ERROR", f"patch command failed: {type(exc).__name__}: {exc}")
        return True


def handle_dev_request_command(event, content):
    """Owner-only dev request (/需求 ...) from a group chat."""
    try:
        return dreq.handle_command(
            str((event or {}).get("sender") or ""),
            str((event or {}).get("sender_open_dingtalk_id") or ""),
            str((event or {}).get("conversation_id") or ""),
            g._strip_mentions(content).strip(),
            lambda text: g.send_webhook(text),
        )
    except Exception as exc:
        g.send_webhook(f"需求提交失败：{type(exc).__name__}: {exc}")
        log("ERROR", f"dev request failed: {type(exc).__name__}: {exc}")
        return True


def handle_schedule_command(event, content):
    """Owner-only /定时 cron jobs from a group; defaults to current group."""
    try:
        # Resolve the group from THIS event's conversation_id, never from the
        # global CFG (whose group_name is always the default bot's group).
        # GROUP_IDS maps conversation_id -> bot instance for that exact group,
        # so the job is bound to the group where the command was issued.
        cid = str((event or {}).get("conversation_id") or "")
        inst = GROUP_IDS.get(cid) or {}
        group_name = str(inst.get("group_name") or g._active_group_name() or "").strip()
        return sched.handle_command(
            str((event or {}).get("sender") or ""),
            str((event or {}).get("sender_open_dingtalk_id") or ""),
            cid,
            g._strip_mentions(content).strip(),
            lambda text: g.send_webhook(text),
            llm_fn=g.llm_request,
            default_target=group_name,
            require_confirm=bool((event or {}).get("_nl_command")),
        )
    except Exception as exc:
        g.send_webhook(f"定时操作失败：{type(exc).__name__}: {exc}")
        log("ERROR", f"schedule command failed: {type(exc).__name__}: {exc}")
        return True


def handle_forward_command(event, content):
    """Owner-only chat forwarding (/转发给 /发送) from a group chat."""
    try:
        return fwd.handle_command(
            str((event or {}).get("sender") or ""),
            str((event or {}).get("sender_open_dingtalk_id") or ""),
            event,
            g._strip_mentions(content).strip(),
            lambda text: g.send_webhook(text),
        )
    except Exception as exc:
        g.send_webhook(f"转发失败：{type(exc).__name__}: {exc}")
        log("ERROR", f"forward command failed: {type(exc).__name__}: {exc}")
        return True


def handle_main_bot(event, seen):
    """The @bot-a assistant (all intents: docs, recall, quotes, ...)."""
    global _last_main_reply
    # 并发版：只在「进入回答」时做最小间隔限流，且用锁避免多个线程同时
    # 越过检查；不再用 sleep 卡住整个监听线程，也不再等上一条回答结束。
    # 时间戳记在起点（发送时刻节流），语义从「完成→开始」改为「开始→开始」。
    with _REPLY_GATE_LOCK:
        elapsed = time.time() - _last_main_reply
        if elapsed < MAIN_MIN_INTERVAL:
            time.sleep(MAIN_MIN_INTERVAL - elapsed)
        _last_main_reply = time.time()
    g.process_event(event, seen)


def handle_group_chat(event):
    """代聊: reply as the owner. Owner's own messages are control-only."""
    global _last_gc_global
    sender = event.get("sender", "群里同学")
    sender_id = event.get("sender_open_dingtalk_id") or ""
    content = (event.get("content") or "").strip()

    if sender_id == GC_SELF_ID or sender in CFG["query_whitelist"]:
        cmd = content.strip()
        if cmd == GC_ENABLE_CMD:
            set_group_chat_enabled(True)
            log("INFO", "group chat mode ENABLED by owner command")
        elif cmd == GC_DISABLE_CMD:
            set_group_chat_enabled(False)
            log("INFO", "group chat mode DISABLED by owner command")
        return

    if not group_chat_enabled():
        return
    if g.is_bot_sender(sender, sender_id):
        return
    if CFG["mention_token"].lower() in content.lower():
        return
    if is_system_message(content):
        return

    now = time.time()
    user_key = sender_id or sender
    if now - _last_gc_global < GC_MIN_INTERVAL:
        log("DEBUG", "代聊 global interval throttle")
        return
    if now - _last_gc_by_user.get(user_key, 0) < GC_PER_USER_COOLDOWN:
        log("DEBUG", f"代聊 per-user throttle for {sender}")
        return
    log("INFO", f"代聊 msg from={sender} content={content[:80]}")
    try:
        # All three modes run the shared task-specific intent analysis;
        # 代聊 only uses intent_words to ground the reply, never executes.
        _, words, _ = g.analyse_intent_for_mode(
            event, content, msg_id=str(event.get("message_id") or ""),
            low_conf_ask=False, mode="代聊",
        )
        system = GROUP_SYSTEM
        if words:
            system += ("\n6. 已结合群聊上下文与指代消解分析出当前意图：「%s」。"
                       "请基于这个意图自然接话，不要复述意图分析结果。" % words)
        fb = g.feedback_context(content, event.get("conversation_id", ""))
        if fb:
            system += "\n7. " + fb.strip()
        user_msg = f"群里 {sender} 说：{content}\n\n请像真人同事一样简短接话。"
        # owner 2026-12-08：生成层优先走 Dify conversation-agent（mode=proxy）。
        answer = g.dify_conversation_reply("proxy", system, user_msg)
        if not answer:
            answer = g.llm_request([
                {"role": "system", "content": system},
                {"role": "user", "content": user_msg},
            ])
        reply = (answer or "").strip()[:GC_MAX_CHARS]
        if not reply:
            return
        send_group_text(reply)
        _last_gc_global = time.time()
        _last_gc_by_user[user_key] = time.time()
        log("INFO", f"代聊 replied to {sender}: {reply[:100]}")
    except Exception as exc:
        log("ERROR", f"代聊 failed: {type(exc).__name__}: {exc}")


COMP_CONTEXT_ENABLED = bool(COMP.get("context_enabled", True))
COMP_CONTEXT_N = int(COMP.get("context_messages", 30))
COMP_CONTEXT_EXCLUDE_BOTS = bool(COMP.get("exclude_bot_messages", False))
COMP_CONTEXT_CHARS = int(COMP.get("context_max_chars", 6000))
COMP_CONTEXT_TIMEOUT = float(COMP.get("context_timeout_seconds", 20))
COMP_TWO_STAGE = bool(COMP.get("two_stage", True))


def _companion_context(sender, content):
    """Build the last N group messages (INCLUDING bots) as a context block.

    Read-only; on any failure we fall back to the current message only so the
    chat never goes silent.
    """
    if not COMP_CONTEXT_ENABLED:
        return content
    try:
        # Default: include bot messages.  Pull extra only if the operator
        # later turns the exclusion switch back on.
        fetch_n = COMP_CONTEXT_N * 4 if COMP_CONTEXT_EXCLUDE_BOTS else COMP_CONTEXT_N
        rows = g.list_group_messages(max_items=fetch_n,
                                     timeout=COMP_CONTEXT_TIMEOUT)
        lines = []
        for m in reversed(rows):
            if not isinstance(m, dict):
                continue
            who = str(m.get("sender") or "").strip()
            if COMP_CONTEXT_EXCLUDE_BOTS and g.is_bot_sender(
                who, m.get("sender_open_dingtalk_id") or m.get("senderId") or ""
            ):
                continue
            text = re.sub(r"\[图片消息\][^\s]*", "[图片]",
                          str(m.get("text") or "").strip().replace("\n", " "))
            if not text:
                continue
            when = str(m.get("time") or "").strip()
            lines.append(f"- {when} {who}: {text[:180]}")
        lines = lines[-COMP_CONTEXT_N:]
        if not lines:
            return content
        current = "【当前这句话】\n%s" % content
        label = "人类发言" if COMP_CONTEXT_EXCLUDE_BOTS else "消息（含机器人）"
        block = ("【群聊最近 %d 条%s，按时间正序】\n%s\n\n"
                 % (len(lines), label, "\n".join(lines))) + current
        if COMP_CONTEXT_CHARS > 0 and len(block) > COMP_CONTEXT_CHARS:
            # Keep the current message intact; trim the oldest context.
            block = block[:max(0, COMP_CONTEXT_CHARS - len(current) - 40)] \
                + "\n…（更早的上下文已截断）…\n\n" + current
        return block
    except Exception as exc:
        log("WARN", f"companion context read failed: {type(exc).__name__}: {exc}")
        return content


def _companion_intent_words(sender, content, context_text):
    """Stage 1: summarise the chat intent from the last-N context."""
    if not COMP_TWO_STAGE or context_text == content:
        return ""
    system = (
        "你是群聊意图分析器。根据提供的群聊最近发言与当前这句话，"
        "用一句话（40字以内）总结当前这句话在上下文里的真实意图/话题，"
        "供下一阶段生成接话回复使用。只输出这句话本身，不要解释、不要JSON、不要markdown。"
    )
    try:
        words = (g.intent_llm([
            {"role": "system", "content": system},
            {"role": "user", "content": context_text},
        ]) or "").strip()
        words = re.sub(r"\s+", " ", words)[:120]
        if words and words not in (content, "无", "无明确意图"):
            log("INFO", f"companion intent words: {words[:80]}")
            return words
    except Exception as exc:
        log("WARN", f"companion intent analyse failed: {type(exc).__name__}: {exc}")
    return ""


def handle_companion(event):
    """陪聊: short webhook reply, mutually exclusive with 代聊."""
    global _last_comp_global
    sender = event.get("sender", "群里同学")
    sender_id = event.get("sender_open_dingtalk_id") or ""
    content = (event.get("content") or "").strip()

    if g.is_bot_sender(sender, sender_id):
        return
    if CFG["mention_token"].lower() in content.lower():
        return
    if content in (GC_ENABLE_CMD, GC_DISABLE_CMD):
        return
    if is_system_message(content):
        return
    # 代聊 takes precedence: never double-reply.
    if group_chat_enabled():
        return
    if not companion_enabled(event.get("conversation_id", "")):
        return

    now = time.time()
    user_key = sender_id or sender
    if now - _last_comp_global < COMP_MIN_INTERVAL:
        log("DEBUG", "陪聊 global interval throttle")
        return
    if now - _last_comp_by_user.get(user_key, 0) < COMP_PER_USER_COOLDOWN:
        log("DEBUG", f"陪聊 per-user throttle for {sender}")
        return
    log("INFO", f"陪聊 msg from={sender} content={content[:80]}")
    try:
        # Shared task-specific intent analysis (same pipeline as @ and
        # 代聊): context → reference resolution → classifier → intent_words.
        # 陪聊 only uses words to ground the reply, never executes tasks.
        # owner 2026-12-04 自检修复：两阶段关闭时跳过意图分析，
        # 否则分类器 LLM 仍被调用，开关形同虚设。
        words = ""
        if COMP_TWO_STAGE:
            _, words, _ = g.analyse_intent_for_mode(
                event, content, msg_id=str(event.get("message_id") or ""),
                low_conf_ask=False, mode="陪聊",
            )
        system = COMPANION_SYSTEM
        if words:
            system += (
                "\n6. 已结合最近群聊上下文总结出当前意图：「%s」。"
                "请基于这个意图接话，不要脱离上文，也不要复述意图分析结果。" % words
            )
        fb = g.feedback_context(content, event.get("conversation_id", ""))
        if fb:
            system += "\n7. " + fb.strip()
        user_msg = f"群里 {sender} 说：{content}\n\n请只回一句话接话。"
        # owner 2026-12-08：生成层优先走 Dify conversation-agent（mode=companion）。
        # owner 2026-12-09：模型类问题不再在 Python 侧短路，统一交给 Dify 回答，
        # 这样 Dify 画布里配置的模型（如 Kimi）才是实际答复来源。
        answer = g.dify_conversation_reply("companion", system, user_msg)
        if not answer:
            answer = g.llm_request([
                {"role": "system", "content": system},
                {"role": "user", "content": user_msg},
            ])
        reply = (answer or "").strip()[:COMP_MAX_CHARS]
        if not reply:
            return
        g.send_webhook(reply)
        _last_comp_global = time.time()
        _last_comp_by_user[user_key] = time.time()
        log("INFO", f"陪聊 replied to {sender}: {reply[:100]}")
    except Exception as exc:
        log("ERROR", f"陪聊 failed: {type(exc).__name__}: {exc}")


def is_red_packet(content):
    """True when the message text is a group red packet card."""
    if not RP_ENABLED:
        return False
    return bool(RP_PATTERN.match(str(content or "").strip()))


def alert_red_packet(event):
    """Post a group notice for a freshly received red packet."""
    sender = event.get("sender") or "群里同学"
    content = (event.get("content") or "").strip()
    greeting = re.sub(r"\s*url:\s*\S*\s*$", "", RP_PATTERN.sub("", content)).strip()
    ts = time.strftime("%m-%d %H:%M:%S", time.localtime(event.get("ts") or time.time()))
    text = (
        f"**【群红包提醒】** {sender} 发了一个红包！\n\n"
        f"祝福语：{greeting or '（无）'}\n\n"
        f"发送时间：{ts}\n\n"
        "请到**手机钉钉**点开领取 —— PC 客户端的红包卡片固定提示"
        "「请在手机版钉钉查看红包消息」，不提供领取入口。"
    )
    if RP_NOTIFY_GROUP:
        g.send_webhook_markdown(text, title="群红包提醒")
    log("INFO", f"red packet group notice sender={sender} greeting={greeting[:40]}")


def dispatch(event, seen):
    """Activate the bot instance for this group, then route the event."""
    inst = GROUP_IDS.get(str(event.get("conversation_id") or ""))
    if not inst:
        return
    prev = g.set_active_bot(inst)
    if g.normalize_prefix_mention(event):
        log("INFO", f"prefix mention -> {inst.get('mention_token')} "
                    f"from={event.get('sender')} raw={event.get('_raw_content', '')[:60]}")
    g.set_reply_context(event)
    try:
        # 反馈改进：「0 / 0+理由」在路由前统一拦截，不干扰正常对话。
        if g.handle_feedback_event(event):
            return
        # 记忆写入同步前置：剥离 mention 后落盘，本轮回复就能读到；
        # /记忆 命令由 handle_memory_command 统一处理，这里只做自动沉淀。
        g.handle_memory_update(event)
        _dispatch_inner(event, seen)
    finally:
        g.clear_reply_context()
        g.reset_active_bot(prev)


def _submit_dispatch(event, seen):
    """Queue one dispatch on the bounded reply pool (never blocks on LLM).

    ``seen`` is only passed through (no thread mutates it): dedup and
    ``save_seen`` stay in the single-threaded listener loop above.
    """
    if not _REPLY_SEM.acquire():
        log("WARN", f"reply queue full, drop msg={event.get('message_id')}")
        return

    def _run():
        try:
            dispatch(event, seen)
        except Exception as exc:
            log("ERROR", f"process event {event.get('message_id')} failed: "
                         f"{type(exc).__name__}: {exc}")
        finally:
            _REPLY_SEM.release()

    try:
        _REPLY_POOL.submit(_run)
    except Exception as exc:
        _REPLY_SEM.release()
        log("ERROR", f"dispatch submit failed: {type(exc).__name__}: {exc}")


def _dispatch_inner(event, seen):
    """Route one de-duplicated group event to at most one identity."""
    content = (event.get("content") or "").strip()
    sender = event.get("sender", "群里同学")
    sender_id = event.get("sender_open_dingtalk_id") or ""

    if event.get("conversation_id") not in GROUP_IDS:
        return
    if g.is_bot_sender(sender, sender_id):
        return

    # 0) 群红包：机器人在群内发通知。红包不是聊天内容，默认不让 AI 接话。
    if is_red_packet(content):
        try:
            alert_red_packet(event)
        except Exception as exc:
            log("ERROR", f"red packet alert failed: {type(exc).__name__}: {exc}")
        if RP_SILENT_IN_GROUP:
            return

    # 0.2) command help: "/指令 帮助" / "/帮助" -- answer before any handler
    #      consumes the literal word 帮助 as an argument (e.g. dev request).
    #      Help is read-only, so it is available to every group member.
    help_text = cmd_help.match_help(g._strip_mentions(content).strip())
    if help_text:
        g.send_webhook(help_text)
        log("INFO", f"command help sent in group: {content[:40]}")
        return

    # 0.25) /记忆 命令（群免@ 同样支持；@路径由 bot.process_event 处理）。
    #       查看/帮助全员可用，写入仅管理员；由 handle_memory_command 统一执行。
    if (not g.is_genuine_mention(event)
            and re.match(r"^/记忆(?:\s|$)", g._strip_mentions(content).strip())):
        try:
            if g.handle_memory_command(event, content,
                                       cid=str(event.get("conversation_id") or "")):
                return
        except Exception as exc:
            log("ERROR", f"memory command failed: {type(exc).__name__}: {exc}")

    # 0.3) 群聊游戏：命令、游戏内输入（含不 @ 机器人的「群里随便猜」）。
    #      owner 2026-12-15：只在「当前群有活跃游戏 + 消息符合该游戏输入形态」
    #      时消费事件；其它提问一律 fall through，绝不全群屏蔽。
    if g.handle_game_message(event, content, sender):
        return

    # 0.5) owner-only OA approval commands (list / approve / reject).
    if oa_appr.ENABLED and oa_appr.is_admin(sender, sender_id):
        try:
            if handle_approval_command(event, content):
                return
        except Exception as exc:
            log("ERROR", f"approval command failed: {type(exc).__name__}: {exc}")

    # 0.55) read-only organization calendar (/日程 今天|明天|...).
    if cal.ENABLED:
        try:
            if handle_calendar_command(event, content):
                return
        except Exception as exc:
            log("ERROR", f"calendar command failed: {exc}")

    # 0.6) owner-only feedback patch merge commands (/补丁 /合并 ...).
    #      Checked against the raw stripped mention text; admin gate is inside
    #      fpc.handle_command as well (defence in depth).
    if fpc.is_admin(sender, sender_id):
        try:
            if handle_patch_command(event, g._strip_mentions(content).strip()):
                return
        except Exception as exc:
            log("ERROR", f"patch command failed: {type(exc).__name__}: {exc}")

    # 0.7) owner-only dev request commands (/需求 ...).
    if dreq.is_admin(sender, sender_id):
        try:
            if handle_dev_request_command(event, content):
                return
        except Exception as exc:
            log("ERROR", f"dev request failed: {type(exc).__name__}: {exc}")

    # 0.8) owner-only chat forwarding (/转发给 /发送), quoted message supported.
    if fwd.is_admin(sender, sender_id):
        try:
            if handle_forward_command(event, content):
                return
        except Exception as exc:
            log("ERROR", f"forward command failed: {type(exc).__name__}: {exc}")
    # /定时 ... cron 定时任务（创建/列表/删除/下次，仅管理员）
    try:
        if handle_schedule_command(event, content):
            return
    except Exception as exc:
        log("ERROR", f"schedule command failed: {type(exc).__name__}: {exc}")

    # 0.9) relay to another bot without @this bot: "把原话转发给助手X" must
    #      work with no @mention.  Messages that DO @this bot keep the original
    #      path through process_event, so the media/webpage pre-processing
    #      order there is unchanged.
    if not g.is_genuine_mention(event):
        try:
            if g.handle_relay_to_bot(event, content, sender,
                                     str(event.get("message_id") or "")):
                return
        except Exception as exc:
            log("ERROR", f"relay(no-mention) failed: {type(exc).__name__}: {exc}")

    # 1) genuine @bot-a -> main assistant (never auto-chat these).
    if g.is_genuine_mention(event):
        log("INFO", f"dispatch -> main bot from={sender} content={content[:80]}")
        try:
            handle_main_bot(event, seen)
        except Exception as exc:
            log("ERROR", f"main bot failed: {type(exc).__name__}: {exc}")
        return

    # 2) owner's 代聊 toggle is a silent control command.
    if (sender_id == GC_SELF_ID or sender in CFG["query_whitelist"]) and content in (
        GC_ENABLE_CMD, GC_DISABLE_CMD
    ):
        set_group_chat_enabled(content == GC_ENABLE_CMD)
        log("INFO", f"dispatch -> 代聊 toggle: {content}")
        return

    # 3) 代聊 owns the conversation while enabled; otherwise 陪聊 may reply.
    #    Both handlers check their own state again (cheap, keeps semantics).
    if group_chat_enabled():
        try:
            handle_group_chat(event)
        except Exception as exc:
            log("ERROR", f"代聊 dispatch failed: {type(exc).__name__}: {exc}")
        return
    if companion_enabled(event.get("conversation_id", "")):
        try:
            handle_companion(event)
        except Exception as exc:
            log("ERROR", f"陪聊 dispatch failed: {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# single listener / single process
# ---------------------------------------------------------------------------
MESSAGE_EVENT_TYPES = (
    "user_im_message_receive_group",
    "user_im_message_receive_group_all",  # --kind all-group 流的 type
)
RECALL_EVENT_TYPES = (
    "user_im_message_recall_group",
    "user_im_message_recall_o2o",
)


def parse_line(line):
    """Accept normal group messages AND recall events from one subscription."""
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    etype = str(obj.get("type") or "").strip()
    # Be tolerant: +listen-im may render the recall key with a slightly
    # different suffix than `event consume`; any *recall* event with an id
    # is ours to handle.
    if etype in RECALL_EVENT_TYPES or ("recall" in etype and obj.get("message_id")):
        # A recall event carries message_id + recaller/sender, never content.
        return obj if obj.get("message_id") else None
    if etype in MESSAGE_EVENT_TYPES:
        return obj if (obj.get("message_id") and obj.get("content")) else None
    return None


# Only ONE process may own the shared all-group message subscription.
# owner 2026-12-18 15:30: hot_reload.stop_services() kills only the PID in
# service_pids.json, so a concurrent service_guard restart can leave an orphan
# listener alive; both then dispatch the same message -> two replies.
# A named Win32 mutex is auto-released when the holder dies (unlike the old
# SO_REUSEADDR socket lock, which never worked on Windows).
_GROUP_MUTEX_NAME = "Local\\DingTalkBotGroupServices"
_GROUP_MUTEX_HANDLE = None


def _acquire_single_instance():
    global _GROUP_MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k.CreateMutexW.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k.CreateMutexW(None, False, _GROUP_MUTEX_NAME)
        if not h:
            log("WARN", "single-instance mutex CreateMutexW failed; fail open")
            return True
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            k.CloseHandle(h)
            return False
        _GROUP_MUTEX_HANDLE = h  # keep alive for this process' lifetime
        return True
    except Exception as exc:
        log("WARN", f"single-instance mutex failed: {type(exc).__name__}: {exc}; fail open")
        return True


def main():
    if not _acquire_single_instance():
        log("WARN", "another group_services already owns the bus; exiting")
        return
    try:
        import hot_reload as _hr
        _hr.note_live_pid("group")
    except Exception as exc:
        log("WARN", f"live pid note failed: {type(exc).__name__}: {exc}")
    log("INFO", "=== unified group services starting ===")
    log("INFO", f"group={CFG['group_name']} cid={GROUP_ID}")
    statuses = ", ".join(
        f"{b.get('name')}={companion_enabled(b.get('conversation_id', ''))}"
        for b in g.BOT_INSTANCES.values())
    log("INFO", f"代聊={group_chat_enabled()} 陪聊按群: {statuses}")
    seen = load_seen()
    log("INFO", f"loaded {len(seen)} seen message ids (union of 3 legacy sets)")
    jenkins_cfg = g.CFG.get("jenkins") or {}
    if jenkins_cfg.get("enabled"):
        g.jenkins_restore_pending()
    if jenkins_cfg.get("enabled") and jenkins_cfg.get("monitor_enabled"):
        threading.Thread(target=g.jenkins_monitor_loop, daemon=True,
                         name="jenkins-monitor").start()
        log("INFO", "jenkins build monitor started")

    g.start_housekeeping()
    # all-group cannot subscribe recall events; add one group-scoped recall
    # listener per configured group so recalls are delivered in seconds
    # instead of waiting for the local archive-vs-list diff scan.
    for _cid in GROUP_IDS:
        threading.Thread(
            target=_recall_listener_loop, args=(_cid,), daemon=True,
            name=f"recall-{_cid[:8]}",
        ).start()
    failures = 0
    while _running:
        started = time.time()
        try:
            _listen_once(seen)
        except Exception as exc:
            log("ERROR", f"group listener crashed: {type(exc).__name__}: {exc}")
        if not _running:
            break
        uptime = time.time() - started
        failures = 0 if uptime > 120 else failures + 1
        delay = min(60, 5 * max(1, failures))
        log("WARN", f"group listener exited after {uptime:.0f}s, restarting in {delay}s")
        time.sleep(delay)

    _REPLY_POOL.shutdown(wait=False)
    log("INFO", "=== unified group services stopped ===")


def _spawn_line_reader(proc):
    """Pump a blocking stdout pipe into a queue so the loop can time out.

    ``proc.stdout.readline()`` blocks forever when dws stays alive but stops
    pushing events (transport wedged). That made the idle-restart watchdog
    unreachable and cost us a whole night of no replies.
    """
    lines = queue.Queue()

    def pump():
        try:
            for line in proc.stdout:
                lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            lines.put(None)  # EOF sentinel

    threading.Thread(target=pump, daemon=True).start()
    return lines


def _read_listener_line(lines, timeout=1.0):
    """Return a line, "" on timeout, or None when the pipe reached EOF."""
    try:
        return lines.get(timeout=timeout)
    except queue.Empty:
        return ""


def _listener_stderr_alive():
    """dws writes transport idle/connected events to stderr while connected.

    A stale stderr means the event bus is wedged, not merely that the group is
    quiet. Used together with the stdout idle timer to avoid restarting the
    subscription every 15 minutes on a silent-but-healthy night.
    """
    try:
        return (time.time() - os.path.getmtime(STDERR_PATH)) <= LISTENER_IDLE_RESTART
    except OSError:
        return True


def _spawn_listener():
    cmd, kwargs = _dws_listener_cmd([
        "event", "+listen-im",
        "--kind", "all-group",   # 多群：全群流，dispatch 按 GROUP_IDS 过滤
        # dws 限制：--kind all-group 不支持 recall 事件（会启动即退出）
        "--events", "message",
        "-f", "ndjson",
    ])
    # 不再用 CREATE_NEW_PROCESS_GROUP：detached 服务被 Job Object 约束时创建
    # 新进程组触发 WinError 5，listener 启动即 rc=5（同 direct_reply 修复）。
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | \
            kwargs.get("creationflags", 0)
    stderr_file = open(STDERR_PATH, "a", encoding="utf-8")
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=stderr_file,
        text=True,
        encoding="utf-8",
        bufsize=1,
        **kwargs,
    )
    return proc, stderr_file


def _spawn_recall_listener(cid):
    """Dedicated recall subscription for one group.

    `--kind all-group` explicitly rejects `--events recall`, so the shared
    message stream can never deliver recall events.  A group-scoped listener
    is the only reliable real-time source; the local archive diff scan in
    direct_reply.py remains a fallback.
    """
    cmd, kwargs = _dws_listener_cmd([
        "event", "+listen-im",
        "--kind", "group",
        "--chat-id", str(cid),
        "--events", "recall",
        "-f", "ndjson",
    ])
    # 不再用 CREATE_NEW_PROCESS_GROUP：detached 服务被 Job Object 约束时创建
    # 新进程组触发 WinError 5，listener 启动即 rc=5（同 direct_reply 修复）。
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | \
            kwargs.get("creationflags", 0)
    stderr_file = open(STDERR_PATH, "a", encoding="utf-8")
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=stderr_file,
        text=True,
        encoding="utf-8",
        bufsize=1,
        **kwargs,
    )
    return proc, stderr_file


def _handle_recall_event_async(event, mid):
    def _worker(ev=event, msg_id=mid):
        try:
            dr.handle_recall_event(ev)
        except Exception as exc:
            log("ERROR", f"recall handling failed msg={msg_id}: {type(exc).__name__}: {exc}")
    threading.Thread(target=_worker, daemon=True).start()


def _recall_listener_loop(cid):
    """Keep one group-scoped recall listener alive until shutdown."""
    failures = 0
    while _running:
        proc, stderr_file, last_event_ts = None, None, time.time()
        started = time.time()
        try:
            proc, stderr_file = _spawn_recall_listener(cid)
            log("INFO", f"recall listener started pid={proc.pid} cid={cid[:16]}")
            lines = _spawn_line_reader(proc)
            while _running and proc.poll() is None:
                line = _read_listener_line(lines)
                if line is None:
                    break
                if not line:
                    if proc.poll() is not None:
                        break
                    idle = time.time() - last_event_ts
                    if (LISTENER_IDLE_RESTART > 0
                            and idle > LISTENER_IDLE_RESTART
                            and not _listener_stderr_alive()):
                        log("WARN", f"recall listener idle for {int(idle)}s, "
                                    f"event bus silent, restarting")
                        break
                    continue
                event = parse_line(line)
                if not event:
                    continue
                etype = str(event.get("type") or "")
                if etype not in RECALL_EVENT_TYPES and "recall" not in etype:
                    continue
                last_event_ts = time.time()
                _handle_recall_event_async(event, str(event.get("message_id") or ""))
        except Exception as exc:
            log("ERROR", f"recall listener crashed cid={cid[:16]}: "
                         f"{type(exc).__name__}: {exc}")
        finally:
            if proc is not None:
                log("INFO", f"terminating recall listener cid={cid[:16]}")
                g.kill_process_tree(proc.pid)
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
            if stderr_file is not None:
                try:
                    stderr_file.close()
                except Exception:
                    pass
        if not _running:
            break
        uptime = time.time() - started
        # dws rejects rapid re-subscriptions with a personal-event cooldown;
        # a fixed 3s retry keeps renewing it forever. Back off so the cooldown
        # can actually expire (and to stop spawning dozens of dead listeners).
        failures = 0 if uptime > 120 else failures + 1
        delay = min(120, 3 * (2 ** min(failures, 6)))
        log("WARN", f"recall listener exited after {uptime:.0f}s, "
                    f"retry in {delay}s cid={cid[:16]}")
        time.sleep(delay)


def _listen_once(seen):
    t_start = time.time()
    proc, stderr_file = _spawn_listener()
    log("INFO", f"multi-group listener started pid={proc.pid} groups={len(GROUP_IDS)}")
    lines = _spawn_line_reader(proc)
    last_event_ts = time.time()
    try:
        while _running and proc.poll() is None:
            line = _read_listener_line(lines)
            if line is None:
                break
            if not line:
                if proc.poll() is not None:
                    break
                # 进程活着但事件总线静默：重建，避免整夜无响应。
                # stderr 仍在写 transport 心跳时说明只是群里没消息，不重启。
                idle = time.time() - last_event_ts
                if (LISTENER_IDLE_RESTART > 0
                        and idle > LISTENER_IDLE_RESTART
                        and not _listener_stderr_alive()):
                    log("WARN", f"group listener idle for {int(idle)}s, "
                                f"event bus silent, restarting to recover event bus")
                    break
                continue
            event = parse_line(line)
            if not event:
                if line.strip():
                    log("DEBUG", f"listener ignore line: {line.strip()[:300]}")
                continue
            last_event_ts = time.time()
            msg_id = event["message_id"]

            # Recall events are NOT de-duplicated by the message seen-set:
            # their message_id belongs to the ORIGINAL message, which is very
            # likely already in `seen`.  handle_recall_event() dedups by
            # event_id instead, and never enters the reply dispatch path.
            if event.get("type") in RECALL_EVENT_TYPES or "recall" in str(event.get("type") or ""):
                # Keep this path for backwards compatibility if dws ever
                # starts delivering recall events on the shared stream.
                # Normal delivery now comes from per-group recall listeners.
                _handle_recall_event_async(event, msg_id)
                continue

            # Archive every received group message so a later recall event can
            # recover the original text straight from the log (owner's ask).
            try:
                dr.archive_message(event)
            except Exception as exc:
                log("WARN", f"archive failed msg={msg_id}: {type(exc).__name__}: {exc}")

            if msg_id in seen:
                log("DEBUG", f"skip duplicate msg={msg_id}")
                continue
            seen[msg_id] = None          # ordered dict: newest at the tail
            save_seen(seen)
            try:
                _submit_dispatch(event, seen)
            except Exception as exc:
                log("ERROR", f"process event {msg_id} failed: {type(exc).__name__}: {exc}")
    except Exception as exc:
        log("ERROR", f"main loop crashed: {type(exc).__name__}: {exc}")
    finally:
        log("INFO", "terminating group listener")
        if proc.poll() is not None and time.time() - t_start < 5:
            _tail = ""
            try:
                stderr_file.flush()
                with open(STDERR_PATH, "r", encoding="utf-8", errors="replace") as _f:
                    _tail = "".join(_f.readlines()[-8:]).strip()
            except Exception:
                pass
            log("WARN", "group listener early exit rc=%s stderr_tail=%s"
                % (proc.returncode, _tail[-400:]))
        # dws is a .cmd shim: kill the wrapper together with the real dws.exe
        # and its event-bus child, otherwise they leak and the shared bus
        # eventually wedges (0 events for hours).
        g.kill_process_tree(proc.pid)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        stderr_file.close()


# ---------------------------------------------------------------------------
# 大白话 → 指令：把既有群聊指令 handler 注册给 bot.py 的能力路由执行链。
# 这样「帮我看看有哪些审批」经 LLM 转成 /审批 后仍走同一套权限校验与业务逻辑，
# 不需要在 bot.py 里重复实现任何指令。
# ---------------------------------------------------------------------------
def _handle_nl_command(event, command_text):
    """Try registered group slash-command handlers on a normalised command."""
    handlers = (
        handle_approval_command,
        handle_calendar_command,
        handle_patch_command,
        handle_dev_request_command,
        handle_forward_command,
        handle_schedule_command,
    )
    for handler in handlers:
        try:
            if handler(event, command_text):
                return True
        except Exception as exc:
            log("ERROR", f"nl command handler {handler.__name__} failed: {exc}")
            return True   # handler already replied with an error
    return False


g.register_command_handler(_handle_nl_command)


if __name__ == "__main__":
    main()
