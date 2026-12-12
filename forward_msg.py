#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理员转发聊天消息到指定联系人或群聊（群聊 / 私聊通用）。

用法（命令词可在 config.json 的 forward 段改）：
    /发送 <姓名> [内容]        转发给某个人（目标自动识别）
    /发送 <群名> [内容]        转发到某个群（目标自动识别）
    /发送 <目标>               转发「引用消息」的原文
    旧口令 /转发给、/转发到 仍兼容，并强制指定个人/群聊目标。
    引用消息 + 手写内容：先发引用消息，再单独发手写内容。
    多条历史消息（上面/最近 N 条、左边 N 条、右边 N 条）用钉钉原生合并转发；
    后面再写内容时，先发历史消息，再单独发手写内容。
    手写内容用单独一行 === 分隔，合并为一条 markdown 发送（无源消息 ID）。

设计要点：
  * `/发送` 自动识别目标是联系人还是群聊；同名冲突时用旧口令强制指定，避免误发。
  * 目标按姓名/群名解析为唯一 openConversationId，避免误发；群名中的空格可用 `_` 代替。
  * 只管理员可用（默认），复用 feedback_patch_ctl.is_admin，不在源码写真实人名/群名。
  * 有源消息 ID 的历史消息走 dws +messages-combine-forward（单条走 +messages-forward）。
  * 无源消息 ID 的手写内容以 markdown 合并发送、默认不加转发头，保留每段内部格式。
  * 引用/历史消息与手写内容分开发送，不再互相覆盖。
  * 口语条数通过只读 dws 接口拉取当前会话历史，左侧=他人发言、右侧=本人发言。
  * 消息长度有上限，超出截断；失败只回错误说明，不猜测目标、不重试。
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

CMD_SEND_DEFAULT = "/发送"
CMD_PERSON_LEGACY = "/转发给"
CMD_GROUP_LEGACY = "/转发到"
ITEM_SEPARATOR_DEFAULT = "==="
MERGE_SEPARATOR = "\n\n---\n\n"
MERGED_MIN_CHARS = 4000
USAGE_DEFAULT = (
    "用法：{person} <姓名> [内容] 转发给个人；{group} <群名> [内容] 转发到群聊（目标自动识别）。"
    " 不写内容则转发引用的消息；引用消息+手写内容时先发引用再单独发手写内容；"
    "『上面10条/左边5条/右边2条』按口语指定历史条数，用钉钉原生合并转发，"
    "后面再写内容则先发历史再单独发手写；手写多条用单独一行 {sep} 分隔，合并为一条 markdown。"
)
# 口语条数：上面/最近=全部，左边=他人，右边=本人。
_COUNT_RE = re.compile(
    r"(?P<side>上面|上边|以上|前面|最近|左边|左侧|右边|右侧)\s*"
    r"(?P<num>\d+|[一二三四五六七八九十百]+)\s*条"
)
_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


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


def _primary_cmd_pairs() -> List[Tuple[str, str]]:
    """Commands shown in help text: one auto command for both target types."""
    send = str(FWD.get("send_command") or CMD_SEND_DEFAULT).strip()
    return [(send, "auto")] if send else []


def _cmd_pairs() -> List[Tuple[str, str]]:
    """All accepted commands, including legacy target-specific aliases.

    Longest command is tried first so aliases cannot shadow each other.
    """
    pairs = list(_primary_cmd_pairs())
    seen = {cmd for cmd, _ in pairs}
    legacy = (
        (str(FWD.get("to_person_command") or CMD_PERSON_LEGACY).strip(), "person"),
        (str(FWD.get("to_group_command") or CMD_GROUP_LEGACY).strip(), "group"),
    )
    for cmd, kind in legacy:
        if cmd and cmd not in seen:
            pairs.append((cmd, kind))
            seen.add(cmd)
    return pairs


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


def _cn_number(text: str) -> int:
    """Parse 10 / 十 / 十五 / 二十 / 一百零五 style counts."""
    text = str(text or "").strip()
    if text.isdigit():
        return int(text)
    if not text:
        return 0
    text = text.lstrip("零") or "零"
    if "百" in text:
        head, tail = text.split("百", 1)
        return (_cn_number(head) if head else 1) * 100 + _cn_number(tail)
    if "十" in text:
        head, tail = text.split("十", 1)
        return (_cn_number(head) if head else 1) * 10 + _cn_number(tail)
    if text == "零":
        return 0
    return _CN_DIGITS.get(text, 0)


