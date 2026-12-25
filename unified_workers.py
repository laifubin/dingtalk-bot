#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Combined worker process: feedback auto-fix + dev-request scanner + web sync.

All workers are pure polling loops (no dws event subscription), so they run as
daemon threads in ONE independent process.  Restarting the group or direct
chat services does NOT interrupt them.

Each worker keeps its own log / state / lock files:
  * feedback_auto_fix.py -> feedback_auto_fix.log, reply_feedback.jsonl
  * req_scanner.py       -> req_scanner.log, req_requests.jsonl,
                            port lock 47831 (blocks duplicate instances)
  * feedback_web_sync.py -> feedback_web_sync.log, two-way scores/statuses
  * scheduler.py -> scheduler.log, scheduler_jobs.json, scheduler_state.json
  * cua_delegate.py -> cua_delegate.log, cua_tasks.jsonl,
                       port 47834 (event-driven computer-use bridge)

Config section ``unified_workers`` controls which workers run:
  enabled            overall switch
  feedback_auto_fix  start the negative-feedback fixer
  req_scanner        start the dev-request scanner
  feedback_web_sync  two-way local/public feedback sync
  code_reload        restart group/direct on new main commits
  cua_delegate       event-driven WorkBuddy computer-use bridge
  scheduler          cron-based scheduled messages (default off)
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import zlib
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
LOG_FILE = BASE_DIR / "unified_workers.log"
RELOAD_STATE = BASE_DIR / "code_reload_state.json"
RELOAD_LOG = BASE_DIR / "code_reload.log"

if os.name == "nt":
    CREATE_FLAGS = 0x00000008 | 0x00000200   # DETACHED_PROCESS | NEW_PROCESS_GROUP
    NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
else:
    CREATE_FLAGS = 0
    NO_WINDOW_FLAGS = 0

# Files whose changes must be picked up by group/direct processes.  Worker/
# scanner files do not need a chat-service restart.
_RELOAD_SKIP = {
    "unified_workers.py", "req_scanner.py", "feedback_auto_fix.py",
    "feedback_web_sync.py",
    "wb_task_trigger.py", "hot_reload.py", "README.md",
    "config.example.json", ".gitignore",
}

_running = True


def log(level: str, msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    # Windows stdout 默认 GBK，群消息里的 emoji 会让 print 抛
    # UnicodeEncodeError；worker 不 import bot，所以在这里就地降级。
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        try:
            print(line.encode(enc, errors="backslashreplace")
                  .decode(enc, errors="replace"), flush=True)
        except Exception:
            pass
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def handle_signal(signum, frame) -> None:
    global _running
    _running = False
    log("INFO", f"shutdown requested by signal {signum}")


def load_config() -> Dict[str, Any]:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError) as exc:
        log("WARN", f"config load failed: {exc}")
        return {}


def worker_cfg() -> Dict[str, Any]:
    cfg = load_config()
    section = cfg.get("unified_workers") or {}
    return section if isinstance(section, dict) else {}


def _git(*args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(BASE_DIR)] + list(args),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            creationflags=NO_WINDOW_FLAGS,
        )
    except Exception as exc:
        log("WARN", f"git {' '.join(args)} failed: {type(exc).__name__}: {exc}")
        return ""
    if proc.returncode != 0:
        log("WARN", f"git {' '.join(args)} rc={proc.returncode}: "
                    f"{(proc.stderr or '').strip()[:200]}")
        return ""
    return proc.stdout.strip()


def _read_head() -> str:
    """Read current HEAD without spawning git.

    The 10s code-reload poll used to call ``git rev-parse HEAD`` on Windows.
    With CREATE_NO_WINDOW in a detached worker, the git shim starts returning
    rc=5 after a few dozen calls, so the watcher silently stopped tracking
    commits.  Reading .git/HEAD directly is faster and has no console side
    effect at all.
    """
    try:
        git_dir = BASE_DIR / ".git"
        raw = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if raw.startswith("ref: "):
            ref = raw[5:].strip()
            ref_file = git_dir / ref
            if ref_file.is_file():
                return ref_file.read_text(encoding="utf-8").strip()
            packed = git_dir / "packed-refs"
            if packed.is_file():
                for line in packed.read_text(encoding="utf-8").splitlines():
                    if line.endswith(" " + ref):
                        return line.split(" ", 1)[0].strip()
            return ""
        return raw
    except Exception as exc:
        log("WARN", f"read HEAD failed: {type(exc).__name__}: {exc}")
        return ""


