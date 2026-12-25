#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bypass the npm-generated dws.CMD shim for read-only CLI queries.

On Windows ``shutil.which("dws")`` resolves to
``cli-connector-packages/dws.CMD``, whose last line is::

    endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%" ".../bin/dws.js" %*

In a detached / CREATE_NO_WINDOW service that ``title`` call intermittently
exits with code 5 and swallows both stdout and stderr, so every read-only dws
query (group history, contact lookup, OA/calendar polling) randomly fails as
``dws failed rc=5: ``.  There is no standalone ``dws.exe`` CLI binary here:
the npm package's ``bin`` is ``./bin/dws.js``, invoked by ``node.exe``.
``scheduler.py::_dws_cmd`` already bypasses the shim that way; this module
makes the same path reusable and keeps write operations / event listeners on
the legacy shim so the shared event bus is untouched.

Usage::

    cmd, kwargs, used = dws_direct.build_cmd(args, scope="read")
    proc = subprocess.run(cmd, capture_output=True, text=True, **kwargs)
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

__all__ = ["build_cmd", "is_read_command", "resolve_entry", "READ_RE",
           "WRITE_DENY_RE", "is_write_command"]

# Explicit read-only whitelist.  Do NOT use a broad "anything with --query"
# rule: `oa approval approve/reject/create-instance` and `chat +send` are
# writes and must stay on the legacy path.
READ_RE = re.compile(
    r"^chat\s+\+(?:chat-messages|messages-mget|search-msg|conversation-info|"
    r"list|get|info|message-list)\b"
    r"|^contact\s+(?:user|dept|\+[\w-]*(?:search|get|list|info)[\w-]*)\b"
    r"|^user\s+(?:get|list|search|info)\b"
    r"|^dept\s+(?:get|list|search|info)\b"
    r"|^drive\s+\+(?:search|search-docs|list|get|info|docs)\b"
    r"|^sheet\s+(?:list|get|info|search|read)\b"
    r"|^calendar\s+(?:\+agenda|\+attendee-list|list|get|search|info)\b"
    r"|^oa\s+approval\s+(?:list-pending|tasks|get|list|detail|info|search)\b"
    r"|^event\s+status\b"
    r"|^aisearch\s+person\b"
    # owner 2026-12-21：通用 dws_tool 兜底路由的只读查询白名单。
    # attendance 只放查询类（+my-attendance/+check-* /+get-* /+list-* /+search-*
    # /+this-month 等），绝不把 approve/save/check-companion 等写操作放进来。
    r"|^attendance\s+\+(?:my-attendance|this-month|check-result|check-record|"
    r"get-[\w-]+|list-[\w-]+|search-[\w-]+|query-report-data|calculate-[\w-]+|"
    r"check-companion-schedules)\b"
    r"|^attendance\s+(?:record|check|approve|shift|class|rules|summary|"
    r"vacation|selfsetting)\s+(?:list|get|query|search|info|summary|"
    r"balance|leave-types|records)\b"
    r"|^contact\s+user\s+get-self\b",
    re.I,
)

# Write-operation denylist for the generic dws_tool route.  Even if a future
# whitelist regex is loosened by mistake, any command matching this is rejected
# before execution.  This is the last line of defence against LLM-generated
# mutating commands (send message / approve / create / update / delete / save).
# Unambiguous mutating verbs.  ``approve``/``reject`` are deliberately NOT
# bare-listed here: in this CLI they are also GROUP names (e.g.
# ``attendance approve leave-types`` is a read query).  Those two are handled
# by _MUTATING_AT_ACTION_POS_RE below (only when they occupy the action slot).
WRITE_DENY_RE = re.compile(
    r"(?:^|\s)\+?(?:create|create-instance|send|save|update|delete|remove|"
    r"modify|import|merge|push|rollback|revoke|approve-instance|"
    r"撤销|删除|修改|发送|同意|驳回)\b",
    re.I,
)
# approve/reject are writes only when they are the LAST action token, not the
# product group.  e.g. 'oa approval approve --id 1' -> write;
# 'attendance approve leave-types' -> read (leave-types is the action).
_MUTATING_AT_ACTION_POS_RE = re.compile(
    r"(?:^|\s)(?:approve|reject|set|add|cancel)\s+(?:--|$|instance\b|request\b)",
    re.I,
)

_ENTRY_LOCK = threading.Lock()
_ENTRY_CACHE: Dict[str, Any] = {"ts": 0.0, "key": "", "value": []}
_ENTRY_TTL = 60.0


def is_read_command(args: Sequence[Any]) -> bool:
    """True for whitelisted read-only dws subcommands."""
    head = " ".join(str(a) for a in list(args)[:3])
    return bool(READ_RE.match(head))