def parse_count_request_with_rest(payload: str) -> Optional[Tuple[str, int, str]]:
    """Return (side, count, remaining_text) for a spoken count request.

    The count phrase may be followed by handwritten text, e.g.
    '上面10条 请重点看第二条'.  The remaining text is sent as a separate
    markdown message after the native history forward.
    """
    text = str(payload or "")
    m = _COUNT_RE.search(text)
    if not m:
        return None
    count = _cn_number(m.group("num"))
    if count <= 0:
        return None
    word = m.group("side")
    side = "self" if word in ("右边", "右侧") else \
           "others" if word in ("左边", "左侧") else "all"
    rest = (text[:m.start()] + " " + text[m.end():]).strip()
    rest = re.sub(r"^[，,、。：:\s]+", "", rest).strip()
    return side, count, rest


def parse_count_request(payload: str) -> Optional[Tuple[str, int]]:
    """Return (side, count) for '上面10条' / '左边5条' / '右边2条'."""
    parsed = parse_count_request_with_rest(payload)
    if not parsed:
        return None
    return parsed[0], parsed[1]


def fetch_recent_messages(conversation_id: str, limit: int) -> List[Dict[str, Any]]:
    """READ-ONLY: newest messages of a group/single chat (newest first)."""
    cid = str(conversation_id or "").strip()
    if not cid or limit <= 0:
        return []
    take = max(50, limit * 4)
    base = ["chat", "+chat-messages", "--group", cid,
            "--order", "desc", "--no-reactions", "-f", "json"]
    # --page-all occasionally returns an empty page with hasMore=true; a
    # single-page --limit is the known-good fallback (see direct_reply.py).
    variants = [
        base + ["--page-all", "--max-items", str(take)],
        base + ["--limit", str(take)],
    ]
    last_exc: Optional[Exception] = None
    for args in variants:
        try:
            data = _dws_json(args)
            rows = data.get("messages") or []
            out = [m for m in rows if isinstance(m, dict)]
            if out:
                return out
        except Exception as exc:
            last_exc = exc
    if last_exc is not None:
        raise last_exc
    return []


def _message_sender_id(m: Dict[str, Any]) -> str:
    return str(m.get("senderId") or m.get("sender_open_dingtalk_id") or "").strip()


def _is_self_message(m: Dict[str, Any], sender: str, sender_id: str) -> bool:
    sid = _message_sender_id(m)
    if sender_id and sid:
        return sid == str(sender_id)
    return bool(sender) and str(m.get("sender") or "").strip() == str(sender).strip()


def select_history_messages(rows: List[Dict[str, Any]], side: str, count: int,
                            sender: str, sender_id: str,
                            skip_message_id: str = "") -> List[Dict[str, Any]]:
    """Pick the last `count` matching messages, chronological (oldest first)."""
    chosen: List[Dict[str, Any]] = []
    for m in list(rows or []):  # dws returns newest-first
        if skip_message_id and str(m.get("messageId") or m.get("message_id") or "") \
                == str(skip_message_id):
            continue
        mine = _is_self_message(m, sender, sender_id)
        if side == "self" and not mine:
            continue
        if side == "others" and mine:
            continue
        if not str(m.get("text") or m.get("content") or "").strip():
            continue
        chosen.append(m)
        if len(chosen) >= count:
            break
    chosen.reverse()
    return chosen


def history_items(rows: List[Dict[str, Any]], side: str, count: int,
                  sender: str, sender_id: str,
                  skip_message_id: str = "") -> List[str]:
    """Format the last `count` matching messages, oldest first."""
    out: List[str] = []
    for m in select_history_messages(rows, side, count, sender, sender_id,
                                     skip_message_id):
        who = str(m.get("sender") or "").strip()
        when = str(m.get("createTime") or m.get("time") or "").strip()
        head = f"**{who}**" if who else "**消息**"
        if when:
            head += f"（{when[:19]}）"
        text = str(m.get("text") or m.get("content") or "").strip()
        out.append(f"{head}\n{text}")
    return out


def build_message(sender: str, payload: str, cap: Optional[int] = None) -> str:
    """Send the original text as-is; header only when explicitly configured."""
    cap = int(cap if cap is not None else (FWD.get("max_chars") or 2000))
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
    cmds = dict(_primary_cmd_pairs())
    send = cmds.get("auto", str(FWD.get("send_command") or CMD_SEND_DEFAULT).strip())
    try:
        return template.format(person=send, group=send,
                               sep=str(FWD.get("item_separator") or ITEM_SEPARATOR_DEFAULT))
    except Exception:
        return USAGE_DEFAULT


