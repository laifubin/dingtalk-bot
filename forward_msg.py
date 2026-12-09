#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理员转发聊天消息到指定联系人或群聊（群聊 / 私聊通用）。

用法（命令词可在 config.json 的 forward 段改）：
    /转发给 <姓名> [内容]      转发给某个人
    /转发到 <群名> [内容]      转发到某个群
    /转发给 <姓名>             转发「引用消息」的原文
    /转发到 <群名>             同上
    多条内容用单独一行 === 分隔，逐条发送；也支持事件里的引用消息列表。

设计要点：
  * 目标由 dws 自己解析：--user-query / --chat-query 要求唯一匹配，避免误发。
  * 只管理员可用（默认），复用 feedback_patch_ctl.is_admin，不在源码写真实人名/群名。
  * 原文以 markdown 发送、默认不加转发头；多条内容逐条发送，保留每段内部格式。
  * 单条消息长度有上限，超出截断；失败只回错误说明，不猜测目标、不重试。
  * 纯函数负责解析/拼装，便于单元测试；真正发送走 send_forward()。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CFG_FILE = os.path.join(BASE_DIR, "config.json")

CMD_PERSON_DEFAULT = "/转发给"
CMD_GROUP_DEFAULT = "/转发到"
ITEM_SEPARATOR_DEFAULT = "==="
USAGE_DEFAULT = (
    "用法：{person} <姓名> [内容] 转发给个人；{group} <群名> [内容] 转发到群聊。"
    " 不写内容则转发你引用的消息；多条内容用单独一行 {sep} 分隔，逐条以 markdown 原样发送。"
)


def load_cfg() -> Dict[str, Any]:
    try:
        with open(CFG_FILE, encoding="utf-8") as f:
            obj = json.load(f)
        section = (obj or {}).get("forward") or {}
        return section if isinstance(section, dict) else {}
    except (OSError, ValueError):
        return {}


FWD = load_cfg()


def is_enabled() -> bool:
    return bool(FWD.get("enabled", True))


def is_admin(sender: str, sender_id: str) -> bool:
    """Same admin gate as /需求 and /补丁 (defence in depth)."""
    try:
        import feedback_patch_ctl as fpc
        return fpc.is_admin(sender, sender_id)
    except Exception:
        return False


def _log(level: str, text: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [forward_msg] {level} {text}",
          flush=True)


def _cmd_pairs() -> List[Tuple[str, str]]:
    """(command, kind); longest command first so aliases cannot shadow each other."""
    pairs = [
        (str(FWD.get("to_person_command") or CMD_PERSON_DEFAULT).strip(), "person"),
        (str(FWD.get("to_group_command") or CMD_GROUP_DEFAULT).strip(), "group"),
    ]
    return [p for p in pairs if p[0]]


def _strip_leading_mentions(raw: str) -> str:
    """Group messages arrive as '@bot-a /转发给 张三 你好'."""
    return re.sub(r"^(?:@[^\s]+\s*)+", "", str(raw or "")).strip()


def match_command(raw: str) -> Optional[Tuple[str, str]]:
    """Return (kind, body) if the message is a forward command, else None.

    body is the text after the command word, still unparsed.  An empty body is
    a valid command (it means "forward the quoted message").
    """
    text = _strip_leading_mentions(raw)
    if not text:
        return None
    for cmd, kind in sorted(_cmd_pairs(), key=lambda p: -len(p[0])):
        if text == cmd:
            return kind, ""
        if text.startswith(cmd + " ") or text.startswith(cmd + "\t"):
            return kind, text[len(cmd):].strip()
    return None


def parse_target_body(body: str) -> Tuple[str, str]:
    """Split '张三 你好' / '「张三」 你好' into (target, payload)."""
    text = str(body or "").strip()
    if not text:
        return "", ""
    quoted = re.match(r"^[「『“\"'](.+?)[」』”\"']\s*(.*)$", text)
    if quoted:
        return quoted.group(1).strip(), quoted.group(2).strip()
    parts = text.split(None, 1)
    target = parts[0].strip()
    payload = parts[1].strip() if len(parts) > 1 else ""
    return target, payload


def quoted_text(event: Optional[Dict[str, Any]]) -> str:
    """Verbatim text of the message the sender quoted, if any."""
    event = event or {}
    q = event.get("quoted_message") or event.get("quotedMessage")
    if not isinstance(q, dict):
        return ""
    return str(q.get("content") or q.get("text") or "").strip()


def quoted_texts(event: Optional[Dict[str, Any]]) -> List[str]:
    """All quoted messages in an event (single quote included), in order."""
    event = event or {}
    raw = event.get("quoted_messages") or event.get("quotedMessages") or []
    items: List[str] = []
    if isinstance(raw, list):
        for q in raw:
            if isinstance(q, dict):
                text = str(q.get("content") or q.get("text") or "").strip()
                if text:
                    items.append(text)
    single = quoted_text(event)
    if single and single not in items:
        items.append(single)
    return items


