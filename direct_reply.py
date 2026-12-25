#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Private-chat (o2o) auto-reply daemon.

Listens to all direct messages via `dws event +listen-im --kind all-direct`.

Rules:
- Messages the owner sends to themselves are control commands ONLY:
  /开启私聊自动回复 and /关闭私聊自动回复. Everything else is ignored.
- Messages from other people get an LLM answer carrying an explicit
  AI-auto-reply tag, but only while the feature is enabled.
"""
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import traceback
from datetime import datetime

import bot as g  # reuse CFG and the free-model-first LLM chain
import dws_direct
import oa_leave as ol  # owner self-chat: /请假 OA flow (draft + confirm)
import oa_approval as oa_appr  # owner self-chat: pending approval list / approve / reject
import feedback_patch_ctl as fpc  # owner self-chat: review/merge feedback patches + hot reload
import dev_request as dreq  # owner self-chat: /需求 dev-request queue
import forward_msg as fwd  # owner self-chat: /转发给 /发送 chat forwarding
import org_calendar as cal  # owner self-chat: read-only calendar (/日程)
import command_help as cmd_help  # unified "/指令 帮助" answers
import scheduler as sched  # /定时 cron scheduled tasks

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE_DIR, "direct_reply_state.json")
SEEN_PATH = os.path.join(BASE_DIR, "direct_seen.json")
LOG_PATH = os.path.join(BASE_DIR, "direct_reply.log")
STDERR_PATH = os.path.join(BASE_DIR, "direct_listener_stderr.log")

CFG = g.CFG
DR = CFG.get("direct_reply") or {}
SELF_ID = DR.get("self_open_dingtalk_id") or CFG["query_whitelist"][0]
ENABLE_CMD = DR.get("enable_command", "/开启私聊自动回复")
DISABLE_CMD = DR.get("disable_command", "/关闭私聊自动回复")
TAG = DR.get("tag", "【AI自动回复】")
# 即使 TAG 配置为空，也用这个恒定标记识别机器人自己发出的私聊回声，
# 避免「失败提示→被当成新指令→再次失败」的自触发循环。
AI_ECHO_MARK = "🤖 [AI 发送]"
# 仅该会话 ID 的 owner 消息才被当作机器人指令（自聊控制台）；留空则兼容旧行为。
SELF_CONVERSATION_ID = str(DR.get("self_conversation_id") or "").strip()
# 最近自发内容指纹 TTL：机器人发到 owner 自聊的消息会被 o2o 监听回声成
# self=True 新事件，命中指纹即忽略（不依赖可见前缀，也不影响消息外观）。
SELF_ECHO_TTL = float(DR.get("self_echo_ttl_seconds", 180) or 180)
_SELF_SENT_LOCK = threading.Lock()
_SELF_SENT_RECENT = {}


def _remember_self_sent(text):
    """记录机器人刚发给 owner 自聊的消息指纹（内容哈希 + 时间戳）。"""
    try:
        h = hashlib.sha1(str(text or "").strip().encode("utf-8")).hexdigest()
    except Exception:
        return
    now = time.time()
    with _SELF_SENT_LOCK:
        for k, ts in list(_SELF_SENT_RECENT.items()):
            if now - ts > SELF_ECHO_TTL:
                del _SELF_SENT_RECENT[k]
        _SELF_SENT_RECENT[h] = now


def _is_recent_self_sent(text):
    try:
        h = hashlib.sha1(str(text or "").strip().encode("utf-8")).hexdigest()
    except Exception:
        return False
    now = time.time()
    with _SELF_SENT_LOCK:
        ts = _SELF_SENT_RECENT.get(h)
        return bool(ts and now - ts <= SELF_ECHO_TTL)


def _is_self_chat_conversation(conversation_id):
    """True for the owner's self-chat console conversation.

    When ``direct_reply.self_conversation_id`` is unset, keep the legacy
    behavior (any owner message counts) for backward compatibility.
    """
    if not SELF_CONVERSATION_ID:
        return True
    cid = str(conversation_id or "").strip()
    if not cid:
        return True
    return cid == SELF_CONVERSATION_ID


def _person_cmd(pattern_key, default):
    """Build a name-capturing regex from a configured command template."""
    template = DR.get(pattern_key, default)
    return re.compile("^" + re.escape(template).replace(re.escape("{name}"), "(.+?)") + "$")


ENABLE_PERSON_RE = _person_cmd("enable_person_pattern", "/开启{name}私聊自动回复")
DISABLE_PERSON_RE = _person_cmd("disable_person_pattern", "/关闭{name}私聊自动回复")
CLEAR_PERSON_RE = _person_cmd("clear_person_pattern", "/取消{name}私聊自动回复")
LIST_PERSONS_CMD = DR.get("list_persons_command", "/私聊自动回复名单")
PERSON_STATE_PATH = os.path.join(
    BASE_DIR, DR.get("per_person_state_file", "direct_reply_persons.json")
)
COOLDOWN = DR.get("reply_cooldown_seconds", 10)
MAX_CHARS = DR.get("max_reply_chars", 300)
SEEN_CAP = DR.get("seen_cap", 300)
# 与群服务一致：dws 事件总线可能「进程活着但不推事件」，空闲超时后重建。
LISTENER_IDLE_RESTART = int(DR.get(
    "listener_idle_restart_seconds", CFG.get("listener_idle_restart_seconds", 900)))

# --- 撤回记录 (recall monitor) -------------------------------------------
# The group listener is the only dws subscription that can receive recall
# events (`--kind all-direct` rejects `--events recall`).  group_services.py
# therefore forwards those events here, where the private-chat service owns
# the archive log, the recall record file and the DM delivery to the owner.
RECALL_MON = CFG.get("recall_monitor") or {}
ARCHIVE_PATH = os.path.join(
    BASE_DIR, RECALL_MON.get("archive_file") or "message_archive.jsonl"
)
RECORDS_PATH = os.path.join(
    BASE_DIR, RECALL_MON.get("records_file") or "recall_records.jsonl"
)
RECALL_TARGET_ID = RECALL_MON.get("target_open_dingtalk_id") or SELF_ID
RECALL_MAX_CHARS = int(RECALL_MON.get("max_text_chars", 2000))
RECALL_DEDUP = float(RECALL_MON.get("dedup_seconds", 60))
ARCHIVE_MAX_LINES = int(RECALL_MON.get("archive_max_lines", 5000))
RECALL_KINDS = ("user_im_message_recall_group", "user_im_message_recall_o2o")
# Owner preference (2026-12-01): NEVER record / DM back recalls made by the
# owner themself, in group OR private chat.  Match by openDingTalkId and by
# display name (events may omit the id field).
SKIP_SELF_RECALLS = bool(RECALL_MON.get("skip_self_recalls", True))
OWNER_NAMES = {
    str(x).strip() for x in (CFG.get("query_whitelist") or [])
    if str(x).strip() and not str(x).strip().startswith("DiS")
}
OWNER_NAMES.add(str(RECALL_MON.get("owner_name") or "").strip()) if RECALL_MON.get("owner_name") else None
OWNER_NAMES.discard("")

# Bot identities that must never appear in the recall ledger: a bot's own
# message being withdrawn is normal operation noise, not a user recall.
# Sources: shared bot.py helpers, per-group `bots`, `relay.bots` aliases and
# the legacy `bot_senders` list.  Values are compared case-insensitively.
BOT_IDENTITIES = {n.lower() for n in g._all_bot_names()}
for _b in (CFG.get("bots") or []):
    for _k in ("name", "mention_token", "open_dingtalk_id", "open_bot_id"):
        _v = str(_b.get(_k) or "").strip().lstrip("@")
        if _v:
            BOT_IDENTITIES.add(_v.lower())
for _b in ((CFG.get("relay") or {}).get("bots") or []):
    for _k in ("name", "open_dingtalk_id", "open_bot_id"):
        _v = str(_b.get(_k) or "").strip().lstrip("@")
        if _v:
            BOT_IDENTITIES.add(_v.lower())
    for _v in (_b.get("aliases") or []):
        _v = str(_v or "").strip().lstrip("@")
        if _v:
            BOT_IDENTITIES.add(_v.lower())
for _v in (CFG.get("bot_senders") or []):
    _v = str(_v or "").strip().lstrip("@")
    if _v:
        BOT_IDENTITIES.add(_v.lower())
for _v in (RECALL_MON.get("bot_sender_names") or []):
    _v = str(_v or "").strip().lstrip("@")
    if _v:
        BOT_IDENTITIES.add(_v.lower())
BOT_IDENTITIES.discard("")
SKIP_BOT_RECALLS = bool(RECALL_MON.get("skip_bot_recalls", True))


def _is_bot_identity(value=""):
    s = str(value or "").strip().lstrip("@").lower()
    return bool(s) and s in BOT_IDENTITIES


def _group_name_for_cid(conversation_id=""):
    cid = str(conversation_id or "").strip()
    if not cid:
        return "未知群"
    for b in (CFG.get("bots") or []):
        if str(b.get("conversation_id") or "").strip() == cid:
            return str(b.get("group_name") or b.get("name") or "未知群").strip()
    if cid == str(CFG.get("conversation_id") or "").strip():
        return str(CFG.get("group_name") or "未知群").strip()
    # Any cid not in config may still be a real group (e.g. a project group
    # the bot was never configured for).  Resolve its real title read-only.
    info = _conversation_info(cid)
    if info and not info.get("singleChat") and info.get("title"):
        return str(info["title"]).strip()
    return f"未知群({cid[:8]})"


_CONV_INFO_CACHE = {}
_CONV_INFO_TTL = 3600


def _conversation_info(conversation_id=""):
    """Read-only title/type of a conversation, cached; None on any failure."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return None
    cached = _CONV_INFO_CACHE.get(cid)
    if cached and time.time() - cached[0] < _CONV_INFO_TTL:
        return cached[1]
    try:
        data = _dws_json([
            "chat", "+conversation-info",
            "--open-conversation-id", cid, "-f", "json",
        ], timeout=30)
        info = (data.get("result") or {}).get("conversationInfo") or {}
        info = dict(info) if isinstance(info, dict) else None
    except Exception as exc:
        _log("DEBUG", f"conversation info failed cid={cid[:16]}: {exc}")
        info = None
    if info is not None:
        _CONV_INFO_CACHE[cid] = (time.time(), info)
    return info


def _conversation_label(conversation_id="", fallback=""):
    """Human label for a recall source: real group title or sender name."""
    cid = str(conversation_id or "").strip()
    info = _conversation_info(cid) if cid else None
    if not info:
        return str(fallback or "").strip()
    title = str(info.get("title") or "").strip()
    if not title:
        return str(fallback or "").strip()
    if not info.get("singleChat"):
        return title
    # Single chat: show the peer title, not the sender of the recalled message.
    return title