def _git_object(oid: str):
    """Read a loose git object -> (type, content), None if missing/packed."""
    if not oid or len(oid) < 4:
        return None
    path = BASE_DIR / ".git" / "objects" / oid[:2] / oid[2:]
    try:
        raw = zlib.decompress(path.read_bytes())
    except Exception:
        return None
    nul = raw.find(b"\0")
    if nul < 0:
        return None
    kind = raw[:nul].decode("ascii", "replace").split(" ", 1)[0]
    return kind, raw[nul + 1:]


def _commit_tree(oid: str):
    obj = _git_object(oid)
    if not obj or obj[0] != "commit":
        return None
    for line in obj[1].decode("utf-8", "replace").splitlines():
        if line.startswith("tree "):
            return line[5:].strip()
    return None


def _tree_paths(tree_oid: str, prefix: str = "", out=None):
    """Flatten a tree object into {path: blob_oid}; None when unreadable."""
    obj = _git_object(tree_oid)
    if not obj or obj[0] != "tree":
        return None
    if out is None:
        out = {}
    buf, i = obj[1], 0
    while i < len(buf):
        sp = buf.find(b" ", i)
        nul = buf.find(b"\0", sp + 1)
        if sp < 0 or nul < 0 or nul + 21 > len(buf):
            return None
        mode = buf[i:sp].decode("ascii", "replace")
        name = buf[sp + 1:nul].decode("utf-8", "replace")
        oid = buf[nul + 1:nul + 21].hex()
        i = nul + 21
        path = prefix + name
        if mode.lstrip("0").startswith("4"):  # 40000 / 040000 -> subtree
            if _tree_paths(oid, path + "/", out) is None:
                return None
        else:
            out[path] = oid
    return out


def _diff_names(old: str, new: str):
    """Changed paths between two commits, or None when objects are unreadable.

    Same reason as _read_head(): a detached worker cannot reliably spawn git
    once it has been running for a while (rc=5), so resolve the commit trees
    from loose objects instead of calling `git diff`.
    """
    a = _tree_paths(_commit_tree(old) or "")
    b = _tree_paths(_commit_tree(new) or "")
    if a is None or b is None:
        return None
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


