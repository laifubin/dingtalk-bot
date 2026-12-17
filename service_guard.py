# -*- coding: utf-8 -*-
"""Keep the three bot services running across WorkBuddy session switches.

Why: services are started by hot_reload.py with DETACHED_PROCESS, but the host
cleans up detached children when a conversation/session ends. That silently
kills group/direct/workers — and with them the scheduler — so scheduled jobs
"don't respond" until someone manually restarts them.

This guard is intentionally tiny and idempotent: check the PIDs recorded in
service_pids.json, restart whatever is missing via hot_reload --start --only.
Designed to be invoked frequently (Windows scheduled task, every minute); a run
with everything healthy does nothing and writes no log line.
"""
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LOG = BASE_DIR / "service_guard.log"


def log(text: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n"
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    print(line, end="")


def main() -> int:
    os.chdir(BASE_DIR)
    import hot_reload as hr

    st = hr.status()
    dead = [name for name, info in st.items() if not info.get("running")]
    if not dead:
        return 0
    log(f"dead services: {','.join(dead)} -> restarting")
    try:
        started = subprocess.run(
            [sys.executable, str(BASE_DIR / "hot_reload.py"),
             "--start", "--only", ",".join(dead)],
            cwd=str(BASE_DIR), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        log(f"restart output: {(started.stdout or '').strip()[:300]}")
    except Exception as exc:
        log(f"restart failed: {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
