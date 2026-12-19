#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Service lifecycle helper: start / stop / restart the bot daemons.

Used after a feedback patch is merged into main, so the running code is
refreshed without manual intervention.

Design notes:
  * All paths are resolved from this file, NOT from config.json's repo_path.
    Renaming the project directory therefore does not break the helper.
  * PIDs are tracked in service_pids.json.  stop only kills PIDs we own,
    never a blind `taskkill /IM python.exe`.
  * `schedule_reload()` spawns a DETACHED helper that waits a few seconds
    before restarting.  This lets the service which received the chat
    command finish sending its reply before it is stopped.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

BASE_DIR = Path(__file__).resolve().parent
PID_FILE = BASE_DIR / "service_pids.json"
RELOAD_LOG = BASE_DIR / "hot_reload.log"

# owner 2026-12-08: 巡检器 + 需求扫描合并为独立进程 unified_workers.py
# （两个 daemon 线程：feedback_auto_fix + req_scanner）。
# 群聊 / 私聊是两个 dws 监听进程，重启任一都不影响 worker 进程。
SERVICES = [
    {"name": "group", "script": "group_services.py", "args": [], "log": "group_services_stdout.log"},
    {"name": "direct", "script": "direct_reply.py", "args": [], "log": "direct_reply_stdout.log"},
    {"name": "workers", "script": "unified_workers.py", "args": [], "log": "unified_workers_stdout.log"},
]

if os.name == "nt":
    # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    CREATE_FLAGS = 0x00000008 | 0x00000200
    NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    # If the WorkBuddy host puts its children in a Job Object, DETACHED_PROCESS
    # alone is not enough: killing the job on session teardown still kills the
    # services. Try to break away when the job permits it, with a safe fallback.
    BREAKAWAY_FLAG = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB
