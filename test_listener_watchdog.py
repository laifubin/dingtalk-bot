# -*- coding: utf-8 -*-
"""群聊监听 watchdog 回归（owner 2026-12-14）。

故障复盘：dws 长连接静默时进程不退出、也不写 stdout，旧的
``proc.stdout.readline()`` 永久阻塞，导致 LISTENER_IDLE_RESTART 空闲重启
逻辑永远走不到 —— 表现为「进程 running、日志全停、整夜不回复」。

覆盖：
  1. 静默管道下读取不阻塞，超时返回 ""；EOF 返回 None；有行正常返回；
  2. stderr 心跳存活/过期判断；
  3. 主循环与 recall 循环都不再直接用阻塞 readline；
  4. 集成：静默 listener + stderr 心跳过期 -> _listen_once 能退出（触发重建）。
"""
import io
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import group_services as gs  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:180])
    if not cond:
        fails.append(name)


class BlockingPipe:
    """Simulates a live dws stdin that never produces another line."""

    def __iter__(self):
        return self

    def __next__(self):
        threading.Event().wait()  # never returns
        raise StopIteration


class FakeProc:
    def __init__(self, pipe):
        self.stdout = pipe
        self.pid = 999999

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0


# --- 1) 非阻塞读取 -----------------------------------------------------------
lines = gs._spawn_line_reader(FakeProc(BlockingPipe()))
t0 = time.time()
vals = [gs._read_listener_line(lines, timeout=0.05) for _ in range(3)]
elapsed = time.time() - t0
check("silent pipe does not block", vals == ["", "", ""] and elapsed < 1.0,
      "elapsed=%.3f vals=%r" % (elapsed, vals))

finite = gs._spawn_line_reader(FakeProc(io.StringIO("a\nb\n")))
check("returns real lines", gs._read_listener_line(finite, timeout=0.2) == "a\n")
check("returns second line", gs._read_listener_line(finite, timeout=0.2) == "b\n")
check("EOF sentinel is None", gs._read_listener_line(finite, timeout=0.2) is None)

# --- 2) stderr 心跳 ----------------------------------------------------------
orig_path = gs.STDERR_PATH
orig_idle = gs.LISTENER_IDLE_RESTART
tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".log")
tmp.close()
try:
    gs.STDERR_PATH = tmp.name
    gs.LISTENER_IDLE_RESTART = 5
    check("fresh stderr is alive", gs._listener_stderr_alive() is True)
    old = time.time() - 60
    os.utime(tmp.name, (old, old))
    check("stale stderr is dead", gs._listener_stderr_alive() is False)
    gs.STDERR_PATH = os.path.join(tempfile.gettempdir(), "no_such_file_xyz.log")
    check("missing stderr is treated alive", gs._listener_stderr_alive() is True)
finally:
    gs.STDERR_PATH = orig_path
    gs.LISTENER_IDLE_RESTART = orig_idle
    try:
        os.unlink(tmp.name)
    except OSError:
        pass

# --- 3) 源码里不再有阻塞 readline --------------------------------------------
import ast  # noqa: E402
src = open(os.path.join(os.path.dirname(gs.__file__), "group_services.py"),
           encoding="utf-8").read()
readline_calls = [n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.Call)
                  and isinstance(n.func, ast.Attribute)
                  and n.func.attr == "readline"]
check("no blocking stdout.readline", not readline_calls,
      "calls=%d" % len(readline_calls))
check("watchdog uses stderr heartbeat", "_listener_stderr_alive()" in src)

# --- 4) 集成：静默 listener 能被 watchdog 判定为需重建 ------------------------
orig = (gs._spawn_listener, gs._listener_stderr_alive, gs.LISTENER_IDLE_RESTART,
        gs._running, gs.log, gs.g.kill_process_tree)
try:
    gs._spawn_listener = lambda: (FakeProc(BlockingPipe()), io.StringIO())
    gs._listener_stderr_alive = lambda: False
    gs.LISTENER_IDLE_RESTART = 1
    gs._running = True
    gs.log = lambda level, msg: None
    gs.g.kill_process_tree = lambda pid: None
    t0 = time.time()
    gs._listen_once({})
    elapsed = time.time() - t0
    check("idle silent listener breaks out (restartable)",
          elapsed < 8, "elapsed=%.2fs" % elapsed)
finally:
    (gs._spawn_listener, gs._listener_stderr_alive, gs.LISTENER_IDLE_RESTART,
     gs._running, gs.log, gs.g.kill_process_tree) = orig

print("---- %d failures" % len(fails))
if fails:
    print("failed:", ", ".join(fails))
    sys.exit(1)