def _load_reload_state() -> Dict[str, Any]:
    try:
        obj = json.loads(RELOAD_STATE.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _save_reload_state(state: Dict[str, Any]) -> None:
    tmp = RELOAD_STATE.with_name(f"{RELOAD_STATE.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, RELOAD_STATE)


def _needs_chat_reload(files) -> bool:
    for raw in files:
        path = str(raw or "").replace("\\", "/").strip()
        if not path or path in _RELOAD_SKIP or path.startswith("test_"):
            continue
        if path.endswith(".py") or path == "config.json":
            return True
    return False


def _code_reload_loop() -> None:
    """Restart group/direct once main gets a code commit from a dev task."""
    cfg = (worker_cfg().get("code_reload") or {})
    if not isinstance(cfg, dict) or not bool(cfg.get("enabled", True)):
        log("INFO", "code reload watcher disabled")
        return
    interval = max(5, int(cfg.get("poll_seconds", 10)))
    state = _load_reload_state()
    last = str(state.get("head") or "").strip() or _read_head()
    if last and last != state.get("head"):
        state["head"] = last
        _save_reload_state(state)
    log("INFO", f"code reload watcher started poll={interval}s head={last[:8] if last else '?'}")

    diff_fail = 0
    while _running:
        for _ in range(interval):
            if not _running:
                return
            time.sleep(1)
        head = _read_head()
        if not head or head == last:
            continue
        files = _diff_names(last, head)
        if files is None:
            # Loose objects may be packed by `git gc`; fall back to git once.
            files = [x for x in _git("diff", "--name-only", f"{last}..{head}").splitlines()
                     if x.strip()] or None
        if files is None:
            diff_fail += 1
            if diff_fail < 3:
                # Keep `last` unchanged so the next poll retries instead of
                # silently swallowing this commit forever.
                continue
            log("WARN", f"diff unavailable, conservative reload {last[:8]}->{head[:8]}")
            force_reload = True
            files = []
        else:
            diff_fail = 0
            force_reload = False
        if force_reload or _needs_chat_reload(files):
            log("INFO", f"code reload triggered {last[:8]}->{head[:8]} "
                        f"files={','.join(files[:5])}")
            try:
                logf = open(RELOAD_LOG, "a", encoding="utf-8")
                subprocess.Popen(
                    [sys.executable, str(BASE_DIR / "hot_reload.py"),
                     "--do-reload", "--only", "group,direct", "--delay", "2"],
                    cwd=str(BASE_DIR), stdin=subprocess.DEVNULL,
                    stdout=logf, stderr=subprocess.STDOUT,
                    creationflags=CREATE_FLAGS, close_fds=True,
                )
                logf.close()
            except Exception as exc:
                log("WARN", f"code reload spawn failed: {type(exc).__name__}: {exc}")
        last = head
        state["head"] = last
        _save_reload_state(state)


def _run_worker(name: str, fn: Callable, get_cfg: Optional[Callable] = None) -> None:
    """Run a polling worker forever; restart it if it returns or crashes."""
    while _running:
        started = time.time()
        try:
            cfg = get_cfg() if get_cfg else None
            if cfg is not None:
                fn(cfg)
            else:
                fn()
        except Exception as exc:
            log("ERROR", f"{name} crashed: {type(exc).__name__}: {exc}")
        if not _running:
            break
        elapsed = time.time() - started
        backoff = 30 if elapsed < 5 else 2
        log("WARN", f"{name} stopped after {elapsed:.0f}s, restarting in {backoff}s")
        for _ in range(backoff):
            if not _running:
                break
            time.sleep(1)


def main() -> int:
    signal.signal(signal.SIGTERM, handle_signal)
    try:
        import hot_reload as _hr
        _hr.note_live_pid("workers")
    except Exception:
        pass
    signal.signal(signal.SIGINT, handle_signal)

    uw = worker_cfg()
    if not bool(uw.get("enabled", True)):
        log("INFO", "unified_workers disabled by config")
        return 0

    threads: list = []
    if bool(uw.get("feedback_auto_fix", True)):
        import feedback_auto_fix as faf
        threads.append(threading.Thread(
            target=_run_worker,
            args=("feedback_auto_fix", faf.daemon,
                  lambda: faf.fix_cfg(faf.load_config())),
            daemon=True, name="feedback-auto-fix"))
        log("INFO", "worker registered: feedback_auto_fix")

    if bool(uw.get("req_scanner", True)):
        import req_scanner as rscan
        threads.append(threading.Thread(
            target=_run_worker, args=("req_scanner", rscan.daemon),
            daemon=True, name="req-scanner"))
        log("INFO", "worker registered: req_scanner")

    fws_cfg = uw.get("feedback_web_sync")
    if isinstance(fws_cfg, dict):
        fws_enabled = bool(fws_cfg.get("enabled", True))
        interval = int(fws_cfg.get("interval_seconds", 120))
    else:
        fws_enabled = fws_cfg is not False
        interval = 120
    if fws_enabled:
        import feedback_web_sync as fws
        threads.append(threading.Thread(
            target=_run_worker,
            args=("feedback_web_sync", fws.daemon,
                  lambda: {"interval_seconds": interval}),
            daemon=True, name="feedback-web-sync"))
        log("INFO", f"worker registered: feedback_web_sync interval={interval}s")

    cr = uw.get("code_reload") or {}
    cr_enabled = bool(cr.get("enabled", True)) if isinstance(cr, dict) else True
    if cr_enabled:
        threads.append(threading.Thread(
            target=_code_reload_loop, daemon=True, name="code-reload"))
        log("INFO", "worker registered: code_reload")

    cd = uw.get("cua_delegate") or {}
    cd_enabled = bool(cd.get("enabled", True)) if isinstance(cd, dict) else bool(cd)
    if cd_enabled:
        import cua_delegate as cdel
        if cdel.is_enabled():
            threads.append(threading.Thread(
                target=_run_worker, args=("cua_delegate", cdel.daemon),
                daemon=True, name="cua-delegate"))
            log("INFO", "worker registered: cua_delegate (event-driven)")

    scfg = uw.get("scheduler") or {}
    scfg_enabled = bool(scfg.get("enabled", False)) if isinstance(scfg, dict) else False
    if scfg_enabled:
        import scheduler as sched
        threads.append(threading.Thread(
            target=_run_worker,
            args=("scheduler", sched.daemon, lambda: sched.load_config()),
            daemon=True, name="scheduler"))
        log("INFO", "worker registered: scheduler")

    jcg = uw.get("jenkins_cookie_guard") or {}
    jcg_enabled = bool(jcg.get("enabled", True)) if isinstance(jcg, dict) else bool(jcg)
    if jcg_enabled:
        import jenkins_cookie_guard as jcguard
        threads.append(threading.Thread(
            target=_run_worker,
            args=("jenkins_cookie_guard", jcguard.daemon,
                  lambda: jcguard.load_config()),
            daemon=True, name="jenkins-cookie-guard"))
        log("INFO", "worker registered: jenkins_cookie_guard")

    if not threads:
        log("WARN", "no worker enabled")
        return 0

    for t in threads:
        t.start()
    log("INFO", f"unified_workers started pid={os.getpid()} workers={len(threads)}")

    while _running:
        time.sleep(1)

    log("INFO", "unified_workers stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
