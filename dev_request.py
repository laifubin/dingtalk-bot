#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Owner-submitted dev requests from group / private chat. (v1.2)

Flow:
    群聊/私聊 `/需求 <描述>` -> append to req_requests.jsonl -> the standalone
    req_scanner.py daemon picks it up, edits code in an isolated worktree,
    runs tests, merges locally to main (NO push), writes result back to
    req_results.jsonl -> DMs the owner.  No WorkBuddy session or automation
    is required for this loop.

Safety:
  * Only configured admins can submit (reuses feedback_patch_ctl.is_admin).
  * The chat side only writes a queue entry + ACK; it never claims the work
    is done and never touches code itself.
  * All paths resolve from __file__, so repo renames do not break it.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
REQUEST_FILE = BASE_DIR / "req_requests.jsonl"
RESULT_FILE = BASE_DIR / "req_results.jsonl"

CMD = "/需求"
VALID_STATUS = {"pending", "processing", "done", "failed", "cancelled"}


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def load_cfg() -> Dict[str, Any]:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            obj = json.load(f)
        section = obj.get("dev_request") or {}
        return section if isinstance(section, dict) else {}
    except (OSError, ValueError):
        return {}


def is_enabled() -> bool:
    return bool(load_cfg().get("enabled", True))


def is_admin(sender: str, sender_id: str) -> bool:
    try:
        import feedback_patch_ctl as fpc
        return fpc.is_admin(sender, sender_id)
    except Exception:
        return False


def _atomic_append(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not path.exists():
        return out
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    except OSError:
        pass
    return out


def notify_scanner() -> bool:
    """Tell the worker to scan now instead of waiting for its fallback poll."""
    try:
        import urllib.request
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
        rs = cfg.get("req_scanner") or {}
        port = int(rs.get("notify_port", 47833))
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/notify", data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False  # worker may be down; its fallback poll still covers it


def append_request(sender: str, conversation_id: str, text: str) -> Dict[str, Any]:
    req = {
        "id": uuid.uuid4().hex[:12],
        "ts": time.time(),
        "time": now_text(),
        "sender": str(sender or ""),
        "conversation_id": str(conversation_id or ""),
        "text": str(text or "").strip(),
        "status": "pending",
    }
    _atomic_append(REQUEST_FILE, req)
    notify_scanner()
    return req


def status_of(req_id: str) -> str:
    """Latest status for a request id, from results or the request record."""
    rid = str(req_id or "").strip()
    if not rid:
        return ""
    results = load_jsonl(RESULT_FILE)
    for r in reversed(results):
        if str(r.get("id") or "") == rid:
            return str(r.get("status") or "")
    for q in reversed(load_jsonl(REQUEST_FILE)):
        if str(q.get("id") or "") == rid:
            return str(q.get("status") or "")
    return ""


def format_ack(req: Dict[str, Any]) -> str:
    rid = str(req.get("id") or "")
    text = str(req.get("text") or "")
    return (f"已收到开发需求（单号 {rid}）：{text[:80]}\n"
            f"已记入需求队列，worker 已收到通知，会自动创建任务接单："
            f"改代码→跑测试→合并本地 main（不推送）。"
            f"可发「/需求状态 {rid}」查询进度。")


def format_status(req_id: str) -> str:
    st = status_of(req_id)
    if not st:
        return f"未找到需求单 {req_id}。"
    labels = {
        "pending": "排队中（worker 已收到通知，会自动创建任务接单）",
        "processing": "处理中（正在改代码/跑测试）",
        "done": "已完成（已合并本地 main）",
        "failed": "失败（请看结果说明）",
        "cancelled": "已取消",
    }
    results = load_jsonl(RESULT_FILE)
    detail = ""
    for r in reversed(results):
        if str(r.get("id") or "") == req_id:
            detail = str(r.get("summary") or "")[:300]
            break
    return f"需求单 {req_id}：{labels.get(st, st)}" + (f"\n{detail}" if detail else "")


def handle_command(sender: str, sender_id: str, conversation_id: str,
                   content: str, reply) -> bool:
    """Route owner dev-request commands. Returns True when consumed."""
    if not is_enabled():
        return False
    raw = str(content or "").strip()
    if not is_admin(sender, sender_id):
        return False

    if raw == CMD or raw.startswith(CMD + " ") or raw.startswith(CMD + "\t"):
        text = raw[len(CMD):].strip()
        if not text:
            reply(f"用法：{CMD} <需求描述>，例如：{CMD} 给 Jenkins 状态加上构建耗时统计")
            return True
        req = append_request(sender, conversation_id, text)
        reply(format_ack(req))
        return True

    if raw.startswith("/需求状态 ") or raw.startswith("/需求状态\t"):
        rid = raw.split(None, 1)[1].strip() if len(raw.split(None, 1)) > 1 else ""
        reply(format_status(rid))
        return True

    if raw == "/需求列表":
        pending = [q for q in load_jsonl(REQUEST_FILE)
                   if status_of(str(q.get("id") or "")) == "pending"]
        if not pending:
            reply("当前无排队中的开发需求。")
        else:
            lines = [f"排队中的开发需求（{len(pending)} 个）："]
            for q in pending[-10:]:
                lines.append(f"- {q.get('id')}｜{str(q.get('text') or '')[:60]}")
            reply("\n".join(lines))
        return True
    return False