def _dws_cmd(args: List[str]) -> Tuple[Any, Dict[str, Any]]:
    dws = shutil.which("dws") or "dws"
    full = [dws] + list(args)
    if os.name == "nt" and str(dws).lower().endswith(".cmd"):
        # CREATE_NO_WINDOW works with shell=True; without it the detached
        # service flashes a console window on every dws call.
        return (" ".join('"' + str(a) + '"' for a in full),
                {"shell": True,
                 "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)})
    return full, {}


def _dws_json(args: List[str], timeout: int = 60) -> Dict[str, Any]:
    """Run a dws command that prints a JSON document."""
    cmd, kwargs = _dws_cmd(args)
    for attempt in (0, 1):
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", timeout=timeout, **kwargs,
        )
        if proc.returncode == 0:
            break
        # rc=5 is usually a transient dws worker/session hiccup. Retry once
        # before failing the whole forward command.
        if proc.returncode == 5 and attempt == 0:
            time.sleep(1)
            continue
        raise RuntimeError(
            f"dws failed rc={proc.returncode}: {(proc.stderr or '')[:200]}"
        )
    try:
        data = json.loads((proc.stdout or "").strip())
    except ValueError:
        raise RuntimeError(f"bad dws output: {(proc.stdout or '')[:200]}")
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"dws error: {str(data['error'])[:200]}")
    return data if isinstance(data, dict) else {}


def _unique_match(rows: List[Dict[str, Any]], target: str) -> Dict[str, Any]:
    """Require exactly one exact name match; never guess a recipient."""
    want = str(target or "").strip()
    hits = [row for row in rows
            if want and want in (str(row.get("name") or "").strip(),
                                 str(row.get("title") or "").strip(),
                                 str(row.get("nick") or "").strip())]
    if len(hits) != 1:
        names = [str(hit.get("name") or hit.get("title") or hit.get("nick") or "")
                 for hit in hits]
        raise RuntimeError(f"目标「{want}」匹配 {len(hits)} 个候选：{', '.join(names) or '无'}")
    return hits[0]


def _group_name_candidates(target: str) -> List[str]:
    """Exact name first, then '_' replaced by spaces for chat names."""
    out = [str(target or "").strip()]
    spaced = out[0].replace("_", " ").strip()
    if spaced and spaced not in out:
        out.append(spaced)
    return out


def resolve_dest_conversation(kind: str, target: str) -> str:
    """Resolve a person/group name to its openConversationId (unique match)."""
    target = str(target or "").strip()
    if not target:
        raise RuntimeError("目标不能为空")
    if kind == "group":
        hit = None
        last_error = None
        for name in _group_name_candidates(target):
            try:
                data = _dws_json(["chat", "+chat-search", "--query", name, "-f", "json"])
                rows = [m for m in (data.get("chats") or []) if isinstance(m, dict)]
                hit = _unique_match(rows, name)
                break
            except RuntimeError as exc:
                last_error = exc
                hit = None
        if hit is None:
            raise last_error or RuntimeError(f"目标「{target}」无法匹配群聊")
    else:
        data = _dws_json(["contact", "user", "search", "--query", target,
                          "-f", "json"])
        rows = [m for m in (data.get("result") or []) if isinstance(m, dict)]
        hit = _unique_match(rows, target)
        oid = str(hit.get("openDingTalkId") or "").strip()
        if not oid:
            raise RuntimeError(f"目标「{target}」缺少 openDingTalkId")
        info = _dws_json(["chat", "+conversation-info", "--open-dingtalk-id", oid,
                          "-f", "json"])
        conv = (info.get("result") or {}).get("conversationInfo") or {}
        hit = conv if isinstance(conv, dict) else {}
    cid = str(hit.get("openConversationId") or "").strip()
    if not cid:
        raise RuntimeError(f"目标「{target}」无法解析会话 ID")
    return cid


def detect_kind(target: str) -> str:
    """Auto-detect whether /发送 target is a person or a group.

    Both lookups are read-only.  If both resolve, the command is ambiguous:
    use the legacy /转发给 or /转发到 command to force the target type.
    """
    target = str(target or "").strip()
    hits: List[str] = []
    errors: List[str] = []
    for kind in ("person", "group"):
        try:
            resolve_dest_conversation(kind, target)
            hits.append(kind)
        except Exception as exc:
            errors.append(f"{kind}: {type(exc).__name__}: {exc}")
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise RuntimeError(
            f"目标「{target}」同时匹配联系人和群聊，请改用 /转发给 或 /转发到 明确目标"
        )
    raise RuntimeError(f"目标「{target}」无法识别为联系人或群聊：{'；'.join(errors)}")


def send_combine_forward(src_cid: str, msg_ids: List[str], dest_cid: str) -> Dict[str, Any]:
    """Use DingTalk's native combined-forward for existing source messages."""
    ids = [str(mid).strip() for mid in msg_ids if str(mid).strip()]
    if len(ids) < 2:
        raise RuntimeError("合并转发至少需要 2 条消息")
    args = [
        "chat", "+messages-combine-forward",
        "--src-conversation-id", str(src_cid),
        "--msg-ids", ",".join(ids),
        "--dest-conversation-id", str(dest_cid),
        "--yes", "-f", "json",
    ]
    result = _dws_json(args)
    if result.get("ok") is False or result.get("success") is False:
        raise RuntimeError(f"dws combine forward failed: {str(result)[:200]}")
    return result