def _recaller_name(event, row):
    """The person who pressed recall -- never the original sender."""
    for key in ("recaller", "recaller_name", "operator_name", "user_name"):
        v = str(event.get(key) or "").strip()
        if v:
            return v
    v = str(event.get("recaller_open_dingtalk_id") or "").strip()
    return v or "未知"


def _is_owner_recall(recaller="", recaller_id=""):
    """True when the recaller is the owner (by id or display name)."""
    if str(recaller_id or "").strip() == SELF_ID:
        return True
    name = str(recaller or "").strip()
    return bool(name and name in OWNER_NAMES)
_recall_seen = {}
_recall_lock = threading.Lock()
_archive_lock = threading.Lock()   # guards JSONL appends + rotation
_archive_writes = 0

# --- 未读消息获取 (unread fetch) ----------------------------------------
UNREAD = CFG.get("unread_fetch") or {}
UNREAD_MAX_MSGS = int(UNREAD.get("max_messages", 50))
UNREAD_MAX_CHARS = int(UNREAD.get("max_chars", 3000))
UNREAD_LIST_COUNT = int(UNREAD.get("unread_list_count", 50))
UNREAD_TARGET_ID = UNREAD.get("target_open_dingtalk_id") or SELF_ID

# --- 单聊撤回：本地日志对比 (private recall scan) ------------------------
# `--kind all-direct` 不支持 recall 事件，单聊撤回拿不到事件通知。改为
# 「存本地归档日志 + 只读对比会话现存消息列表」：归档里存过、但列表里
# 已消失的 messageId 即判定为撤回。全程只读，不改未读标记，不新增订阅。
PRIVATE_SCAN = CFG.get("private_recall_scan") or {}
SCAN_INTERVAL = float(PRIVATE_SCAN.get("interval_seconds", 60))
SCAN_INITIAL_DELAY = float(PRIVATE_SCAN.get("initial_delay_seconds", 20))
SCAN_GRACE = float(PRIVATE_SCAN.get("grace_seconds", 90))
SCAN_LOOKBACK = float(PRIVATE_SCAN.get("lookback_hours", 48)) * 3600
SCAN_MAX_ITEMS = int(PRIVATE_SCAN.get("max_items", 200))
SCAN_MIN_ROWS = int(PRIVATE_SCAN.get("min_list_rows", 1))
SCAN_API_CONFIRM = bool(PRIVATE_SCAN.get("api_confirm", True))
SCAN_NOTIFY_UNKNOWN = bool(PRIVATE_SCAN.get("notify_unknown", True))
SCAN_SEEN_PATH = os.path.join(
    BASE_DIR, PRIVATE_SCAN.get("seen_file") or "private_recall_scan_seen.json"
)
SCAN_SEEN_CAP = 5000
# Known group conversation ids -- group recalls are already delivered by the
# group listener's recall events, so they must be excluded from this scan.
GROUP_CIDS = {
    str(CFG.get("conversation_id") or "").strip(),
    str((CFG.get("recall_monitor") or {}).get("group_id") or "").strip(),
}
GROUP_CIDS.discard("")

_running = True
_last_reply = {}


def log(level, msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    g.safe_print(line)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def handle_signal(signum, frame):
    global _running
    _running = False
    log("INFO", f"received signal {signum}, shutting down")


# NOTE: signal handlers are registered inside main(), NOT at import time.
# group_services.py imports this module to reuse the recall-record helpers;
# a top-level signal.signal() here would silently override the group
# service's own handler (the exact bug hit when the group services merged).


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return bool(json.load(f).get("enabled", False))
    except FileNotFoundError:
        return bool(DR.get("default_enabled", False))
    except Exception as exc:
        log("WARN", f"load state failed: {exc}")
        return False


def save_state(enabled):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(
            {"enabled": bool(enabled), "updated_at": time.time()},
            f, ensure_ascii=False, indent=2,
        )
    os.replace(tmp, STATE_PATH)


def load_persons():
    """name -> True (force reply) / False (force skip); absent = follow global."""
    try:
        with open(PERSON_STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return {str(k): bool(v) for k, v in (data.get("overrides") or {}).items()}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log("WARN", f"load person overrides failed: {exc}")
        return {}


def save_persons(overrides):
    tmp = PERSON_STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(
            {"overrides": overrides, "updated_at": time.time()},
            f, ensure_ascii=False, indent=2,
        )
    os.replace(tmp, PERSON_STATE_PATH)


def should_reply_to(sender):
    """Per-person override wins; otherwise follow the global switch."""
    overrides = load_persons()
    if sender in overrides:
        return overrides[sender]
    return load_state()


def load_seen():
    if not os.path.exists(SEEN_PATH):
        return set()
    try:
        with open(SEEN_PATH, encoding="utf-8") as f:
            return set(json.load(f).get("message_ids", []))
    except Exception as exc:
        log("WARN", f"load seen failed: {exc}")
        return set()


def save_seen(seen):
    ordered = list(seen)[-SEEN_CAP:]
    tmp = SEEN_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"message_ids": ordered}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SEEN_PATH)


def _dws_listener_cmd(args):
    """Event listeners must bypass the .CMD shim (detached rc=5 / EOF)."""
    cmd, kwargs, used = dws_direct.build_cmd(
        args, scope="all", legacy_list=True)
    if used:
        return cmd, kwargs
    return _dws_cmd(args)


