#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Trigger a one-shot WorkBuddy automation task through the local MCP proxy.

The bot worker process (unified_workers.py) runs in the same WorkBuddy session
environment and inherits CODEBUDDY_MCP_CONFIG, which contains the local MCP
proxy URL + short-lived auth headers.  This module uses that to call
``automation_update(mode=create)`` so a detected dev request immediately
spawns a WorkBuddy session that edits the code -- no polling automation needed.

Security:
  * No token is written to disk.  Config is read from the environment only.
  * If MCP is unavailable (worker started outside the session), the caller
    falls back to a plain owner notification.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = BASE_DIR / "wb_task_trigger.log"


def log(level: str, msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def mcp_config() -> Optional[Dict[str, Any]]:
    """Read the MCP proxy config from the inherited environment."""
    raw = os.environ.get("CODEBUDDY_MCP_CONFIG", "")
    if not raw:
        return None
    try:
        cfg = json.loads(raw)
        proxy = (cfg.get("mcpServers") or {}).get("connector-proxy") or {}
        url = str(proxy.get("url") or "")
        headers = dict(proxy.get("headers") or {})
        if not url or not headers.get("Authorization"):
            return None
        return {"url": url, "headers": headers}
    except (ValueError, AttributeError):
        return None


def rpc(mcp: Dict[str, Any], method: str, params: Dict[str, Any],
        req_id: int = 1) -> Dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
    headers = dict(mcp["headers"])
    headers["Content-Type"] = "application/json"
    headers["Accept"] = "application/json, text/event-stream"
    req = urllib.request.Request(
        mcp["url"], data=json.dumps(body).encode("utf-8"),
        headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8", "ignore")
    for line in raw.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return json.loads(raw)


def create_task(name: str, prompt: str, delay_seconds: int = 10,
                cwds: str = "D:\\Administrator\\2026-11-26-11-01-26") -> Optional[str]:
    """Create a one-shot automation task.  Returns its id, or None on failure."""
    mcp = mcp_config()
    if not mcp:
        log("WARN", "MCP config not available in environment; cannot create task")
        return None
    when = datetime.now() + timedelta(seconds=max(5, delay_seconds))
    params = {
        "mode": "create",
        "name": name,
        "prompt": prompt,
        "scheduleType": "once",
        "scheduledAt": when.isoformat(timespec="seconds"),
        "cwds": cwds,
        "status": "ACTIVE",
    }
    try:
        res = rpc(mcp, "tools/call", {"name": "automation_update", "arguments": params})
        if res.get("error"):
            raise RuntimeError(str(res["error"])[:300])
        result = res.get("result") or {}
        # MCP tool result wraps the automation payload in content[].text JSON.
        content = result.get("content") or []
        payload: Dict[str, Any] = {}
        for part in content:
            if part.get("type") == "text":
                try:
                    payload = json.loads(part.get("text") or "{}")
                except ValueError:
                    payload = {}
                break
        # The payload nests the id under "automation" on create; other modes
        # may put it at the top level.  Accept either shape.
        automation = payload.get("automation") or {}
        tid = str(
            (automation.get("id") if isinstance(automation, dict) else "")
            or payload.get("id") or result.get("id") or "")
        if not tid:
            raise RuntimeError(f"no task id in response: {str(result)[:300]}")
        log("INFO", f"created WorkBuddy task {tid} ({name}) at {when.isoformat(timespec='seconds')}")
        return tid
    except Exception as exc:
        log("ERROR", f"create task failed: {type(exc).__name__}: {exc}")
        return None


if __name__ == "__main__":
    import sys
    tid = create_task(
        name="MCP 连通性测试",
        prompt="这是一个连通性测试任务，不需要执行任何操作，直接结束。",
        delay_seconds=60,
    )
    print("task id:", tid)
    sys.exit(0 if tid else 1)