def send_single_forward(src_cid: str, msg_id: str, dest_cid: str) -> Dict[str, Any]:
    """Use DingTalk's native single-message forward."""
    args = [
        "chat", "+messages-forward",
        "--src-conversation-id", str(src_cid),
        "--msg-id", str(msg_id),
        "--dest-conversation-id", str(dest_cid),
        "--yes", "-f", "json",
    ]
    result = _dws_json(args)
    if result.get("ok") is False or result.get("success") is False:
        raise RuntimeError(f"dws forward failed: {str(result)[:200]}")
    return result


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


def _send_markdown_items(sender: str, kind: str, target: str,
                         items: List[str]) -> int:
    """JoinItems into one markdown message and send it; return char count."""
    merged = MERGE_SEPARATOR.join(items)
    cap = max(int(FWD.get("max_chars") or 2000), MERGED_MIN_CHARS)
    message = build_message(sender, merged, cap=cap)
    send_forward(kind, target, message)
    return len(message)


def handle_command(sender: str, sender_id: str, event: Optional[Dict[str, Any]],
                   content: str, reply: Callable[[str], None]) -> bool:
    """Route a forward command.  Returns True when the message was consumed.

    Quoted/history messages and handwritten text are sent as separate messages:
    quoted/history first, handwritten text second.
    """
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
    if kind == "auto":
        try:
            kind = detect_kind(target)
        except Exception as exc:
            _log("WARN", f"target detection failed target={target}: "
                         f"{type(exc).__name__}: {exc}")
            reply(f"目标识别失败：{type(exc).__name__}: {exc}")
            return True
    payload = payload.strip()
    ev = event or {}
    native_ids: List[str] = []
    src_cid = ""
    primary_items: List[str] = []
    extra_items: List[str] = []
    requested = parse_count_request_with_rest(payload)
    if requested:
        side, count, rest = requested
        src_cid = str(ev.get("conversation_id") or ev.get("conversationId") or "").strip()
        try:
            rows = fetch_recent_messages(src_cid, count)
        except Exception as exc:
            _log("WARN", f"history fetch failed cid={src_cid}: {type(exc).__name__}: {exc}")
            reply(f"获取历史消息失败：{type(exc).__name__}: {exc}")
            return True
        skip_id = str(ev.get("message_id") or ev.get("messageId") or "").strip()
        selected = select_history_messages(rows, side, count, sender, sender_id, skip_id)
        if not selected:
            reply(f"没有找到可转发的{count}条历史消息")
            return True
        primary_items = history_items(rows, side, count, sender, sender_id, skip_id)
        ids = [str(m.get("messageId") or m.get("message_id") or "").strip()
               for m in selected]
        if src_cid and all(ids):
            native_ids = ids
        extra_items = split_items(rest) if rest else []
    else:
        quoted = quoted_texts(ev)
        written = split_items(payload) if payload else []
        if quoted and written:
            primary_items = quoted
            extra_items = written
        elif written:
            primary_items = written
        else:
            primary_items = quoted
    if not primary_items and not extra_items:
        reply(usage() + "\n（没有可转发的内容：请写内容、引用消息或指定条数）")
        return True

    label = "个人" if kind == "person" else "群聊"
    parts: List[str] = []
    try:
        if native_ids:
            dest_cid = resolve_dest_conversation(kind, target)
            if len(native_ids) > 1:
                send_combine_forward(src_cid, native_ids, dest_cid)
                parts.append(f"钉钉合并转发 {len(native_ids)} 条")
            else:
                send_single_forward(src_cid, native_ids[0], dest_cid)
                parts.append("钉钉转发 1 条")
            _log("INFO", f"native forwarded kind={kind} target={target} ids={len(native_ids)}")
        elif primary_items:
            chars = _send_markdown_items(sender, kind, target, primary_items)
            parts.append(f"转发 {len(primary_items)} 条（{chars} 字）")
            _log("INFO", f"forwarded kind={kind} target={target} "
                         f"stage=primary items={len(primary_items)} chars={chars}")
        if extra_items:
            chars = _send_markdown_items(sender, kind, target, extra_items)
            parts.append(f"单独发送手写内容 {len(extra_items)} 条（{chars} 字）")
            _log("INFO", f"forwarded kind={kind} target={target} "
                         f"stage=handwritten items={len(extra_items)} chars={chars}")
    except Exception as exc:
        _log("WARN", f"forward failed kind={kind} target={target}: "
                     f"{type(exc).__name__}: {exc}")
        prefix = "，".join(parts)
        reply(f"{prefix + '；' if prefix else ''}转发到{label}「{target}」失败："
              f"{type(exc).__name__}: {exc}")
        return True

    reply(f"已发送到{label}「{target}」：" + "，".join(parts))
    return True