def _dws_cmd(args):
    """Build a dws command, preferring the node.exe+dws.js direct entry.

    The npm ``dws.CMD`` shim's trailing ``title %COMSPEC%`` intermittently
    exits rc=5 in the detached / CREATE_NO_WINDOW service and swallows output,
    so EVERY dws call (read queries AND write sends) must bypass it via the
    real ``node.exe .../dws.js`` entry whenever it is discoverable.  Only when
    the direct entry is unavailable do we fall back to the legacy shim.
    """
    cmd, kwargs, used = dws_direct.build_cmd(
        args, scope="all", legacy_list=True)
    if used:
        return cmd, kwargs
    dws = shutil.which("dws") or "dws"
    full = [dws] + list(args)
    if os.name == "nt" and dws.lower().endswith(".cmd"):
        # CREATE_NO_WINDOW works with shell=True; without it the detached
        # service flashes a console window on every dws call.
        return (" ".join('"' + a + '"' for a in full),
                {"shell": True,
                 "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)})
    return full, {}


def send_dm(text, target_open_id):
    """Send a personal text message non-interactively; body goes via stdin."""
    if str(target_open_id or "").strip() == str(SELF_ID).strip():
        _remember_self_sent(text)
    args = [
        "chat", "+messages-send", "--as", "user",
        "--open-dingtalk-id", target_open_id,
        "--text", "-", "--body-stdin", "--yes", "-f", "json",
    ]
    cmd, kwargs = _dws_cmd(args)
    # dws 偶发 rc=5（worker churn），退避重试避免吞掉受理通知与最终结果。
    retries = 4
    for attempt in range(retries):
        proc = subprocess.run(
            cmd, input=text, text=True, encoding="utf-8",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=45, **kwargs,
        )
        if proc.returncode == 0:
            break
        if proc.returncode == 5 and attempt < retries - 1:
            time.sleep(1.0 * (attempt + 1))
            continue
        raise RuntimeError(
            f"dws send failed rc={proc.returncode}: {(proc.stderr or '')[:200]}"
        )
    try:
        result = json.loads(proc.stdout.strip())
    except Exception:
        raise RuntimeError(f"bad dws output: {(proc.stdout or '')[:200]}")
    if not result.get("ok"):
        raise RuntimeError(f"dws send not ok: {str(result)[:200]}")
    return result


# --- 撤回记录附真实图片 ----------------------------------------------------
# Recalled message text often contains unreadable placeholders like
# [图片消息](mediaId=@xxx).  We download each referenced image (bot.py's
# download_media, cached) and re-send the notice as ONE rich-text markdown
# message with the images inlined; any failure degrades to plain text.
MEDIA_ATTACH = CFG.get("recall_media") or {}
MEDIA_MAX_IMAGES = int(MEDIA_ATTACH.get("max_images", 6))


def send_dm_screenshot(path, note=""):
    """把本机截图作为 markdown 图片发到管理员私聊（供电脑操作 agent 用）。"""
    try:
        p = str(path)
        if p.startswith("\\\\?\\"):  # computer_use 会返回 \\?\D:\... 形式
            p = p[4:]
        rel = os.path.relpath(p, os.getcwd()).replace("\\", "/")
        md = ("%s\n\n![截图](%s)" % (note, rel)) if note else "![截图](%s)" % rel
        _send_dm_markdown(md, SELF_ID)
        return True
    except Exception as exc:
        log("WARN", f"dm screenshot failed: {type(exc).__name__}: {exc}")
        return False


def _send_dm_markdown(md_text, target_open_id):
    """Send a rich-text markdown DM; local images can be inlined."""
    if str(target_open_id or "").strip() == str(SELF_ID).strip():
        _remember_self_sent(md_text)
    args = [
        "chat", "+messages-send", "--as", "user",
        "--open-dingtalk-id", target_open_id,
        "--markdown", "-", "--body-stdin", "--yes", "-f", "json",
    ]
    cmd, kwargs = _dws_cmd(args)
    proc = subprocess.run(
        cmd, input=md_text, text=True, encoding="utf-8",
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=60, **kwargs,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"dws markdown send failed rc={proc.returncode}: {(proc.stderr or '')[:200]}"
        )
    result = json.loads(proc.stdout.strip())
    if not result.get("ok"):
        raise RuntimeError(f"dws markdown send not ok: {str(result)[:200]}")
    return result


def _attach_recall_images(content, message_id, conversation_id):
    """Best-effort download of every image referenced in a recalled message.

    Returns a list of (media_token, local_path_or_None, err_or_None).
    """
    if not MEDIA_ATTACH.get("enabled", True):
        return []
    tokens = g.extract_media_ids(content)[:MEDIA_MAX_IMAGES]
    out = []
    for token in tokens:
        try:
            path, err = g.download_media(token, message_id, conversation_id)
        except Exception as exc:
            path, err = None, f"{type(exc).__name__}: {str(exc)[:120]}"
        if err or not path:
            log("WARN", f"recall media download failed {token}: {err}")
        out.append((token, path, err))
    return out


def send_dm_rich(text, content, downloads, target_open_id):
    """Send `text`, inlining downloaded images over their mediaId placeholders.

    Falls back to plain `send_dm(text)` when nothing was downloaded or the
    markdown send itself fails -- the notice must never be lost.
    """
    ok = [(tok, p) for tok, p, _err in downloads if p]
    if not ok:
        # No image downloaded: still strip the raw mediaId placeholder and
        # the dws CLI hint so the owner sees a clean, readable notice.
        return send_dm(_clean_media_text(text, downloads), target_open_id)
    md = text
    for i, (token, path) in enumerate(ok, 1):
        rel = os.path.relpath(path, os.getcwd()).replace("\\", "/")
        pattern = (r"\[([^\]]*)\]\(\s*mediaId\s*=\s*"
                   + re.escape(token) + r"\s*\)")
        md = re.sub(pattern, rf"![图片{i}]({rel})", md)
    # Failed images: replace their placeholders with a short friendly note.
    md = _clean_media_text(md, downloads)
    try:
        return _send_dm_markdown(md, target_open_id)
    except Exception as exc:
        log("WARN", f"rich DM failed, falling back to plain text: {exc}")
        return send_dm(_clean_media_text(text, downloads), target_open_id)


def _clean_media_text(text, downloads):
    """Replace unreachable mediaId placeholders with a readable note.

    DingTalk embeds images as ``[图片消息](mediaId=$xxx) 注意：如需下载…``
    which is meaningless to a human.  When the image could not be downloaded
    (typically NO_PERMISSION on a recalled resource), show a short note
    instead of the raw token plus the CLI hint.
    """
    out = str(text or "")
    failed = [(tok, err) for tok, _p, err in (downloads or []) if err]
    for token, _err in failed:
        pattern = (r"\[([^\]]*)\]\(\s*mediaId\s*=\s*"
                   + re.escape(token) + r"\s*\)")
        out = re.sub(pattern, "[图片（无下载权限，请在钉钉查看）]", out)
    # Drop dws CLI hints that follow a media placeholder in the raw content.
    out = re.sub(r"\s*注意：如需下载使用\s*dws\s+chat\s+message\s+download-media命令下载", "", out)
    # Any leftover unreplaced media token (e.g. download disabled).
    out = re.sub(r"\[([^\]]*)\]\(\s*mediaId\s*=\s*[@$]?[\w\-]+\s*\)",
                 "[图片（无下载权限，请在钉钉查看）]", out)
    return out


def _attach_unread_images(rows, max_images=None):
    """Download every image referenced in the unread rows being delivered.

    Each mediaId is downloaded with its OWN message context (messageId +
    conversationId from the same row), which is what +messages-resource-
    download requires.  Returns a list of (token, path_or_None, err_or_None);
    duplicates are cheap thanks to download_media's per-resource cache.
    """
    if not MEDIA_ATTACH.get("enabled", True):
        return []
    cap = int(max_images if max_images is not None
              else MEDIA_ATTACH.get("max_images", 6))
    out = []
    for row in rows:
        if len(out) >= cap:
            break
        content = str(row.get("text") or "")
        for token in g.extract_media_ids(content):
            if len(out) >= cap:
                break
            try:
                path, err = g.download_media(
                    token,
                    str(row.get("messageId") or row.get("message_id") or ""),
                    str(row.get("conversationId") or row.get("conversation_id") or ""),
                )
            except Exception as exc:
                path, err = None, f"{type(exc).__name__}: {str(exc)[:120]}"
            if err or not path:
                log("WARN", f"unread media download failed {token}: {err}")
            out.append((token, path, err))
    return out


# ---------------------------------------------------------------------------
# 撤回记录 / recall monitor
#
# A recall event carries only message_id + recaller/sender, never the original
# text.  Two complementary ways to recover it (owner asked for "从日志匹配"):
#   1. message_archive.jsonl -- every message we receive is appended here as
#      one JSON object per line; lookup is a reverse scan keyed by message_id.
#   2. dws chat +messages-mget --msg-ids <id> -- API fallback that can still
#      return the text of an already-recalled message (verified 2026-11-30),
#      covering messages sent before the daemon started or rotated out.
# The recovered text is written to recall_records.jsonl and DM'd to the owner.
# ---------------------------------------------------------------------------
def _append_jsonl(path, row):
    line = json.dumps(row, ensure_ascii=False) + "\n"
    with _archive_lock:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)


def _log(level, msg):
    """Recall helpers log to the private-chat log (they live in this service)."""
    log(level, msg)


def archive_message(event):
    """Append a received message to the archive log used for recall lookups."""
    if not RECALL_MON.get("enabled", True):
        return False
    mid = str(event.get("message_id") or "").strip()
    if not mid:
        return False
    content = str(event.get("content") or "").strip()
    if not content:
        return False
    row = {
        "message_id": mid,
        "conversation_id": str(event.get("conversation_id") or ""),
        "sender": str(event.get("sender") or ""),
        "sender_open_dingtalk_id": str(event.get("sender_open_dingtalk_id") or ""),
        "content": content[:RECALL_MAX_CHARS],
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ts": time.time(),
    }
    try:
        _append_jsonl(ARCHIVE_PATH, row)
    except Exception as exc:
        _log("WARN", f"archive write failed: {exc}")
        return False
    global _archive_writes
    _archive_writes += 1
    if _archive_writes >= 100:
        _archive_writes = 0
        _rotate_archive()
    return True


def _rotate_archive():
    """Keep only the newest ARCHIVE_MAX_LINES lines (bounded disk usage)."""
    try:
        with _archive_lock:
            if not os.path.exists(ARCHIVE_PATH):
                return
            with open(ARCHIVE_PATH, encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) > ARCHIVE_MAX_LINES:
                tmp = ARCHIVE_PATH + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(lines[-ARCHIVE_MAX_LINES:])
                os.replace(tmp, ARCHIVE_PATH)
    except Exception as exc:
        _log("WARN", f"archive rotate failed: {exc}")


def lookup_archived_message(message_id):
    """Match the original text from the archive log, newest first."""
    if not os.path.exists(ARCHIVE_PATH):
        return None
    try:
        with open(ARCHIVE_PATH, encoding="utf-8") as f:
            lines = f.readlines()
    except Exception as exc:
        _log("WARN", f"archive read failed: {exc}")
        return None
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue  # tolerate a torn line from a concurrent append
        if str(row.get("message_id") or "").strip() == message_id:
            return row
    return None


def lookup_message_by_api(message_id):
    """Fallback: fetch an already-recalled message's text by openMessageId."""
    args = [
        "chat", "+messages-mget",
        "--msg-ids", message_id,
        "--no-reactions", "--no-threads",
        "-f", "json",
    ]
    cmd, kwargs = _dws_cmd(args)
    proc = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", timeout=45, **kwargs,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"mget rc={proc.returncode}: {(proc.stderr or '')[:200]}"
        )
    try:
        data = json.loads(proc.stdout.strip())
    except Exception:
        raise RuntimeError(f"bad mget output: {(proc.stdout or '')[:200]}")
    for item in (data.get("messages") or []):
        if str(item.get("messageId") or "").strip() == message_id:
            return item
    return None


def format_recall_notice(event, row):
    """Minimal DM: real group name + real recaller, send time, content only."""
    group = _group_name_for_cid(
        event.get("conversation_id") or (row or {}).get("conversation_id") or "")
    recaller = _recaller_name(event, row or {})
    sent_time = str((row or {}).get("time") or "").strip()
    text = str((row or {}).get("content") or (row or {}).get("text") or "").strip()
    if len(text) > RECALL_MAX_CHARS:
        text = text[:RECALL_MAX_CHARS] + "…"
    return "\n".join([
        f"【撤回记录】 {group}/{recaller}",
        f"发送时间：{sent_time or '未知'}",
        "撤回内容：",
        text or "（未取回）",
    ])


def handle_recall_event(event):
    """Forwarded from the group listener: recover text, record it, DM owner."""
    if not RECALL_MON.get("enabled", True):
        return False
    if str(event.get("type") or "") not in RECALL_KINDS:
        return False
    mid = str(event.get("message_id") or "").strip()
    if not mid:
        return False
    key = str(event.get("event_id") or mid).strip()
    with _recall_lock:
        now = time.time()
        if now - _recall_seen.get(key, 0) < RECALL_DEDUP:
            _log("INFO", f"recall dedup event_id={key} msg={mid}")
            return True
        _recall_seen[key] = now
    if SKIP_SELF_RECALLS and _is_owner_recall(
            event.get("recaller"), event.get("recaller_open_dingtalk_id")):
        _log("INFO", f"recall skipped: owner self-recall msg={mid}")
        return False
    if SKIP_BOT_RECALLS and any(_is_bot_identity(v) for v in (
            event.get("sender"), event.get("sender_open_dingtalk_id"),
            event.get("recaller"), event.get("recaller_open_dingtalk_id"))):
        _log("INFO", f"recall skipped: bot message msg={mid}")
        return False
    if not RECALL_MON.get("include_self_recalls", True):
        if str(event.get("recaller_open_dingtalk_id") or "") == SELF_ID:
            _log("INFO", f"recall skipped: self-recall msg={mid}")
            return False

    row = lookup_archived_message(mid)
    source = "消息归档日志（按 messageId 匹配）"
    if (not row or not str(row.get("content") or "").strip()) and RECALL_MON.get("api_lookup", True):
        try:
            api = lookup_message_by_api(mid)
            if api:
                row = {
                    "content": api.get("text") or "",
                    "sender": api.get("sender") or "",
                    "time": str(api.get("createTime") or ""),
                }
                source = "dws +messages-mget（按 messageId 回查已撤回原文）"
        except Exception as exc:
            _log("WARN", f"recall api lookup failed msg={mid}: {exc}")

    has_text = bool(str((row or {}).get("content") or "").strip())
    if not has_text:
        source = "未取回（归档日志 + API 回查均未命中）"
    notice = format_recall_notice(event, row)
    record = {
        "event_id": key,
        "message_id": mid,
        "conversation_id": str(event.get("conversation_id") or ""),
        "group_name": _group_name_for_cid(event.get("conversation_id") or ""),
        "recaller": _recaller_name(event, row or {}),
        "sender": str(event.get("sender") or (row or {}).get("sender") or ""),
        "recall_time": str(event.get("recall_time") or ""),
        "content": str((row or {}).get("content") or ""),
        "source": source,
        "matched": has_text,
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ts": time.time(),
    }
    try:
        _append_jsonl(RECORDS_PATH, record)
    except Exception as exc:
        _log("WARN", f"recall record write failed: {exc}")

    if has_text or RECALL_MON.get("notify_unknown", True):
        try:
            notice_content = str((row or {}).get("content") or (row or {}).get("text") or "")
            downloads = _attach_recall_images(
                notice_content, mid, str(event.get("conversation_id") or "")
            )
            send_dm_rich(notice, notice_content, downloads, RECALL_TARGET_ID)
            _log("INFO", f"recall DM sent msg={mid} matched={has_text} "
                         f"images={sum(1 for _t, p, _e in downloads if p)} source={source}")
        except Exception as exc:
            _log("ERROR", f"recall DM failed msg={mid}: {type(exc).__name__}: {exc}")
            return False
    else:
        _log("INFO", f"recall text unknown, notify_unknown=false msg={mid}")
    return True


