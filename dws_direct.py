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

__all__ = ["build_cmd", "is_read_command", "resolve_entry", "READ_RE"]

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
    r"|^aisearch\s+person\b",
    re.I,
)

_ENTRY_LOCK = threading.Lock()
_ENTRY_CACHE: Dict[str, Any] = {"ts": 0.0, "key": "", "value": []}
_ENTRY_TTL = 60.0


def is_read_command(args: Sequence[Any]) -> bool:
    """True for whitelisted read-only dws subcommands."""
    head = " ".join(str(a) for a in list(args)[:3])
    return bool(READ_RE.match(head))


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

    node = str(node_override or "").strip() or shutil.which("node") or "node"
    js = str(js_override or "").strip()
    if not js:
        dws = shutil.which("dws") or ""
        if str(dws).lower().endswith((".cmd", ".bat")):
            cand = (Path(dws).resolve().parent / "node_modules"
                    / "dingtalk-workspace-cli" / "bin" / "dws.js")
            if cand.exists():
                js = str(cand)
    value = [node, js] if js and Path(js).exists() else []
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