def split_items(payload: str) -> List[str]:
    """Split a multi-message payload on a standalone separator line.

    Blank lines inside one item are kept, so markdown structure survives.
    """
    sep = str(FWD.get("item_separator") or ITEM_SEPARATOR_DEFAULT).strip()
    text = str(payload or "").replace("\r\n", "\n")
    if not sep:
        return [text.strip()] if text.strip() else []
    items: List[str] = []
    buf: List[str] = []
    for line in text.split("\n"):
        if line.strip() == sep:
            item = "\n".join(buf).strip()
            if item:
                items.append(item)
            buf = []
        else:
            buf.append(line)
    tail = "\n".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def build_message(sender: str, payload: str) -> str:
    """Send the original text as-is; header only when explicitly configured."""
    cap = int(FWD.get("max_chars") or 2000)
    text = str(payload or "").strip()
    if len(text) > cap:
        text = text[:cap] + "…"
    if not bool(FWD.get("include_header", False)):
        return text
    template = str(FWD.get("header_template") or "【{sender} 转发】")
    try:
        header = template.format(sender=sender)
    except Exception:
        header = f"【{sender} 转发】"
    return f"{header}\n{text}"


def usage() -> str:
    template = str(FWD.get("usage") or USAGE_DEFAULT)
    cmds = dict(_cmd_pairs())
    try:
        return template.format(person=cmds.get("person", CMD_PERSON_DEFAULT),
                               group=cmds.get("group", CMD_GROUP_DEFAULT),
                               sep=str(FWD.get("item_separator") or ITEM_SEPARATOR_DEFAULT))
    except Exception:
        return USAGE_DEFAULT


def _dws_cmd(args: List[str]) -> Tuple[Any, Dict[str, Any]]:
    dws = shutil.which("dws") or "dws"
    full = [dws] + list(args)
    if os.name == "nt" and str(dws).lower().endswith(".cmd"):
        return " ".join('"' + str(a) + '"' for a in full), {"shell": True}
    return full, {}


def send_forward(kind: str, target: str, message: str) -> Dict[str, Any]:
    """Resolve target by name via dws (unique match) and send as the owner."""
    flag = "--user-query" if kind == "person" else "--chat-query"
    args = [
        "chat", "+messages-send", "--as", "user",
        flag, str(target),
        "--markdown", "-", "--body-stdin",
        "--ai-tag=false", "--yes", "-f", "json",
    ]
    cmd, kwargs = _dws_cmd(args)
    proc = subprocess.run(
        cmd, input=message, text=True, encoding="utf-8",
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=60, **kwargs,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"dws markdown forward failed rc={proc.returncode}: {(proc.stderr or '')[:200]}"
        )
    try:
        result = json.loads((proc.stdout or "").strip())
    except ValueError:
        raise RuntimeError(f"bad dws output: {(proc.stdout or '')[:200]}")
    if not result.get("ok"):
        raise RuntimeError(f"dws forward not ok: {str(result)[:200]}")
    return result


def handle_command(sender: str, sender_id: str, event: Optional[Dict[str, Any]],
                   content: str, reply: Callable[[str], None]) -> bool:
    """Route a forward command.  Returns True when the message was consumed."""
    if not is_enabled():
        return False
    matched = match_command(content)
    if not matched:
        return False
    if bool(FWD.get("admins_only", True)) and not is_admin(sender, sender_id):
        _log("INFO", f"denied non-admin sender={sender}")
        return False

    kind, body = matched
    target, payload = parse_target_body(body)
    if not target:
        reply(usage())
        return True
    payload = payload.strip()
    items = split_items(payload) if payload else quoted_texts(event)
    if not items:
        reply(usage() + "\n（没有可转发的内容：请写内容或引用一条消息）")
        return True

    label = "个人" if kind == "person" else "群聊"
    total = 0
    for index, item in enumerate(items, 1):
        message = build_message(sender, item)
        try:
            send_forward(kind, target, message)
        except Exception as exc:
            _log("WARN", f"forward failed kind={kind} target={target} item={index}: "
                         f"{type(exc).__name__}: {exc}")
            reply(f"转发到{label}「{target}」第 {index} 条失败："
                  f"{type(exc).__name__}: {exc}")
            return True
        total += len(message)
    _log("INFO", f"forwarded kind={kind} target={target} items={len(items)} chars={total}")
    if len(items) > 1:
        reply(f"已转发 {len(items)} 条到{label}「{target}」（共 {total} 字）")
    else:
        reply(f"已转发到{label}「{target}」（{total} 字）")
    return True