# ---------------------------------------------------------------------------
# 未读消息获取（owner 私聊自己下的指令）
#
#   /获取张三私聊未读消息
#   /获取示例小分队群聊未读消息
#
# STRICT READ-ONLY: the ONLY dws calls here are
#   1. `chat message list-unread-conversations`  (effect=read, idempotent)
#   2. `chat +chat-messages`                     (documented "默认只读")
# Verified 2026-11-30: reading messages leaves unreadPoint unchanged (2 -> 2).
# We NEVER call any mark-read / read-status write command, so the unread
# marker of the private chat AND the group chat stays exactly as it was.
# The result is delivered as a NEW private message to the owner via send_dm.
# ---------------------------------------------------------------------------
_UNREAD_PRIVATE_RE = re.compile(r"^/获取(.+?)私聊未读消息$")
_UNREAD_GROUP_RE = re.compile(r"^/获取(.+?)群聊未读消息$")


def _dws_json(args, timeout=90):
    """Run a READ-ONLY dws command and parse its JSON output."""
    cmd, kwargs = _dws_cmd(args)
    proc = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", timeout=timeout, **kwargs,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"dws rc={proc.returncode}: stderr={(proc.stderr or '')[:160]} "
            f"stdout={(proc.stdout or '')[:120]} cmd={str(cmd)[:200]}"
        )
    data = json.loads(proc.stdout.strip())
    # Some paging failures come back with rc=0 but a structured error body.
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"dws error: {str(data['error'])[:200]}")
    return data


def list_unread_conversations():
    """READ-ONLY: conversations with unreadPoint + openConversationId."""
    data = _dws_json([
        "chat", "message", "list-unread-conversations",
        "--count", str(UNREAD_LIST_COUNT), "-f", "json",
    ])
    return (data.get("result") or {}).get("conversations") or []


def read_recent_messages(conversation_id, limit):
    """READ-ONLY: newest `limit` messages of a group OR single chat.

    A single-chat openConversationId also works with --group (verified).
    Paging is genuinely fragile: on 2026-11-30 a real conversation
    (示例公司) failed with "下层返回 hasMore=true 但当前页没有消息" for
    `--page-all --max-items 20`, while 50/100/200 succeeded.  A bare
    `--limit N` returns one server page and also succeeded (19/48 rows).

    So we try a descending ladder of READ-ONLY variants and use the first
    one that yields messages.  None of these calls marks anything as read:
    verified that unreadPoint stays unchanged afterwards.
    """
    base = [
        "chat", "+chat-messages",
        "--group", conversation_id,
        "--no-reactions", "-f", "json",
    ]
    variants = [
        # 1. the requested size, but never below the known-good floor
        ["--page-all", "--max-items", str(max(50, limit))],
        # 2. a larger sweep if the first still hits an empty page
        ["--page-all", "--max-items", "100"],
        # 3. single server page (can under-deliver, but is robust)
        ["--limit", str(max(20, limit))],
        # 4. command defaults -- last resort
        [],
    ]
    last_exc = None
    rows = []
    for i, extra in enumerate(variants, 1):
        try:
            data = _dws_json(base + extra)
            rows = data.get("messages") or []
            if rows:
                return rows
        except Exception as exc:
            last_exc = exc
            log("WARN", f"unread read variant {i} failed cid={conversation_id[:16]}: "
                        f"{type(exc).__name__}: {str(exc)[:120]}")
    if last_exc:
        raise last_exc
    return rows


def _norm_name(text):
    """Normalise a person/group name for tolerant matching."""
    return re.sub(r"\s+", "", str(text or "")).strip()


def name_matches(query, title):
    """Exact > substring (either direction) > subsequence (for short names).

    "示例小分队" is a subsequence of "示例群聊"; this lets the owner
    use the short name he actually types while still matching the real title.
    """
    q, t = _norm_name(query), _norm_name(title)
    if not q or not t:
        return 0
    if q == t:
        return 4
    if q in t or t in q:
        return 3
    it = iter(t)
    if all(ch in it for ch in q):
        return 2
    it = iter(q)
    if all(ch in it for ch in t):
        return 1
    return 0


def parse_unread_command(content):
    """Return (kind, name) or None. kind is 'private' | 'group'."""
    if not UNREAD.get("enabled", True):
        return None
    text = str(content or "").strip()
    for regex, kind in (
        (_UNREAD_PRIVATE_RE, "private"),
        (_UNREAD_GROUP_RE, "group"),
    ):
        m = regex.match(text)
        if m:
            name = _norm_name(m.group(1))
            if name:
                return kind, name
    return None


def _fmt_message_line(idx, row):
    sender = str(row.get("sender") or "?").strip()
    when = str(row.get("createTime") or row.get("time") or "").strip()
    # keep only HH:MM:SS when a full timestamp is present
    if len(when) >= 8 and re.search(r"\d{2}:\d{2}:\d{2}", when):
        when = re.search(r"\d{2}:\d{2}:\d{2}", when).group(0)
    text = re.sub(r"\s+", " ", str(row.get("text") or "")).strip()
    if len(text) > 400:
        text = text[:400] + "…"
    return f"{idx}. [{when}] {sender}：{text}"


def format_unread_dm(kind, query, conv, rows, unread_count):
    """Build the private DM containing the unread messages, untouched state."""
    title = str(conv.get("title") or query).strip()
    kind_cn = "私聊" if kind == "private" else "群聊"
    head = (
        f"【{title} · {kind_cn}未读消息】\n"
        f"未读 {unread_count} 条｜只读查询，未读标记未改变\n"
    )
    if not rows:
        return head + "\n（会话里没有可取回的消息正文）"
    lines = [head]
    for i, row in enumerate(rows[:unread_count], 1):
        lines.append(_fmt_message_line(i, row))
    if len(rows) > unread_count:
        lines.append(f"（已按未读数截取最近 {unread_count} 条）")
    body = "\n".join(lines)
    if len(body) > UNREAD_MAX_CHARS:
        body = body[:UNREAD_MAX_CHARS] + "\n…（内容过长已截断）"
    return body


def handle_unread_command(event, content):
    """Owner self-chat command: fetch unread messages and DM them to owner."""
    parsed = parse_unread_command(content)
    if not parsed:
        return False
    kind, query = parsed
    log("INFO", f"unread fetch command kind={kind} query={query}")
    try:
        convs = list_unread_conversations()
    except Exception as exc:
        log("ERROR", f"unread list failed: {type(exc).__name__}: {exc}")
        send_dm(f"【未读消息】查询失败：{type(exc).__name__}: {exc}", UNREAD_TARGET_ID)
        return True

    want_single = kind == "private"
    scored = []
    for conv in convs:
        is_single = bool(conv.get("singleChat"))
        if is_single != want_single:
            continue
        score = name_matches(query, conv.get("title") or "")
        if score:
            scored.append((score, conv))
    if not scored:
        kind_cn = "私聊" if want_single else "群聊"
        send_dm(
            f"【未读消息】没有找到「{query}」的{kind_cn}未读会话。\n"
            "当前未读会话：\n"
            + "\n".join(
                f"- {c.get('title')}（{'私聊' if c.get('singleChat') else '群聊'} {c.get('unreadPoint', 0)} 条）"
                for c in convs
            )
            + "\n\n（只读查询，未读标记未改变）",
            UNREAD_TARGET_ID,
        )
        log("INFO", f"unread no match query={query} kind={kind}")
        return True

    scored.sort(key=lambda x: -x[0])
    conv = scored[0][1]
    cid = str(conv.get("openConversationId") or "").strip()
    unread = int(conv.get("unreadPoint") or 0)
    if not cid or unread <= 0:
        send_dm(
            f"【未读消息】「{conv.get('title')}」当前没有未读消息。\n"
            "（只读查询，未读标记未改变）",
            UNREAD_TARGET_ID,
        )
        return True

    limit = max(20, min(unread * 2, UNREAD_MAX_MSGS))
    try:
        rows = read_recent_messages(cid, limit)
    except Exception as exc:
        log("ERROR", f"unread read failed cid={cid}: {type(exc).__name__}: {exc}")
        send_dm(
            f"【未读消息】「{conv.get('title')}」有 {unread} 条未读，但读取正文失败："
            f"{type(exc).__name__}: {exc}\n（未读标记未改变）",
            UNREAD_TARGET_ID,
        )
        return True
    # read_recent_messages() returns NEWEST-FIRST.  Take the newest `unread`
    # rows -- NOT rows[-unread:], which would be the OLDEST ones -- then
    # reverse to chronological ascending for readability.
    subset = rows[:unread] if len(rows) >= unread else rows
    rows = list(reversed(subset))
    text = format_unread_dm(kind, query, conv, rows, unread)
    try:
        downloads = _attach_unread_images(rows)
        send_dm_rich(text, text, downloads, UNREAD_TARGET_ID)
        log("INFO", f"unread DM sent kind={kind} query={query} count={unread} "
                    f"rows={len(rows)} images={sum(1 for _t, p, _e in downloads if p)}")
    except Exception as exc:
        log("ERROR", f"unread DM failed: {type(exc).__name__}: {exc}")
    return True


# ---------------------------------------------------------------------------
# 单聊撤回：本地归档日志 vs 会话现存消息列表（只读对比）
#
# `--kind all-direct` 明确不支持 `--events recall`，所以单聊里别人/自己
# 撤回消息时收不到 user_im_message_recall_o2o 事件。但实测（2026-12-01）：
# 已撤回的消息会从 `+chat-messages` 的会话列表里消失，而
# `+messages-mget --msg-ids <id>` 仍能取回原文。于是用「存本地日志 + 对比」
# 补上这条能力：
#   1. 收到的每条消息都追加进 message_archive.jsonl（已有能力，不改）；
#   2. 定时用只读命令拉取各单聊会话现存的 messageId 集合；
#   3. 归档里有、列表里没有 -> 判定为被撤回/移除；
#   4. +messages-mget 二次确认消息真实存在过并取回原文兜底；
#   5. 写 recall_records.jsonl 台账 + 私发给 owner。
# 全程只调用只读命令（+chat-messages / +messages-mget），不新增订阅、不改
# 未读标记。撤回人、精确撤回时间无法从对比中得知，通知里如实标注、不推测。
# ---------------------------------------------------------------------------
def _load_archive_rows():
    """Read the local archive, tolerating a torn line from a concurrent append."""
    if not os.path.exists(ARCHIVE_PATH):
        return []
    rows = []
    try:
        with open(ARCHIVE_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except Exception as exc:
        log("WARN", f"private-scan archive read failed: {exc}")
    return rows


def _load_scan_seen():
    """Persisted de-dup set, so a restart does not re-notify old recalls."""
    ids = set()
    try:
        with open(SCAN_SEEN_PATH, encoding="utf-8") as f:
            ids |= {str(x) for x in (json.load(f).get("message_ids") or [])}
    except Exception:
        pass
    # Anything already in the recall ledger is by definition already reported.
    if os.path.exists(RECORDS_PATH):
        try:
            with open(RECORDS_PATH, encoding="utf-8") as f:
                for line in f:
                    try:
                        mid = str(json.loads(line).get("message_id") or "").strip()
                        if mid:
                            ids.add(mid)
                    except Exception:
                        continue
        except Exception:
            pass
    return ids


def _save_scan_seen(ids):
    tmp = SCAN_SEEN_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"message_ids": sorted(ids)[-SCAN_SEEN_CAP:]}, f,
                      ensure_ascii=False, indent=2)
        os.replace(tmp, SCAN_SEEN_PATH)
    except Exception as exc:
        log("WARN", f"private-scan seen save failed: {exc}")


