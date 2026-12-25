# -*- coding: utf-8 -*-
"""Keep the three bot services running across WorkBuddy session switches.

Why: services are started by hot_reload.py with DETACHED_PROCESS, but the host
cleans up detached children when a conversation/session ends. That silently
kills group/direct/workers — and with them the scheduler — so scheduled jobs
"don't respond" until someone manually restarts them.

This guard is intentionally tiny and idempotent: check the PIDs recorded in
service_pids.json, restart whatever is missing via hot_reload --start --only.
Runs as ONE long-lived --loop process (15s service check, 60s bus check),
started once at logon by the scheduled task. A healthy tick writes no log line.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LOG = BASE_DIR / "service_guard.log"
GUARD_PORT = 47839          # legacy non-Windows fallback only (see _acquire_lock)
LOOP_SECONDS = 15
BUS_REPAIR_COOLDOWN = 600   # avoid subscribeUser cooldown storms / repair self-destruction
BUS_CHECK_SECONDS = 60      # status hits an HTTP endpoint; don't poll every tick
BUS_DIR = Path.home() / ".dws" / "events" / "open" / "personal_stream"
_LOCK = None
_LAST_BUS_REPAIR = 0.0
_LAST_BUS_CHECK = 0.0
_LAST_RESTART = 0.0
_LAST_RESTART_EMPTY = False
_LOCK_NAME = "Local\\DingTalkBotServiceGuardLoop"
ERROR_ALREADY_EXISTS = 183
SYNCHRONIZE = 0x00100000


def _ensure_dws_path() -> None:
    """Make the dws .CMD shim discoverable without guard_task.bat.

    The scheduled task now launches pythonw.exe directly (no cmd.exe, hence no
    flashing console window), so the connector packages directory has to be
    added to PATH inside the process instead of by the .bat wrapper. Without
    it ``shutil.which('dws')`` / dws_direct.resolve_entry() both fail.
    """
    if os.name != "nt":
        return
    cand = Path.home() / ".workbuddy" / "binaries" / "node" / "cli-connector-packages"
    if not cand.is_dir():
        return
    p = str(cand)
    cur = os.environ.get("PATH", "")
    if p.lower() not in [x.lower() for x in cur.split(os.pathsep)]:
        os.environ["PATH"] = p + os.pathsep + cur


_ensure_dws_path()


def _win32_kernel32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    k.CreateMutexW.restype = wintypes.HANDLE
    k.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k.OpenMutexW.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return ctypes, k


def _loop_alive() -> bool:
    """True when another --loop guard already holds the named mutex."""
    if os.name != "nt":
        return False
    try:
        _ctypes, k = _win32_kernel32()
        h = k.OpenMutexW(SYNCHRONIZE, False, _LOCK_NAME)
        if h:
            k.CloseHandle(h)
            return True
    except Exception as exc:
        log(f"WARN mutex probe failed: {type(exc).__name__}: {exc}")
    return False


def log(text: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n"
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    try:
        # pythonw.exe has sys.stdout=None; never let a console print failure
        # abort the guard tick (e.g. skip bus repair).
        if sys.stdout is not None:
            print(line, end="")
    except (UnicodeEncodeError, OSError, ValueError, AttributeError):
        # Scheduled-task console is GBK; dws output may contain chars it cannot
        # encode. The log file (utf-8) already has the full line.
        pass


def _acquire_lock() -> bool:
    """Only one --loop guard may run on this machine.

    The old socket lock used SO_REUSEADDR, which on Windows allows *multiple*
    sockets to bind the same port — the lock silently never worked and one
    guard loop piled up per minute (87 processes observed). A named Win32
    mutex is process-wide and auto-released on exit, so it is the right tool.
    """
    global _LOCK
    if os.name == "nt":
        try:
            ctypes, k = _win32_kernel32()
            h = k.CreateMutexW(None, False, _LOCK_NAME)
            if not h:
                log(f"WARN CreateMutexW failed: {ctypes.get_last_error()}")
                return False
            if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
                k.CloseHandle(h)
                return False
            _LOCK = h  # keep the handle alive for this process' lifetime
            return True
        except Exception as exc:
            log(f"WARN mutex lock failed: {type(exc).__name__}: {exc}")
            return False
    # Non-Windows fallback: exclusive bind (never SO_REUSEADDR).
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind(("127.0.0.1", GUARD_PORT))
        s.listen(1)
        _LOCK = s
        return True
    except OSError:
        return False


def _guard_once() -> None:
    global _LAST_RESTART, _LAST_RESTART_EMPTY
    os.chdir(BASE_DIR)
    import hot_reload as hr

    st = hr.status()
    dead = [name for name, info in st.items() if not info.get("running")]
    if not dead:
        _LAST_RESTART_EMPTY = False
        return
    now = time.time()
    # If the restart child never produced output, spawning is blocked in this
    # environment; back off instead of flooding the log every 15 seconds.
    if _LAST_RESTART_EMPTY and now - _LAST_RESTART < 60:
        return
    _LAST_RESTART = now
    pids = ",".join(f"{n}:{st[n].get('pid')}" for n in dead)
    log(f"dead services: {','.join(dead)} ({pids}) -> restarting")
    try:
        started = subprocess.run(
            [sys.executable, str(BASE_DIR / "hot_reload.py"),
             "--start", "--only", ",".join(dead)],
            cwd=str(BASE_DIR), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (started.stdout or "").strip()
        _LAST_RESTART_EMPTY = not out
        log(f"restart rc={started.returncode} output: {out[:300]}")
        if _LAST_RESTART_EMPTY:
            log("WARN restart produced no output; backing off 60s")
    except Exception as exc:
        _LAST_RESTART_EMPTY = True
        log(f"restart failed: {type(exc).__name__}: {exc}")


def _cfg() -> dict:
    try:
        with open(BASE_DIR / "config.json", encoding="utf-8") as f:
            return json.load(f).get("service_guard") or {}
    except Exception:
        return {}


def _dws_cmd(args):
    """Resolve dws argv into ``(cmd, extra_kwargs)``.

    CreateProcess cannot execute ``dws.CMD`` directly, so a plain ``["dws", ...]``
    raises FileNotFoundError here (the guard has no shell).  dws_direct bypasses
    the shim for read-only commands and returns ``shell=True`` for the rest.
    """
    full = [str(a) for a in args]
    try:
        import dws_direct
        cmd, kwargs, _used = dws_direct.build_cmd(full)
        return cmd, kwargs
    except Exception as exc:
        log(f"dws cmd resolve failed: {type(exc).__name__}: {exc}")
    dws = shutil.which("dws") or "dws"
    cmd = [dws] + full
    if os.name == "nt" and str(dws).lower().endswith((".cmd", ".bat")):
        return " ".join(f'"{c}"' for c in cmd), {"shell": True}
    return cmd, {}


def _run(args, timeout=30):
    args = [str(a) for a in args]
    cmd, extra = (_dws_cmd(args[1:]) if args and args[0].lower() == "dws"
                  else (args, {}))
    kw = dict(
        cwd=str(BASE_DIR), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    kw.update(extra)
    return subprocess.run(cmd, **kw)


def _local_bus_state() -> str:
    """Fallback when ``dws event status`` fails (rc=5 in a detached guard).

    ``bus.meta`` carries ``bus_pid``; combined with the Win32 PID check this
    tells a live bus from an orphan lock without spawning any CLI.  Only stale
    files count as orphan, so a bus that is starting up is never disturbed.
    """
    if not BUS_DIR.exists():
        return "unknown"
    try:
        dirs = [p for p in BUS_DIR.iterdir() if p.is_dir()]
    except OSError:
        return "unknown"
    import hot_reload as hr
    now = time.time()
    for d in dirs:
        meta, lock = d / "bus.meta", d / "bus.lock"
        f = meta if meta.exists() else lock
        if not f.exists():
            continue
        pid = 0
        if meta.exists():
            try:
                pid = int((json.loads(meta.read_text(encoding="utf-8")) or {})
                          .get("bus_pid") or 0)
            except Exception:
                pid = 0
        if pid and hr.alive(pid):
            return "running"
        try:
            stale = now - f.stat().st_mtime > 30
        except OSError:
            stale = False
        if stale:
            return "orphan"
    return "not_running" if dirs else "unknown"


def bus_status() -> str:
    """Return 'running' / 'orphan' / 'not_running' / 'unknown'."""
    try:
        p = _run(["dws", "event", "status", "--format", "json"])
        if p.returncode != 0:
            log(f"bus status rc={p.returncode} out={(p.stdout or '').strip()[:200]} "
                f"-> local fallback")
            return _local_bus_state()
        data = json.loads(p.stdout or "{}")
        return str(((data.get("bus") or {}).get("entry") or {}).get("state")
                   or "unknown")
    except Exception as exc:
        log(f"bus status failed: {type(exc).__name__}: {exc} -> local fallback")
        return _local_bus_state()


def _repair_bus() -> None:
    """Clear an orphan bus entry and rebuild the bus + service listeners."""
    global _LAST_BUS_REPAIR
    now = time.time()
    cooldown = int(_cfg().get("bus_repair_cooldown_seconds") or BUS_REPAIR_COOLDOWN)
    if now - _LAST_BUS_REPAIR < cooldown:
        return
    _LAST_BUS_REPAIR = now
    log("bus orphan -> repairing")
    # 注意：这里【不能】再 `dws event stop --all`。orphan 判定本身意味着 bus
    # holder 进程已死（否则 _local_bus_state 会返回 running），stop 是多余的；
    # 且 stop 会连带停掉正在重建的 bus、杀死依赖它的 direct/group listener，
    # 造成「repair 修 bus 反而搞死服务 -> dead services 重启 -> 又 orphan」的
    # 自毁循环（见 2026-12-23 11:37/11:46/12:00 三连）。
    # 只清理 orphan 的 lock/meta 文件，让服务自己的 listener 退避重建。
    # dws event stop --all does NOT remove the local orphan lock/meta.
    for d in sorted(p for p in BUS_DIR.iterdir() if p.is_dir()) if BUS_DIR.exists() else []:
        lock, meta = d / "bus.lock", d / "bus.meta"
        if not (lock.exists() or meta.exists()):
            continue
        try:
            st = (meta if meta.exists() else lock).stat().st_mtime
            if now - st < 30:      # might be a live bus that just started
                continue
            bak = d / f"backup_guard_{datetime.now():%Y%m%d_%H%M%S}"
            bak.mkdir(exist_ok=True)
            for f in (lock, meta):
                if f.exists():
                    shutil.move(str(f), str(bak / f.name))
            log(f"moved orphan bus files in {d.name} -> {bak.name}")
        except Exception as exc:
            log(f"bus lock cleanup failed: {type(exc).__name__}: {exc}")
    # A short-lived consumer brings the shared bus up; service listeners then
    # attach to it after their restart (consume is intentionally non-blocking).
    try:
        cmd, extra = _dws_cmd(
            ["event", "consume", "user_im_message_receive_o2o_all",
             "--duration", "45s", "-f", "ndjson"])
        kw = dict(cwd=str(BASE_DIR), stdin=subprocess.DEVNULL,
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        kw.update(extra)
        subprocess.Popen(cmd, **kw)
        time.sleep(3)
    except Exception as exc:
        log(f"bus consume failed: {type(exc).__name__}: {exc}")
    # 不在这里强杀重启 direct/group：服务自己的 listener 退避机制（_listen_once
    # 的 while 循环）会在 bus 重建后自动重连，强杀重启反而会在 bus 未稳定时
    # 制造新一轮「exited immediately rc=5」。只在服务确实整体死亡时才由
    # _service_guard_once 的 dead-services 检测兜底重启。


def _bus_guard_once() -> None:
    global _LAST_BUS_CHECK
    cfg = _cfg()
    if cfg.get("bus_repair_enabled") is False:
        return
    if time.time() - _LAST_BUS_CHECK < BUS_CHECK_SECONDS:
        return
    _LAST_BUS_CHECK = time.time()
    state = bus_status()
    if state == "orphan":
        _repair_bus()
    elif state not in ("running", "unknown", "not_running"):
        log(f"bus state={state} (listeners will retry)")


def spawn_loop() -> int:
    """Start --loop outside the WorkBuddy host's Job Object (self-healing)."""
    if _loop_alive():
        log("guard loop already running; skip spawn")
        return 0
    flags = 0
    if os.name == "nt":
        breakaway = 0x01000000   # CREATE_BREAKAWAY_FROM_JOB
        try:
            p = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "--loop"],
                cwd=str(BASE_DIR), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=0x00000008 | 0x00000200 | breakaway,
                close_fds=True)
            log(f"guard loop spawned pid={p.pid} (broke away from host job)")
            return 0
        except OSError as exc:
            log(f"job breakaway not permitted ({exc}); fallback")
            flags = 0x00000008 | 0x00000200
    p = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--loop"],
        cwd=str(BASE_DIR), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=flags, close_fds=True)
    log(f"guard loop spawned pid={p.pid}")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--spawn" in argv:
        return spawn_loop()
    if "--loop" in argv:
        if not _acquire_lock():
            log("another guard loop is already running, exit")
            return 0
        log(f"service guard loop started pid={os.getpid()} "
            f"interval={LOOP_SECONDS}s lock=Win32Mutex({_LOCK_NAME})")
        while True:
            try:
                _guard_once()
                _bus_guard_once()
            except Exception as exc:
                log(f"guard tick failed: {type(exc).__name__}: {exc}")
            time.sleep(LOOP_SECONDS)
    _guard_once()
    _bus_guard_once()
    return 0


if __name__ == "__main__":
    sys.exit(main())