else:
    CREATE_FLAGS = 0
    NO_WINDOW_FLAGS = 0
    BREAKAWAY_FLAG = 0


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(RELOAD_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def load_pids() -> Dict[str, int]:
    if not PID_FILE.exists():
        return {}
    try:
        with open(PID_FILE, encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(obj, dict):
        return {}
    out: Dict[str, int] = {}
    for name, pid in obj.items():
        try:
            out[str(name)] = int(pid)
        except (TypeError, ValueError):
            continue
    return out


def save_pids(pids: Dict[str, int]) -> None:
    tmp = PID_FILE.with_name(f"{PID_FILE.name}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(pids, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PID_FILE)


def live_pid_file(name: str) -> Path:
    """Service-written real PID (survives service_pids.json races)."""
    return BASE_DIR / f"{name}_live.pid"


def note_live_pid(name: str, pid: int = 0) -> None:
    """Called by a service at startup so the guard can find the live instance.

    owner 2026-12-18 15:30: a guard restart racing a manual --restart used to
    leave an orphan group listener alive (two independent subscriptions, two
    replies per message).  Advertising the real PID lets start_services()
    reuse the existing instance instead of spawning a third one.
    """
    try:
        live_pid_file(name).write_text(str(pid or os.getpid()), encoding="utf-8")
    except OSError:
        pass


def _live_pid(name: str) -> int:
    try:
        return int(live_pid_file(name).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _K32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _K32.OpenProcess.restype = ctypes.c_void_p
    _K32.GetExitCodeProcess.argtypes = [ctypes.c_void_p,
                                        ctypes.POINTER(wintypes.DWORD)]
    _K32.GetExitCodeProcess.restype = wintypes.BOOL
    _K32.CloseHandle.argtypes = [ctypes.c_void_p]
    _K32.CloseHandle.restype = wintypes.BOOL


def _win_pid_alive(pid: int) -> bool:
    """OpenProcess + GetExitCodeProcess: no child process, no console needed.

    ``tasklist /FI`` was returning empty output inside the detached service
    guard, so a healthy service looked dead every 15 seconds.  Win32 handles
    are independent of the console/session that spawned us.
    """
    STILL_ACTIVE = 259
    h = _K32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        if not _K32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        _K32.CloseHandle(h)


def alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            return _win_pid_alive(pid)
        except Exception:
            pass
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            creationflags=NO_WINDOW_FLAGS)
        return str(pid) in (proc.stdout or "")
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def kill_pid(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       creationflags=NO_WINDOW_FLAGS)
    else:
        import signal
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def _spawn_service(svc, logf):
    cmd = [sys.executable, str(BASE_DIR / svc["script"])] + list(svc["args"])
    base = dict(cwd=str(BASE_DIR), stdin=subprocess.DEVNULL,
                stdout=logf, stderr=subprocess.STDOUT, close_fds=True)
    if BREAKAWAY_FLAG:
        try:
            p = subprocess.Popen(cmd, creationflags=CREATE_FLAGS | BREAKAWAY_FLAG,
                                 **base)
            log("service detached from host job object (CREATE_BREAKAWAY_FROM_JOB)")
            return p
        except OSError as exc:
            log(f"job breakaway not permitted ({type(exc).__name__}: {exc}); "
                "falling back to plain detached process")
    return subprocess.Popen(cmd, creationflags=CREATE_FLAGS, **base)


def start_services(only=None) -> List[str]:
    pids = load_pids()
    started: List[str] = []
    wanted = set(only or []) or None
    for svc in SERVICES:
        name = svc["name"]
        if wanted is not None and name not in wanted:
            continue
        if alive(pids.get(name, 0)):
            continue
        live = _live_pid(name)
        if live and alive(live):
            pids[name] = live
            log(f"reuse existing {name} pid={live} (live pid file)")
            continue
        logf = open(BASE_DIR / svc["log"], "a", encoding="utf-8")
        proc = _spawn_service(svc, logf)
        logf.close()  # child inherited the handle
        pids[name] = proc.pid
        started.append(f"{name}:{proc.pid}")
        log(f"started {name} pid={proc.pid}")
    save_pids(pids)
    return started


def stop_services(only=None) -> List[str]:
    pids = load_pids()
    stopped: List[str] = []
    wanted = set(only or []) or None
    remaining = dict(pids)
    for name, pid in list(pids.items()):
        if wanted is not None and name not in wanted:
            continue
        remaining.pop(name, None)
        if alive(pid):
            kill_pid(pid)
            stopped.append(f"{name}:{pid}")
            log(f"stopped {name} pid={pid}")
    save_pids(remaining)
    return stopped


def status() -> Dict[str, Any]:
    pids = load_pids()
    return {
        name: {"pid": pids.get(name, 0), "running": alive(pids.get(name, 0))}
        for name in (s["name"] for s in SERVICES)
    }


def schedule_reload(delay: float = 4.0) -> bool:
    """Spawn a detached helper that restarts services after `delay` seconds."""
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()),
             "--do-reload", "--delay", str(delay)],
            cwd=str(BASE_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_FLAGS,
            close_fds=True,
        )
        log(f"reload scheduled in {delay}s")
        return True
    except Exception as exc:
        log(f"reload schedule failed: {type(exc).__name__}: {exc}")
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Bot service hot-reload helper")
    parser.add_argument("--start", action="store_true")
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--schedule", action="store_true", help="schedule a delayed reload")
    parser.add_argument("--do-reload", action="store_true", help="internal: perform reload")
    parser.add_argument("--only", default="", help="comma-separated services to reload")
    parser.add_argument("--delay", type=float, default=4.0)
    args = parser.parse_args()
    only = [x.strip() for x in args.only.split(",") if x.strip()] or None

    if args.do_reload:
        time.sleep(max(0.0, args.delay))
        log(f"hot reload begins only={args.only or 'all'}")
        stop_services(only)
        time.sleep(1.0)
        started = start_services(only)
        log(f"hot reload done started={','.join(started) if started else 'none'}")
        return 0
    if args.status:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0
    if args.schedule:
        schedule_reload(args.delay)
        return 0
    if args.stop:
        print("stopped:", ", ".join(stop_services(only)) or "none")
        return 0
    if args.start:
        print("started:", ", ".join(start_services(only)) or "none")
        return 0
    if args.restart:
        stop_services(only)
        time.sleep(1.0)
        print("started:", ", ".join(start_services(only)) or "none")
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