def _scan_chat_ids(cid):
    """READ-ONLY: messageIds currently present in a chat + time span.

    Try every read variant and keep the result with the OLDEST first message:
    `--limit 200` is capped at 100 rows by dws and can hide messages that
    are still inside SCAN_LOOKBACK, while `--page-all --max-items 500` gives
    a much wider window.  Returns (ids, oldest_time, newest_time, row_count).
    """
    base = ["chat", "+chat-messages", "--group", cid,
            "--no-reactions", "-f", "json"]
    variants = [
        ["--page-all", "--max-items", str(SCAN_MAX_ITEMS)],
        ["--limit", str(SCAN_MAX_ITEMS)],
        [],
    ]
    best = None
    for extra in variants:
        try:
            data = _dws_json(base + extra)
        except Exception as exc:
            log("DEBUG", f"private-scan read variant failed cid={cid[:16]}: "
                        f"{type(exc).__name__}: {str(exc)[:400]}")
            continue
        rows = data.get("messages") or []
        if len(rows) < SCAN_MIN_ROWS:
            continue
        ids = {str(m.get("messageId") or m.get("message_id") or "").strip()
               for m in rows}
        ids.discard("")
        times = sorted(str(m.get("createTime") or "") for m in rows
                       if m.get("createTime"))
        t_oldest = times[0] if times else ""
        t_newest = times[-1] if times else ""
        candidate = (ids, t_oldest, t_newest, len(rows))
        if best is None or (t_oldest and (not best[1] or t_oldest < best[1])):
            best = candidate
    return best or (set(), "", "", 0)


def format_diff_notice(row, api_text):
    """DM with the source conversation + sender, send time and content.

    The diff detector cannot know who pressed recall, so the original sender
    stands in -- no invented details.  The source is resolved from the
    conversation id: a real group title for group chats (even groups not in
    config), otherwise the single-chat peer title.
    """
    sender = str(row.get("sender") or "未知").strip()
    cid = str(row.get("conversation_id") or "").strip()
    source = _conversation_label(cid, "")
    title = f"{source}/{sender}" if source and source != sender else sender
    sent_time = str(row.get("time") or "").strip()
    content = str(row.get("content") or "").strip() or str(api_text or "").strip()
    if len(content) > RECALL_MAX_CHARS:
        content = content[:RECALL_MAX_CHARS] + "…"
    return "\n".join([
        f"【撤回记录】 {title}",
        f"发送时间：{sent_time or '未知'}",
        "撤回内容：",
        content or "（原文未取回）",
    ])


def scan_private_recalls():
    """Compare the local archive against live single-chat message lists."""
    if not PRIVATE_SCAN.get("enabled", True):
        return 0
    rows = _load_archive_rows()
    if not rows:
        return 0

    # Group archived messages by conversation, excluding known group chats
    # (group recalls are already delivered by the group listener's events).
    # Owner preference (2026-12-01): recalls of MY OWN private messages must
    # NOT be notified. My self-chat contains only my own messages, so it
    # disappears from by_cid entirely; in other people's chats my own sent
    # messages are also excluded.
    by_cid = {}
    for row in rows:
        if str(row.get("sender_open_dingtalk_id") or "").strip() == SELF_ID:
            continue
        if SKIP_BOT_RECALLS and any(_is_bot_identity(v) for v in (
                row.get("sender"), row.get("sender_open_dingtalk_id"))):
            continue
        if SKIP_SELF_RECALLS and str(row.get("sender") or "").strip() in OWNER_NAMES:
            continue
        cid = str(row.get("conversation_id") or "").strip()
        if not cid or cid in GROUP_CIDS:
            continue
        by_cid.setdefault(cid, []).append(row)
    if not by_cid:
        return 0

    seen = _load_scan_seen()
    now = time.time()
    notified = 0
    max_per_cycle = int(PRIVATE_SCAN.get("max_per_cycle", 5))

    for cid, archived in by_cid.items():
        ids, t_oldest, t_newest, nrows = _scan_chat_ids(cid)
        if not ids:
            continue
        # A full page can mean TRUNCATION, but only skip when the returned
        # window does not already cover the full lookback period.  A 500-row
        # page spanning >48h is safe even though it hit the cap.
        if nrows >= SCAN_MAX_ITEMS:
            oldest_ts = 0
            try:
                oldest_ts = datetime.strptime(
                    t_oldest[:19], "%Y-%m-%d %H:%M:%S").timestamp()
            except Exception:
                pass
            if not oldest_ts or (now - oldest_ts) < SCAN_LOOKBACK:
                log("DEBUG", f"private-scan skip cid={cid[:16]}: "
                             f"list may be truncated rows={nrows} oldest={t_oldest}")
                continue

        for row in archived:
            mid = str(row.get("message_id") or "").strip()
            if not mid or mid in ids or mid in seen:
                continue
            msg_time = str(row.get("time") or "").strip()
            # Only compare rows INSIDE the returned list's time window;
            # anything older may simply have been paged out.
            if t_oldest and msg_time and msg_time < t_oldest:
                continue
            ts = float(row.get("ts") or 0)
            if ts and (now - ts) < SCAN_GRACE:
                continue  # too fresh, may not be indexed yet
            if ts and SCAN_LOOKBACK and (now - ts) > SCAN_LOOKBACK:
                continue  # too old, out of scope

            api_text, api_ok = "", False
            if SCAN_API_CONFIRM:
                try:
                    api = lookup_message_by_api(mid)
                    if api:
                        api_text = str(api.get("text") or "").strip()
                        api_ok = True
                except Exception as exc:
                    log("DEBUG", f"private-scan mget failed msg={mid}: {exc}")
            has_text = bool(str(row.get("content") or "").strip() or api_text)
            if not has_text and not SCAN_NOTIFY_UNKNOWN:
                seen.add(mid)
                continue

            notice = format_diff_notice(row, api_text)
            record = {
                "event_id": f"localdiff:{mid}",
                "message_id": mid,
                "conversation_id": cid,
                "recaller": "",
                "sender": str(row.get("sender") or ""),
                "recall_time": "",
                "content": str(row.get("content") or api_text or ""),
                "source": "本地归档日志对比（+chat-messages 缺失）",
                "detection": "local_log_diff",
                "matched": has_text,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "ts": time.time(),
            }
            try:
                _append_jsonl(RECORDS_PATH, record)
            except Exception as exc:
                log("WARN", f"private-scan record write failed: {exc}")
            seen.add(mid)
            try:
                notice_content = str(row.get("content") or api_text or "")
                downloads = _attach_recall_images(notice_content, mid, cid)
                send_dm_rich(notice, notice_content, downloads, RECALL_TARGET_ID)
                notified += 1
                log("INFO", f"private-scan DM sent msg={mid} cid={cid[:16]} api_ok={api_ok} "
                            f"images={sum(1 for _t, p, _e in downloads if p)}")
            except Exception as exc:
                log("ERROR", f"private-scan DM failed msg={mid}: {type(exc).__name__}: {exc}")
            if notified >= max_per_cycle:
                break
        if notified >= max_per_cycle:
            break

    _save_scan_seen(seen)
    return notified


def _private_scan_loop():
    """Daemon worker: periodic read-only comparison, never blocks the listener."""
    time.sleep(SCAN_INITIAL_DELAY)
    while _running:
        try:
            n = scan_private_recalls()
            if n:
                log("INFO", f"private-scan cycle notified {n} recalled message(s)")
        except Exception as exc:
            log("ERROR", f"private-scan cycle failed: {type(exc).__name__}: {exc}")
        for _ in range(int(SCAN_INTERVAL)):
            if not _running:
                break
            time.sleep(1)


DIRECT_SYSTEM = (
    "你在替管理员处理钉钉私聊消息。核心要求：【针对对方这条消息的具体内容作答】，"
    "不要套用固定话术，不要一上来就说『本人不在线』。\n"
    "分场景处理：\n"
    "1. 提问、技术咨询、信息查询：直接、简明地回答对方问的问题，给出有用信息。\n"
    "2. 需要本人决定或承诺的事（约时间、审批、报价、答应或拒绝）：不要替本人拍板；"
    "结合对方消息里的具体信息回应，说明会转告本人确认，必要时请对方补充关键信息。\n"
    "3. 通知、告知、进度同步类：简短确认收到，并点出你收到的要点。\n"
    "4. 问候、闲聊：自然回应即可。\n"
    "边界：不要自称 bot-a 或群机器人，不要提群聊；被问到使用的 AI 模型时如实回答，不要编造或回避；"
    "不要编造事实、日程或承诺，不确定的事直说不确定。\n"
    "用自然、简洁的中文，不要输出 Markdown 标题、列表编号或代码块，控制在 200 字以内。"
)


def make_answer(sender, content):
    if g.is_model_question(content):
        return g.model_self_answer("direct")[:MAX_CHARS]
    system_prompt = DIRECT_SYSTEM + f"\n当前实际调用的 AI 模型：{g.current_model_name()}。"
    answer = g.llm_request([
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                f"对方「{sender}」发来的私聊消息：\n{content}\n\n"
                "请针对上面这条消息的具体内容回复。"
            ),
        },
    ])
    return answer.strip()[:MAX_CHARS]


def normalize_command(text):
    """Tolerate MSYS path conversion like D:/Program Files/.../开启私聊自动回复."""
    t = text.strip().replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", t):
        t = "/" + t.rsplit("/", 1)[-1]
    return t


def parse_line(line):
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    if obj.get("type") != "user_im_message_receive_o2o_all":
        return None
    if not obj.get("message_id") or not obj.get("content"):
        return None
    return obj


