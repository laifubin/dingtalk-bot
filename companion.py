#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Group companion mode for 示例群聊.

Independent daemon: listens to ALL messages in the configured group. While the
companion service is enabled (toggled in bot.py by @bot-a /开启陪聊服务 and
/关闭陪聊服务), it replies with one short sentence as the bot-a webhook bot.

It skips its own/bot messages, messages containing @bot-a (handled by the
main bot), system/media placeholders, and messages while the owner-identity
group_chat 代聊 mode is active, to avoid double replies.
"""
import json
import os
import shutil
import signal
import subprocess
import time
from datetime import datetime

import bot as g

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CFG = g.CFG
COMP = CFG.get("companion") or {}
STATE_PATH = g.COMPANION_STATE_PATH
SEEN_PATH = os.path.join(BASE_DIR, COMP.get("seen_file", "companion_seen.json"))
LOG_PATH = os.path.join(BASE_DIR, "companion.log")
STDERR_PATH = os.path.join(BASE_DIR, "companion_listener_stderr.log")
GROUP_CHAT_STATE_PATH = os.path.join(BASE_DIR, "group_chat_state.json")

GROUP_ID = CFG["conversation_id"]
PER_USER_COOLDOWN = COMP.get("per_user_cooldown_seconds", 15)
MIN_INTERVAL = COMP.get("min_reply_interval_seconds", 3)
MAX_CHARS = COMP.get("max_reply_chars", 80)
SEEN_CAP = COMP.get("seen_cap", 300)
GC = CFG.get("group_chat") or {}
GC_ENABLE_CMD = GC.get("enable_command", "/开启滴滴代聊")
GC_DISABLE_CMD = GC.get("disable_command", "/关闭滴滴代聊")

SYSTEM_PREFIXES = (
    "[图片消息]", "[语音通话]", "[语音消息]", "[视频消息]",
    "[文件]", "[聊天记录]", "[分享]", "[位置]", "[红包]",
)

_running = True
_last_global = 0.0
_last_by_user = {}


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


def group_chat_enabled():
    """Avoid double replies when the owner-identity 代聊 mode is active."""
    try:
        with open(GROUP_CHAT_STATE_PATH, encoding="utf-8") as f:
            return bool(json.load(f).get("enabled", False))
    except (FileNotFoundError, ValueError, TypeError, OSError):
        return False


def is_system_message(content):
    return (content or "").strip().startswith(SYSTEM_PREFIXES)


COMPANION_SYSTEM = (
    "你是钉钉群「示例群聊」里的 bot-a，正在陪聊模式。\n"
    f"当前实际调用的 AI 模型：{g.current_model_name()}。\n"
    "要求：\n"
    "1. 针对群里刚说的这句话，用一句自然、简短的中文接话，最多 80 字。\n"
    "2. 不要 @ 任何人，不要输出 Markdown 标题、列表编号、代码块或括号说明。\n"
    "3. 不要提 AI、人工智能、机器人、自动回复、大模型、bot-a 或任何身份说明；"
    "但如果对方直接问是什么模型，要如实简短回答当前模型。\n"
    "4. 可以附和、追问、接梗或简短回应；不要编造事实，不要替人承诺或安排。\n"
    "5. 只回一句话，不要长篇大论，不要解释自己在做什么。"
)


def make_reply(sender, content):
    if g.is_model_question(content):
        return f"当前调用的是 {g.current_model_name()}。"
    answer = g.llm_request([
        {"role": "system", "content": COMPANION_SYSTEM},
        {
            "role": "user",
            "content": f"群里 {sender} 说：{content}\n\n请只回一句话接话。",
        },
    ])
    return (answer or "").strip()[:MAX_CHARS]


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

    if sender_id in CFG["bot_senders"] or sender in CFG["bot_senders"]:
        return
    if CFG["mention_token"].lower() in content.lower():
        return
    if content in (GC_ENABLE_CMD, GC_DISABLE_CMD):
        return
    if is_system_message(content):
        return
    if group_chat_enabled():
        return
    if not g.load_companion_state():
        return

    now = time.time()
    user_key = sender_id or sender
    if now - _last_global < MIN_INTERVAL:
        log("DEBUG", "global interval throttle")
        return
    if now - _last_by_user.get(user_key, 0) < PER_USER_COOLDOWN:
        log("DEBUG", f"per-user throttle for {sender}")
        return

    log("INFO", f"companion msg from={sender} content={content[:80]}")
    try:
        reply = make_reply(sender, content)
        if not reply:
            return
        g.send_webhook(reply)
        _last_global = time.time()
        _last_by_user[user_key] = time.time()
        log("INFO", f"companion replied to {sender}: {reply[:100]}")
    except Exception as exc:
        log("ERROR", f"companion reply failed: {type(exc).__name__}: {exc}")


def main():
    log("INFO", "=== companion bot starting ===")
    log(f"INFO", f"group={CFG['group_name']} cid={GROUP_ID} state={g.load_companion_state()}")
    seen = load_seen()
    log("INFO", f"loaded {len(seen)} seen message ids")

    dws = shutil.which("dws") or "dws"
    cmd = [
        dws, "event", "+listen-im",
        "--kind", "group",
        "--chat-id", GROUP_ID,
        "-f", "ndjson",
    ]
    stderr_file = open(STDERR_PATH, "a", encoding="utf-8")
    creationflags = (subprocess.CREATE_NEW_PROCESS_GROUP
                     | getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0
    kwargs = {}
    if os.name == "nt" and dws.lower().endswith(".cmd"):
        kwargs["shell"] = True
        cmd = " ".join('"' + str(c) + '"' for c in cmd)
    # Keep stdin open: dws event consume treats EOF as a shutdown signal.
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=stderr_file,
        text=True,
        encoding="utf-8",
        bufsize=1,
        creationflags=creationflags,
        **kwargs,
    )
    log("INFO", f"companion listener started pid={proc.pid}")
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
        log("INFO", "terminating companion listener")
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        stderr_file.close()
        log("INFO", "=== companion bot stopped ===")


if __name__ == "__main__":
    main()