def is_write_command(args: Sequence[Any]) -> bool:
    """True when the command performs a mutating operation.

    ``approve``/``reject`` are group names in this CLI (attendance approve
    leave-types is a read), so they only count as writes when they sit in the
    action slot (e.g. ``approval approve --id``).  The authoritative effect
    check lives in dws_tool.validate_command via schema; this is a defence net.
    """
    head = " ".join(str(a) for a in list(args)[:4])
    if WRITE_DENY_RE.search(head):
        return True
    if _MUTATING_AT_ACTION_POS_RE.search(head):
        return True
    return False


def _discover_workbuddy_entry() -> List[str]:
    """Find node.exe + dws.js under the user's WorkBuddy binaries.

    Detached services launched by the task scheduler can inherit a minimal
    PATH without WorkBuddy's node directory, so ``shutil.which`` alone fails
    and callers fall back to the flaky ``dws.CMD`` shim (rc=5 / EOF).
    """
    if os.name != "nt":
        return []
    root = Path(os.path.expanduser("~")) / ".workbuddy" / "binaries" / "node"
    versions = root / "versions"
    node = ""
    if versions.is_dir():
        cands = sorted(
            (p / "node.exe" for p in versions.iterdir()
             if p.is_dir() and (p / "node.exe").is_file()),
            key=lambda p: p.stat().st_mtime, reverse=True,
        )
        if cands:
            node = str(cands[0])
    js = (root / "cli-connector-packages" / "node_modules"
          / "dingtalk-workspace-cli" / "bin" / "dws.js")
    return [node, str(js)] if node and js.is_file() else []


def resolve_entry(force: bool = False, node_override: str = "",
                  js_override: str = "") -> List[str]:
    """Return ``[node.exe, dws.js]`` or ``[]`` when the shim cannot be bypassed.

    Cached briefly (60s) so a busy intent path does not stat the filesystem on
    every query.  ``node_override`` / ``js_override`` allow pinning an explicit
    installation via config.
    """
    key = f"{node_override}|{js_override}"
    now = time.time()
    with _ENTRY_LOCK:
        if (not force and _ENTRY_CACHE["key"] == key
                and now - float(_ENTRY_CACHE["ts"]) < _ENTRY_TTL):
            return list(_ENTRY_CACHE["value"] or [])

    node = str(node_override or "").strip() or shutil.which("node") or ""
    js = str(js_override or "").strip()
    if not js:
        dws = shutil.which("dws") or ""
        if str(dws).lower().endswith((".cmd", ".bat")):
            cand = (Path(dws).resolve().parent / "node_modules"
                    / "dingtalk-workspace-cli" / "bin" / "dws.js")
            if cand.exists():
                js = str(cand)
    if not node or not js:
        discovered = _discover_workbuddy_entry()
        node = node or (discovered[0] if discovered else "")
        js = js or (discovered[1] if discovered else "")
    value = [node or "node", js] if js and Path(js).exists() else []
    with _ENTRY_LOCK:
        _ENTRY_CACHE.update(ts=now, key=key, value=list(value))
    return list(value)


def build_cmd(args: Sequence[Any], scope: str = "read",
              node_override: str = "", js_override: str = "",
              legacy_list: bool = False,
              legacy_kwargs: Dict[str, Any] = None
              ) -> Tuple[Any, Dict[str, Any], bool]:
    """Build ``(cmd, kwargs, used_direct)`` for ``subprocess.run``.

    scope: ``read`` (default, whitelisted read-only commands only), ``all``
    (every command), or ``off`` (never bypass the shim).
    ``legacy_list=True`` keeps the caller's original ``shell=False`` list form
    (and ``legacy_kwargs``) on the non-direct path, which matters for commands
    carrying JSON in argv (cmd.exe would eat the quotes).
    """
    full = [str(a) for a in args]
    mode = str(scope or "read").strip().lower()
    enabled = mode in ("read", "all")
    want_direct = enabled and (mode == "all" or is_read_command(full))
    entry = (resolve_entry(node_override=node_override, js_override=js_override)
             if want_direct else [])
    if entry:
        kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return entry + full, kwargs, True

    # Legacy path: .CMD shims need shell=True on Windows unless the caller
    # relies on list form to protect JSON arguments.
    dws = shutil.which("dws") or "dws"
    if legacy_list:
        return [dws] + full, dict(legacy_kwargs or {}), False
    cmd: Any = [dws] + full
    kwargs = {}
    if os.name == "nt" and str(dws).lower().endswith((".cmd", ".bat")):
        kwargs["shell"] = True
        cmd = " ".join(f'"{c}"' for c in cmd)
    return cmd, kwargs, False