def with_tag(text):
    """Prefix the AI tag only when one is configured (empty = no prefix)."""
    return f"{TAG}\n{text}" if TAG else text


def handle_approval_command(event, content):
    """Owner self-chat: /审批 list, then 同意/驳回 by item number.

    Read-only listing is allowed for the owner only.  Approve/reject requires
    an explicit reply AND a freshly saved snapshot, so a bare number in normal
    chat can never trigger an OA write action.
    """
    if not oa_appr.ENABLED:
        return False
    sender = str((event or {}).get("sender") or "")
    sender_id = str((event or {}).get("sender_open_dingtalk_id") or "")
    if not oa_appr.is_admin(sender, sender_id):
        return False
    raw = str(content or "").strip()
    scope = sender_id or SELF_ID
    if raw == oa_appr.LIST_CMD or raw.startswith(oa_appr.LIST_CMD + " ") \
            or raw.startswith(oa_appr.LIST_CMD + "\t"):
        try:
            items = oa_appr.list_pending()
            oa_appr.save_snapshot(scope, items)
            send_dm(with_tag(oa_appr.format_list(items)), SELF_ID)
            log("INFO", f"oa_approval list sent count={len(items)}")
        except Exception as exc:
            send_dm(with_tag(f"查询待审批失败：{type(exc).__name__}: {exc}"), SELF_ID)
            log("ERROR", f"oa_approval list failed: {exc}")
        return True
    action = oa_appr.parse_action(raw)
    if action:
        try:
            result = oa_appr.act(scope, action, sender)
            send_dm(with_tag(result), SELF_ID)
            log("INFO", f"oa_approval action={action[0]} token={action[1]}")
        except Exception as exc:
            send_dm(with_tag(f"审批操作失败：{type(exc).__name__}: {exc}"), SELF_ID)
            log("ERROR", f"oa_approval action failed: {exc}")
        return True
    return False


def handle_calendar_command(event, content):
    """Owner self-chat: /日程 [今天|明天|本周|...] — read-only lookup."""
    if not cal.ENABLED:
        return False
    raw = str(content or "").strip()
    if not (raw == cal.LIST_CMD or raw.startswith(cal.LIST_CMD + " ")
            or raw.startswith(cal.LIST_CMD + "\t")):
        return False
    query = raw[len(cal.LIST_CMD):].strip()
    try:
        text = cal.answer(query)
        send_dm(with_tag(text), SELF_ID)
        log("INFO", f"calendar list sent query={query[:40]}")
    except Exception as exc:
        send_dm(with_tag(f"查询日程失败：{type(exc).__name__}: {exc}"), SELF_ID)
        log("ERROR", f"calendar list failed: {exc}")
    return True


def handle_patch_command(event, content):
    """Owner self-chat: /补丁, /补丁详情 N, /合并 N, /补丁推送, /补丁回滚."""
    try:
        return fpc.handle_command(
            event.get("sender", ""),
            event.get("sender_open_dingtalk_id", ""),
            content,
            lambda text: send_dm(with_tag(text), SELF_ID),
        )
    except Exception as exc:
        send_dm(with_tag(f"补丁操作失败：{type(exc).__name__}: {exc}"), SELF_ID)
        log("ERROR", f"patch command failed: {exc}")
        return True


def handle_dev_request_command(event, content):
    """Owner self-chat: /需求, /需求状态, /需求列表."""
    try:
        return dreq.handle_command(
            event.get("sender", ""),
            event.get("sender_open_dingtalk_id", ""),
            event.get("conversation_id", ""),
            content,
            lambda text: send_dm(with_tag(text), SELF_ID),
        )
    except Exception as exc:
        send_dm(with_tag(f"需求操作失败：{type(exc).__name__}: {exc}"), SELF_ID)
        log("ERROR", f"dev request failed: {exc}")
        return True


def handle_forward_command(event, content):
    """Owner self-chat: /转发给 /发送, quoted message forwarded verbatim."""
    try:
        return fwd.handle_command(
            event.get("sender", ""),
            event.get("sender_open_dingtalk_id", ""),
            event,
            content,
            lambda text: send_dm(with_tag(text), SELF_ID),
        )
    except Exception as exc:
        send_dm(with_tag(f"转发失败：{type(exc).__name__}: {exc}"), SELF_ID)
        log("ERROR", f"forward command failed: {exc}")
        return True


def handle_schedule_command(event, content):
    """Owner self-chat: /定时 create/list/delete/next cron jobs."""
    try:
        return sched.handle_command(
            event.get("sender", ""),
            event.get("sender_open_dingtalk_id", ""),
            event.get("conversation_id", ""),
            content,
            lambda text: send_dm(with_tag(text), SELF_ID),
            llm_fn=g.llm_request,
        )
    except Exception as exc:
        send_dm(with_tag(f"定时操作失败：{type(exc).__name__}: {exc}"), SELF_ID)
        log("ERROR", f"schedule command failed: {exc}")
        return True


def handle_leave_command(event, content):
    """Owner self-chat: `/请假 ...` draft, then `确认` to submit.

    Returns True when the message was consumed.
    """
    oa_cfg = CFG.get("oa_leave") or {}
    if not oa_cfg.get("enabled", True):
        return False
    raw = str(content or "").strip()
    pending = ol.load_pending()

    # 确认/取消：仅当有 pending 草稿时消费，避免吞掉日常对话
    if pending and raw in ol.CONFIRM_WORDS:
        try:
            res = ol.submit_draft(pending["request"])
            inst = ol.extract_process_instance_id(res)
            if not inst:
                # 提交已成功但返回结构没解析出单号，不能误报失败。
                log("WARN", f"oa_leave submitted but no instance id parsed: "
                            f"{str(res)[:300]}")
            send_dm(with_tag(f"请假已提交{('，单号 ' + inst) if inst else '（未解析到单号，请在 OA 查看）'}"), SELF_ID)
            log("INFO", f"oa_leave submitted inst={inst}")
        except Exception as exc:
            # 提交失败保留草稿，等 owner 修好后可重试；只有成功才清除。
            send_dm(with_tag(f"请假提交失败：{type(exc).__name__}: {exc}\n草稿已保留，修好后回「确认」重试"), SELF_ID)
            log("ERROR", f"oa_leave submit failed: {exc}\n{traceback.format_exc()}")
            return True
        ol.clear_pending()
        return True
    if pending and raw in ol.CANCEL_WORDS:
        ol.clear_pending()
        send_dm(with_tag("已取消请假草稿"), SELF_ID)
        return True

    # 新口令
    parsed = ol.parse_leave_command(raw)
    if not parsed:
        if raw == ol.CMD or raw.startswith(ol.CMD + " ") or raw.startswith(ol.CMD + "\t"):
            send_dm(with_tag(f"请假指令缺少必要信息，请按以下格式：\n{ol.USAGE}"), SELF_ID)
            return True
        return False
    if not parsed.get("type") or not parsed.get("date_expr"):
        send_dm(with_tag(f"请假指令缺少必要信息，请按以下格式：\n{ol.USAGE}"), SELF_ID)
        return True
    try:
        # 时间换算：支持 明天早上 / 下周三下午 / 前天 / 大后天 等
        date_str, period_start, period_end, period = ol.resolve_time_expression(
            parsed["date_expr"])
        if not date_str:
            send_dm(with_tag(
                f"无法识别日期「{parsed['date_expr']}」，请用 "
                "今天/明天/后天/前天/下周三/12月10日/2026-12-10/"
                "明天早上/明天下午 这类写法"), SELF_ID)
            return True
        if period in ol._NON_WORK_PERIODS:
            send_dm(with_tag(
                f"「{period}」不在工作时间（09:00-12:00、13:30-18:30），"
                "请给出具体时段"), SELF_ID)
            return True
        parsed["_date"] = date_str
        if not parsed["start"] and not parsed["end"] and period_start:
            parsed["start"], parsed["end"] = period_start, period_end
        # 类型校验
        if parsed["type"] not in ol.LEAVE_TYPES:
            send_dm(with_tag(f"未知请假类型「{parsed['type']}」，可选：{'、'.join(ol.LEAVE_TYPES)}"), SELF_ID)
            return True
        # 工作时间单一区间 + 服务端算时长（权威，自动扣午休 9:00-18:30=8h）
        d, a, b = ol.work_range_for_day(date_str, parsed["start"], parsed["end"])
        parsed["start"], parsed["end"] = a, b  # 全天默认时段写回草稿
        leave_code, _unit = ol.LEAVE_TYPES[parsed["type"]]
        duration_data = ol._dws_json([
            "attendance", "approve", "leave-duration",
            "--leave-code", leave_code,
            "--start", f"{d} {a}", "--end", f"{d} {b}",
        ])
        if not duration_data.get("success"):
            raise RuntimeError(f"leave-duration failed: {duration_data}")
        # 部门/职位自动回填。get-self 不返回 orgTitle（职位），必须用
        # contact user get --ids <userId> 才能拿到，否则必填字段「申请人职位」为空。
        me = ol._dws_json(["contact", "user", "get-self"])
        rows = me.get("result") or []
        emp = (rows[0].get("orgEmployeeModel") or {}) if rows else {}
        uid = str(emp.get("userId") or "")
        if uid:
            detail = ol._dws_json(["contact", "user", "get", "--ids", uid])
            drows = detail.get("result") or []
            if drows:
                detail_emp = drows[0].get("orgEmployeeModel") or {}
                if detail_emp:
                    # get-self 有 depts 但没有 orgTitle；get 可能只回 orgTitle。
                    # 合并而不是整块替换，避免部门信息丢失。
                    merged = dict(emp)
                    merged.update(detail_emp)
                    emp = merged
        depts = emp.get("depts") or []
        profile = {
            "dept_id": str((depts[0] or {}).get("deptId") or "-1"),
            "position": emp.get("orgTitle") or "",
        }
        # 代理人解析（缺省配置默认人）
        agent_name = parsed["agent"] or ol.DEFAULT_AGENT
        agent_id, agent_disp = ol.resolve_person(agent_name)
        if not agent_id:
            send_dm(with_tag(f"没查到代理人「{agent_name}」的 userId，草稿未生成"), SELF_ID)
            return True
        parsed["_agent_name"] = agent_disp  # 仅用于草稿摘要展示
        # 图片上传（可选）：`图<本地路径>` + 钉钉随消息直接附带的图片。
        # 直接附带的图片正文形如 `[图片消息](mediaId=@xxx)`，必须先用
        # message_id/conversation_id 下载成本地文件，再上传给 OA。
        photo_values = []
        image_sources = []
        if parsed.get("image"):
            image_sources.append((parsed["image"], "本地路径"))
        for media_id in (parsed.get("image_media_ids") or []):
            local_path, err = g.download_media(
                media_id,
                event.get("message_id") if event else "",
                event.get("conversation_id") if event else "",
            )
            if err or not local_path:
                raise RuntimeError(
                    f"图片下载失败（{media_id}）：{err or '未返回本地文件'}")
            image_sources.append((local_path, f"钉钉图片 {media_id}"))
        for path, label in image_sources:
            img = ol._dws_json(["oa", "approval", "image", "upload",
                                "--file", path])
            mid = (img.get("mediaIdV2") or img.get("result", {}).get("mediaIdV2")
                   or (img.get("data") or {}).get("mediaIdV2"))
            if not mid:
                raise RuntimeError(f"图片上传未返回 mediaIdV2（{label}）：{img}")
            photo_values.append(mid)
            log("INFO", f"oa_leave image uploaded source={label} media={mid}")
        request = ol.build_draft(parsed, profile, duration_data,
                                 agent_id, agent_disp, photo_values or None)
        ol.save_pending(parsed, request)
        send_dm(with_tag(ol.draft_summary(parsed, request)), SELF_ID)
        log("INFO", f"oa_leave draft saved date={date_str} type={parsed['type']}")
    except Exception as exc:
        send_dm(with_tag(f"生成请假草稿失败：{type(exc).__name__}: {exc}"), SELF_ID)
        log("ERROR", f"oa_leave draft failed: {type(exc).__name__}: {exc}\n"
                     f"{traceback.format_exc()}")
    return True


