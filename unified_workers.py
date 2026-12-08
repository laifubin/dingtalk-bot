#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Combined worker process: feedback auto-fix + dev-request scanner.

Both workers are pure polling loops (no dws event subscription), so they run
as two daemon threads in ONE independent process.  Restarting the group or
direct chat services does NOT interrupt them -- unlike the short-lived
experiment where they were threads inside group_services.py.

Each worker keeps its own log / state / lock files, so behaviour is unchanged:
  * feedback_auto_fix.py -> feedback_auto_fix.log, reply_feedback.jsonl
  * req_scanner.py       -> req_scanner.log, req_requests.jsonl,
                            port lock 47831 (blocks duplicate instances)

Config section ``unified_workers`` controls which workers run:
  enabled            overall switch
  feedback_auto_fix  start the negative-feedback fixer
  req_scanner        start the dev-request scanner
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
LOG_FILE = BASE_DIR / "unified_workers.log"

_running = True


def log(level: str, msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    print(line, flush=True)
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
