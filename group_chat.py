#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Group auto-chat ("代聊") mode for 示例群聊.

Independent daemon: listens to ALL messages in the configured group (no
--query filter) and, while enabled, replies as the owner (--as user) with the
AI send tag disabled, so the message looks like a normal human colleague.

Only the owner can toggle the mode via /开启滴滴代聊 and /关闭滴滴代聊.
Toggling is silent (no confirmation message posted to the group).
"""
import json
import os
import shutil
import signal
import subprocess
import time
from datetime import datetime

import bot as g  # reuse CFG and the LLM model chain

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE_DIR, "group_chat_state.json")
SEEN_PATH = os.path.join(BASE_DIR, "group_chat_seen.json")
LOG_PATH = os.path.join(BASE_DIR, "group_chat.log")
STDERR_PATH = os.path.join(BASE_DIR, "group_chat_listener_stderr.log")

CFG = g.CFG
GC = CFG.get("group_chat") or {}
SELF_ID = GC.get("self_open_dingtalk_id") or CFG["query_whitelist"][0]
ENABLE_CMD = GC.get("enable_command", "/开启滴滴代聊")
DISABLE_CMD = GC.get("disable_command", "/关闭滴滴代聊")
PER_USER_COOLDOWN = GC.get("per_user_cooldown_seconds", 30)
MIN_INTERVAL = GC.get("min_reply_interval_seconds", 3)
MAX_CHARS = GC.get("max_reply_chars", 100)
SEEN_CAP = GC.get("seen_cap", 300)
GROUP_ID = CFG["conversation_id"]

_running = True
_last_global = 0.0
_last_by_user = {}

SYSTEM_PREFIXES = (
    "[图片消息]", "[语音通话]", "[语音消息]", "[视频消息]",
    "[文件]", "[聊天记录]", "[分享]", "[位置]", "[红包]",
)


def log(level, msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def handle_signal(signum, frame):
    global _running
    _running = False
    log("INFO", f"received signal {signum}, shutting down")


signal.signal(signal.SIGTERM, handle_signal)
signal.signal(signal.SIGINT, handle_signal)


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return bool(json.load(f).get("enabled", False))
    except FileNotFoundError:
        return bool(GC.get("default_enabled", False))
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


def _dws_cmd(args):
    """Windows dws is a .CMD shim and needs shell=True."""
    dws = shutil.which("dws") or "dws"
    full = [dws] + list(args)
    if os.name == "nt" and dws.lower().endswith(".cmd"):
        # CREATE_NO_WINDOW works with shell=True; without it the detached
        # service flashes a console window on every dws call.
        return (" ".join('"' + a + '"' for a in full),
                {"shell": True,
                 "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)})
    return full, {}


def send_group_text(text):
    """Post to the group as the owner, with the AI send tag disabled."""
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
    "3. 不要 @ 任何人，不要输出 Markdown 标题、列表编号、代码块或括号说明。\n"
    "4. 针对刚才这条群消息的内容接话：可以附和、追问、简短回应、接梗；"
    "不要编造事实，不要替本人做承诺或安排。\n"
    "5. 拿不准就简短回应，不要长篇大论，不要解释自己在做什么。"
)


def make_reply(sender, content):
    answer = g.llm_request([
        {"role": "system", "content": GROUP_SYSTEM},
        {
            "role": "user",
            "content": f"群里 {sender} 说：{content}\n\n请像真人同事一样简短接话。",
        },
    ])
    return answer.strip()[:MAX_CHARS]


def is_system_message(content):
    """Skip media/system placeholders that are not real chat content."""
    stripped = content.strip()
    return stripped.startswith(SYSTEM_PREFIXES)


def parse_line(line):
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    if obj.get("type") != "user_im_message_receive_group":
        return None
    if obj.get("conversation_id") != GROUP_ID:
        return None
    if not obj.get("message_id") or not obj.get("content"):
        return None
    return obj


def process_event(event):
    global _last_global
    sender = event.get("sender", "群里同学")
    sender_id = event.get("sender_open_dingtalk_id") or ""
    content = (event.get("content") or "").strip()
    is_self = sender_id == SELF_ID or sender in CFG["query_whitelist"]

    if is_self:
        cmd = content.strip()
        if cmd == ENABLE_CMD:
            save_state(True)
            log("INFO", "group chat mode ENABLED by owner command")
        elif cmd == DISABLE_CMD:
            save_state(False)
            log("INFO", "group chat mode DISABLED by owner command")
        # Never auto-reply to the owner's own messages (no self-chat).
        return

    if not load_state():
        return
    if sender_id in CFG["bot_senders"] or sender in CFG["bot_senders"]:
        return
    if CFG["mention_token"].lower() in content.lower():
        # Let the existing @bot-a bot handle these, avoid double replies.
        return
    if is_system_message(content):
        return

    now = time.time()
    user_key = sender_id or sender
    if now - _last_global < MIN_INTERVAL:
        log("DEBUG", "global interval throttle")
        return
    if now - _last_by_user.get(user_key, 0) < PER_USER_COOLDOWN:
        log("DEBUG", f"per-user throttle for {sender}")
        return

    log("INFO", f"group msg from={sender} content={content[:80]}")
    try:
        reply = make_reply(sender, content)
        if not reply:
            return
        send_group_text(reply)
        _last_global = time.time()
        _last_by_user[user_key] = time.time()
        log("INFO", f"group auto-chat replied to {sender}: {reply[:100]}")
    except Exception as exc:
        log("ERROR", f"group auto-chat failed: {type(exc).__name__}: {exc}")


def main():
    log("INFO", "=== group-chat bot starting ===")
    log("INFO", f"group={CFG['group_name']} cid={GROUP_ID} state={load_state()}")
    seen = load_seen()
    log("INFO", f"loaded {len(seen)} seen message ids")

    cmd, kwargs = _dws_cmd(
        ["event", "+listen-im", "--kind", "group", "--chat-id", GROUP_ID, "-f", "ndjson"]
    )
    # shell=True and creationflags are compatible on Windows.
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    kwargs["creationflags"] = creationflags | kwargs.get("creationflags", 0)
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
    log("INFO", f"group listener started pid={proc.pid}")
    try:
        while _running and proc.poll() is None:
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                time.sleep(0.2)
                continue
            event = parse_line(line)
            if not event:
                continue
            msg_id = event["message_id"]
            if msg_id in seen:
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
        log("INFO", "terminating group listener")
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        stderr_file.close()
        log("INFO", "=== group-chat bot stopped ===")


if __name__ == "__main__":
    main()