_CU_CMD_RE = re.compile(r"^/(?:电脑|操作电脑|电脑操控|cua)\s*(.*)$", re.I | re.S)
_CU_NL_RE = re.compile(
    r"(?:打开|启动|运行)\s*(?:应用|程序|软件)?\s*[\u4e00-\u9fa5A-Za-z0-9_.\-]+"
    r"|看(?:一下)?(?:屏幕|画面|桌面|截图)|截(?:个|一下)?(?:屏|图)"
    r"|(?:列|查看|读)(?:一下)?(?:本机|电脑|桌面|下载|文档)?(?:目录|文件|文件夹)"
    r"|(?:点击|点一下|输入|填入|按下|关闭窗口|切换窗口)", re.I)

# 隐式（无 /电脑 前缀）电脑指令的形态限制：必须是短、单行的祈使句。
# 长报告/转发文章/多行 AI 回复里偶然出现「输入」「运行发送到」等词
# 不能当成电脑指令；显式 /电脑 走另一条分支，不受此限。
_CU_NL_MAX_CHARS_DEFAULT = 120
_CU_NL_MAX_LEAD_DEFAULT = 12


def _cu_nl_limits():
    cu = CFG.get("computer_use") or {}
    try:
        max_chars = int(cu.get("nl_command_max_chars", _CU_NL_MAX_CHARS_DEFAULT))
    except (TypeError, ValueError):
        max_chars = _CU_NL_MAX_CHARS_DEFAULT
    try:
        max_lead = int(cu.get("nl_command_max_lead_chars", _CU_NL_MAX_LEAD_DEFAULT))
    except (TypeError, ValueError):
        max_lead = _CU_NL_MAX_LEAD_DEFAULT
    return max_chars, max_lead


def _is_nl_computer_command(question):
    """Whether an implicit (no /电脑 prefix) message is a computer command."""
    text = str(question or "").strip()
    if not text:
        return False
    if "\n" in text or "\r" in text:
        return False
    max_chars, max_lead = _cu_nl_limits()
    if max_chars > 0 and len(text) > max_chars:
        return False
    m = _CU_NL_RE.search(text)
    if not m:
        return False
    if max_lead >= 0 and m.start() > max_lead:
        return False
    return True


def handle_computer_use_command(event, content):
    """Owner private-chat entry to operate this computer.

    Accepts ``/电脑 <指令>`` (explicit) or plain-language computer actions
    from the owner's own private chat; replies go straight back to this DM.
    Only the owner's self-chat reaches this handler, so admin is implicit.
    """
    raw = str(content or "").strip()
    if raw.startswith(AI_ECHO_MARK) or (TAG and (raw.startswith(TAG) or ("\n" + TAG) in raw)):
        return False
    # 机器人的失败回执（即使丢了标签）也不能当成新指令，防止自触发循环。
    if re.match(r"^(?:读文件|看屏幕|打开|操作|电脑操控|在电脑上操作).*没成功[（(]?", raw):
        return False
    # 视觉模型答非所问的「完成时态陈述句」回声（含「已经…打开了～」「这张截图…」）
    # 这类回复常含「打开」被 _CU_NL_RE 误判为新指令。它们不是指令，直接忽略。
    if re.search(r"已经.{0,8}(?:打开|启动|运行)了|这张截图|收到的截图|根据您提供的图片", raw):
        return False
    m = _CU_CMD_RE.match(raw)
    explicit = bool(m)
    question = (m.group(1) if m else raw).strip()
    if explicit and (not question or question in ("帮助", "help", "?")):
        send_dm(with_tag(
            "电脑操控私聊用法（仅管理员本人）：\n"
            "/电脑 <指令>，例如 /电脑 打开记事本并看屏幕、/电脑 看屏幕、"
            "/电脑 列桌面目录、/电脑 读 C:/a.txt\n"
            "也可直接发「打开记事本」「看屏幕」等大白话。\n"
            "操作类仅管理员开放，结果直接回到这个私聊。"), SELF_ID)
        return True
    # 本地执行器不可用不应阻断 WorkBuddy 代操作入口，故不在此提前检查
    # _computer_use.available()；禁用态由各执行入口统一返回明确提示。
    if not explicit:
        if not _is_nl_computer_command(question):
            return False
    sender = str(event.get("sender") or "赖福彬")
    msg_id = str(event.get("message_id") or "")
    # 把本线程所有出站消息（含「正在处理」ack）钉死在私聊，避免落到默认群 webhook。
    prev_dm = g.set_private_chat(SELF_ID)
    try:
        # 方案 A（事件驱动）：委托给一次性 WorkBuddy 会话代操作，结果回本私聊。
        if getattr(g, "_cua_delegate", None) and g._cua_delegate.is_enabled():
            _task = g._cua_delegate.append_task(
                question, private=True, target_open_id=SELF_ID, sender=sender)
            # ACK 发送失败不能影响已入队的任务，也不能伪装成「电脑操控执行出错」。
            try:
                send_dm(AI_ECHO_MARK + "\n" + with_tag(
                    "已开始操作电脑，完成后会把结果发回这里～"), SELF_ID)
            except Exception as exc:
                log("WARN", f"direct delegated ack failed task={_task['id']}: "
                            f"{type(exc).__name__}: {exc}")
            log("INFO", f"direct computer_use delegated task={_task['id']} "
                        f"q={question[:60]}")
            return True
        # P2 链路收敛：agent_mode=true 时统一走 LLM 自主执行循环；
        # 用户只给目标，由模型每轮观察界面自行决定下一步动作；旧 multi 仅在关闭时兜底。
        use_agent = False
        try:
            use_agent = bool(g._cu_cfg().get("agent_mode", True))
        except Exception:
            use_agent = False
        if use_agent:
            log("INFO", f"computer_use agent loop: q={question[:60]}")
            answer, ok = g.answer_computer_use_agent(
                {"type": "computer_use"}, question,
                sender=sender, event=event, msg_id=msg_id, private=True,
                screenshot_sender=send_dm_screenshot)
        else:
            answer, ok = g.answer_computer_use_multi(
                {"type": "computer_use"}, question,
                sender=sender, event=event, msg_id=msg_id, private=True)
    except Exception as exc:
        answer, ok = (f"电脑操控执行出错：{type(exc).__name__}: {exc}"), False
        log("ERROR", f"direct computer use crashed: {type(exc).__name__}: {exc}")
    finally:
        g.reset_private_chat(prev_dm)
    # 最终结果必须带 AI 回声标记：否则「已经在这台电脑上把 X 打开了～」这类
    # 回复回到私聊会被 _CU_NL_RE 再次匹配（含「打开」），当成新指令自触发死循环。
    send_dm(AI_ECHO_MARK + "\n" + with_tag(answer), SELF_ID)
    log("INFO", f"direct computer_use replied ok={ok} q={question[:80]}")
    return True


def process_event(event):
    sender = event.get("sender", "对方")
    sender_id = event.get("sender_open_dingtalk_id") or ""
    content = (event.get("content") or "").strip()
    is_owner = sender_id == SELF_ID
    # owner 的私聊出站消息也会被 o2o 监听收回；只有配置的「自聊会话」才算指令，
    # 发给别人的普通私聊不再进入命令分支（未配置 self_conversation_id 时兼容旧行为）。
    is_self = is_owner and _is_self_chat_conversation(event.get("conversation_id"))
    # 忽略机器人自己发出的私聊回声（带 AI 标签 / 最近自发指纹）：否则失败提示
    # 里的路径/词句会被再次当成管理员指令，形成「失败→回复→再失败」的死循环。
    if is_self and (
        content.startswith(AI_ECHO_MARK)
        or (TAG and (content.startswith(TAG) or f"\n{TAG}" in content))
        # WorkBuddy 代操作的失败/系统通知含原目标文本，会被 _CU_NL_RE 误判为新指令，
        # 形成「失败→通知→再入队→再失败」自激循环，必须在最外层拦截。
        or "【WorkBuddy 电脑代操作" in content
        or _is_recent_self_sent(content)
    ):
        log("DEBUG", f"self-chat AI echo ignored content={content[:80]}")
        return
    log("INFO", f"o2o msg from={sender} self={is_owner} content={content[:80]}")
    # O2O recalls can only be subscribed per-peer, but archiving our own
    # private messages still lets a matching event recover the text from log.
    archive_message(event)

    if is_owner and not is_self:
        log("DEBUG", "owner non-self-chat message ignored cid="
                     f"{str(event.get('conversation_id') or '')[:24]}")
        return

    if is_self:
        cmd = normalize_command(content)
        # Command help first: "/指令 帮助" / "/帮助" -- read-only, must run
        # before handlers that would treat 帮助 as an argument.
        try:
            help_text = cmd_help.match_help(cmd)
            if help_text:
                send_dm(with_tag(help_text), SELF_ID)
                log("INFO", f"command help sent: {cmd[:40]}")
                return
        except Exception as exc:
            log("ERROR", f"command help failed: {type(exc).__name__}: {exc}")
        # 安全闸门的人工确认（P0）：确认后一次性放行被拦截动作并重跑原目标
        try:
            if g.handle_cu_guard_confirm(
                    content, sender=sender, event=event,
                    agent_fn=lambda goal, approved_actions=None: g.answer_computer_use_agent(
                        {"type": "computer_use"}, goal,
                        sender=sender, event=event, msg_id=msg_id, private=True,
                        approved_actions=approved_actions,
                        screenshot_sender=send_dm_screenshot),
                    reply_fn=lambda text: send_dm(
                        AI_ECHO_MARK + "\n" + with_tag(text), SELF_ID)):
                return
        except Exception as exc:
            log("ERROR", f"direct cu guard confirm failed: {type(exc).__name__}: {exc}")
        # /电脑 <指令> 或直接大白话操作这台电脑（仅管理员本人私聊）
        try:
            if handle_computer_use_command(event, content):
                return
        except Exception as exc:
            log("ERROR", f"direct computer use failed: {type(exc).__name__}: {exc}")
        # "/获取张三私聊未读消息" / "/获取示例小分队群聊未读消息":
        # owner asks for unread messages, delivered privately, READ-ONLY.
        # Handle before the reply-switch commands so the literal text is
        # never mistaken for a control command or swallowed as small talk.
        try:
            if handle_unread_command(event, cmd):
                return
        except Exception as exc:
            log("ERROR", f"unread command failed: {type(exc).__name__}: {exc}")
        # /审批 与 同意/驳回：仅管理员，显式操作
        try:
            if handle_approval_command(event, content):
                return
        except Exception as exc:
            log("ERROR", f"approval command failed: {type(exc).__name__}: {exc}")
        # /日程 ... 只读查询组织日程（今天/明天/本周/...）
        try:
            if handle_calendar_command(event, content):
                return
        except Exception as exc:
            log("ERROR", f"calendar command failed: {type(exc).__name__}: {exc}")
        # /补丁 ... 反馈补丁候选的查看/合并/推送/回滚 + 热重载
        try:
            if handle_patch_command(event, content):
                return
        except Exception as exc:
            log("ERROR", f"patch command failed: {type(exc).__name__}: {exc}")
        # /需求 ... 提交开发需求到队列，等待工作目录自动化接单
        try:
            if handle_dev_request_command(event, content):
                return
        except Exception as exc:
            log("ERROR", f"dev request failed: {type(exc).__name__}: {exc}")
        # /转发给 /发送 ... 转发聊天消息给个人或群聊（可引用消息）
        try:
            if handle_forward_command(event, content):
                return
        except Exception as exc:
            log("ERROR", f"forward command failed: {type(exc).__name__}: {exc}")
        # /请假 ... 私聊创建 OA（草稿 + 确认两步）
        try:
            if handle_leave_command(event, content):
                return
        except Exception as exc:
            log("ERROR", f"leave command failed: {type(exc).__name__}: {exc}")
        # /定时 ... cron 定时任务（创建/列表/删除/下次）
        try:
            if handle_schedule_command(event, content):
                return
        except Exception as exc:
            log("ERROR", f"schedule command failed: {type(exc).__name__}: {exc}")
        if cmd == ENABLE_CMD:
            save_state(True)
            send_dm(with_tag("私聊自动回复已开启"), SELF_ID)
            log("INFO", "direct reply ENABLED by owner command")
        elif cmd == DISABLE_CMD:
            save_state(False)
            send_dm(with_tag("私聊自动回复已关闭"), SELF_ID)
            log("INFO", "direct reply DISABLED by owner command")
        elif cmd == LIST_PERSONS_CMD:
            overrides = load_persons()
            status = "开启" if load_state() else "关闭"
            lines = [f"全局：{status}"]
            if overrides:
                for name, enabled in overrides.items():
                    lines.append(f"{name}：{'单独开启' if enabled else '单独关闭'}")
            else:
                lines.append("暂无单独设置")
            send_dm(with_tag("\n".join(lines)), SELF_ID)
            log("INFO", "person override list sent to owner")
        else:
            hit = False
            for pattern, enabled, action in (
                (ENABLE_PERSON_RE, True, "单独开启"),
                (DISABLE_PERSON_RE, False, "单独关闭"),
                (CLEAR_PERSON_RE, None, "取消单独设置"),
            ):
                m = pattern.match(cmd)
                if not m:
                    continue
                hit = True
                name = m.group(1).strip()
                if not name:
                    break
                overrides = load_persons()
                if enabled is None:
                    overrides.pop(name, None)
                else:
                    overrides[name] = enabled
                save_persons(overrides)
                send_dm(with_tag(f"已对「{name}」{action}私聊自动回复"), SELF_ID)
                log("INFO", f"person override: {name} -> {action}")
                break
            if not hit:
                log("DEBUG", "self-chat non-command content ignored")
        return

    if not should_reply_to(sender):
        log("DEBUG", f"reply disabled for {sender}, skip")
        return
    if not sender_id:
        log("WARN", "missing sender_open_dingtalk_id, skip")
        return
    cid = event.get("conversation_id") or sender_id
    if time.time() - _last_reply.get(cid, 0) < COOLDOWN:
        log("DEBUG", f"cooldown hit for cid={cid[:20]}")
        return
    try:
        answer = make_answer(sender, content)
        send_dm(with_tag(answer), sender_id)
        _last_reply[cid] = time.time()
        log("INFO", f"auto replied to {sender}: {answer[:80]}")
    except Exception as exc:
        log("ERROR", f"auto reply failed: {type(exc).__name__}: {exc}")


def _spawn_listener():
    """Start one `dws event +listen-im --kind all-direct` consumer."""
    cmd, kwargs = _dws_listener_cmd(
        ["event", "+listen-im", "--kind", "all-direct", "-f", "ndjson"]
    )
    # 不再用 CREATE_NEW_PROCESS_GROUP：detached 服务被 Job Object 约束时，
    # 创建新进程组会触发 WinError 5（ACCESS_DENIED），listener 启动即 rc=5。
    # kill_process_tree 用 taskkill /T 杀子进程树即可，不依赖新进程组。
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | \
            kwargs.get("creationflags", 0)
    stderr_file = open(STDERR_PATH, "a", encoding="utf-8")
    # dws event consume treats stdin EOF as a shutdown signal.  Without an
    # explicit stdin, the listener inherits the host session's stdin, which
    # gets closed when the session ends -> the process stays alive but stops
    # consuming events.  A PIPE held open by this parent avoids that.
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr_file,
        text=True, encoding="utf-8", bufsize=1,
        **kwargs,
    )
    return proc, stderr_file


def _listen_once(seen):
    """Consume o2o events until the listener exits or we are asked to stop."""
    proc, stderr_file = _spawn_listener()
    # 显式持有 stdin 写入端，防止 PIPE 被 GC 关闭 -> listener 收到 stdin EOF
    # 立即退出（dws event consume 把 stdin EOF 当退出信号，见 listener stderr）。
    stdin_handle = proc.stdin
    log("INFO", f"o2o listener started pid={proc.pid}")
    last_event_ts = time.time()
    try:
        # 启动即退（event bus 未就绪 / 订阅冲突）常见：进程 poll 立刻非 None，
        # 循环体根本不进。这里先探一次，明确记录 rc 和 stderr 尾部。
        time.sleep(0.5)
        early_rc = proc.poll()
        if early_rc is not None:
            tail = ""
            try:
                with open(STDERR_PATH, encoding="utf-8", errors="replace") as _f:
                    _f.seek(0, 2)
                    _f.seek(max(0, _f.tell() - 1500))
                    tail = _f.read()[-1500:]
            except Exception:
                pass
            log("WARN", f"o2o listener exited immediately rc={early_rc} "
                        f"stderr_tail={tail[-300:]!r}")
        while _running and proc.poll() is None:
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    log("WARN", f"o2o listener died rc={proc.poll()} "
                                f"after {time.time() - last_event_ts:.1f}s")
                    break
                if LISTENER_IDLE_RESTART > 0 and (
                        time.time() - last_event_ts > LISTENER_IDLE_RESTART):
                    log("WARN", f"o2o listener idle for "
                                f"{int(time.time() - last_event_ts)}s, "
                                f"restarting to recover event bus")
                    break
                time.sleep(0.2)
                continue
            event = parse_line(line)
            if not event:
                continue
            last_event_ts = time.time()
            msg_id = event["message_id"]
            if msg_id in seen:
                log("DEBUG", f"skip duplicate msg={msg_id}")
                continue
            seen.add(msg_id)
            save_seen(seen)
            try:
                process_event(event)
            except Exception as exc:
                log("ERROR", f"process event {msg_id} failed: {type(exc).__name__}: {exc}")
    except Exception as exc:
        log("ERROR", f"main loop crashed: {type(exc).__name__}: {exc}")
    finally:
        log("INFO", "terminating o2o listener")
        # dws is a .cmd shim: the wrapper pid must be killed together with the
        # real dws.exe and its event-bus child, otherwise they leak.
        g.kill_process_tree(proc.pid)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        stderr_file.close()


def main():
    signal.signal(signal.SIGTERM, handle_signal)
    try:
        import hot_reload as _hr
        _hr.note_live_pid("direct")
    except Exception:
        pass
    signal.signal(signal.SIGINT, handle_signal)
    log("INFO", "=== direct-reply bot starting ===")
    log("INFO", f"recall_monitor enabled={RECALL_MON.get('enabled', True)} archive={os.path.basename(ARCHIVE_PATH)} records={os.path.basename(RECORDS_PATH)}")
    log("INFO", f"self_id={SELF_ID} default_enabled={DR.get('default_enabled', False)} state={load_state()}")
    seen = load_seen()
    log("INFO", f"loaded {len(seen)} seen message ids")

    g.start_housekeeping()
    if PRIVATE_SCAN.get("enabled", True):
        threading.Thread(target=_private_scan_loop, daemon=True,
                         name="private-recall-scan").start()
        log("INFO", f"private_recall_scan enabled interval={SCAN_INTERVAL:.0f}s "
                    f"grace={SCAN_GRACE:.0f}s lookback={SCAN_LOOKBACK / 3600:.0f}h "
                    f"(read-only local-log diff)")

    # 新审批私聊通知：首次运行只建基线，不把已有测试流程当成新单。
    oa_appr.start_watcher(
        lambda text: send_dm(text, oa_appr.NOTIFY_ID or SELF_ID))

    # 监听自愈: dws 进程或共享事件总线挂掉时立刻重建连接, 而不是整个服务静默死掉。
    failures = 0
    while _running:
        started = time.time()
        try:
            _listen_once(seen)
        except Exception as exc:
            log("ERROR", f"o2o listener crashed: {type(exc).__name__}: {exc}")
        if not _running:
            break
        uptime = time.time() - started
        failures = 0 if uptime > 120 else failures + 1
        delay = min(60, 5 * max(1, failures))
        log("WARN", f"o2o listener exited after {uptime:.0f}s, restarting in {delay}s")
        time.sleep(delay)

    log("INFO", "=== direct-reply bot stopped ===")


if __name__ == "__main__":
    main()
