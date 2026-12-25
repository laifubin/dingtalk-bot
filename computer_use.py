#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""computer-use MCP 执行引擎（群聊控制电脑能力）。

设计（owner 2026-12-21）：
    群里说「看看电脑屏幕上是什么 / 桌面上有哪些文件 / 帮我打开记事本…」时，
    由能力路由选中 computer_use，本模块通过本机已装的 WorkBuddy
    computer-use MCP 服务（workbuddy-cua.exe，stdio）执行：
      * run_js 内的 get_app_state / get_snapshot / get_next_action /
        execute_actions / open_app —— 独立桌面的观察与视觉操作；
      * run_js 内的 fs.list / fs.read / fs.write … —— 本机文件系统操作。

    重要边界：
      * GUI 观察/操作需要 Windows「独立桌面」(child session) 一次性授权；
        未授权时 MCP 返回 error_code=authorization_required，本模块原样返回，
        由 bot.py 转成群里能看懂的一次性授权指引。
      * fs.* 不依赖该授权，开箱即用（只能读写用户数据区，系统目录由运行时硬保护）。
      * MCP 会话常驻复用（进程内单例 + 串行锁）：MCP 服务端退出时会清理独立桌面
        残留（杀会话/关窗口），每次调用都新起进程会导致「打开应用→截屏」这种
        多步流程第二步永远看不到窗口，而且每次都要重新建会话（约 28s）。
        常驻后同一会话内多步连续，首次建会话后后续调用约 1s。

本模块不 import bot.py，避免循环依赖。
"""
from __future__ import annotations

import atexit
import functools
import glob
import json
import os
import queue
import re
import subprocess
import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional

try:
    import winreg  # Windows 应用发现（卸载注册表）
except ImportError:  # pragma: no cover - 非 Windows 开发机上优雅降级
    winreg = None

__all__ = [
    "available", "runtime_root", "cua_exe", "call_tool", "run_js", "reset_session",
    "permission_status", "setup_permission", "apply_permission", "reset_js",
    "list_sessions", "observe_screen", "run_gui_task",
    "open_app", "fs_list", "fs_read", "fs_write", "fs_mkdir", "fs_move",
    "fs_copy", "fs_delete", "resolve_path", "snapshot_dir",
    "enum_main_windows", "main_app_running", "bring_main_window", "grab_main_screen",
    "discover_app_names", "match_app_name", "click_main_point", "get_main_window_rect",
    "is_main_window_foreground",
]

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SNAPSHOT_DIR = os.path.join(_BASE_DIR, "_cu_snapshots")
SCREENSHOT_TTL = 24 * 3600  # 截图 24 小时后清理

# 本地自研电脑操作执行器硬开关（默认关闭，统一走 WorkBuddy 代操作）。
# 与 bot._cu_local_enabled() 同源，但放在执行引擎最底层，任何绕过上层
# 分流的调用也无法触发本地 MCP/Win32 键鼠与截图动作。
_LOCAL_DISABLED_RESULT = {
    "ok": False,
    "error_code": "local_execution_disabled",
    "message": "本地自研电脑操作已关闭，统一由 WorkBuddy 代操作",
}


def local_execution_enabled() -> bool:
    try:
        with open(os.path.join(_BASE_DIR, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        return bool((cfg.get("computer_use") or {}).get("local_execution_enabled", False))
    except Exception:
        return False


def _local_exec_guard(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if not local_execution_enabled():
            return dict(_LOCAL_DISABLED_RESULT)
        return fn(*args, **kwargs)
    return wrapper

_LOCK = threading.Lock()
_HOME = os.path.expanduser("~")

# 中文别名 -> 用户目录下的真实文件夹（空串=主目录本身）
_PATH_ALIASES = {
    "桌面": "Desktop", "desktop": "Desktop",
    "下载": "Downloads", "downloads": "Downloads",
    "文档": "Documents", "documents": "Documents", "我的文档": "Documents",
    "主目录": "", "家目录": "", "home": "",
}


# --------------------------------------------------------------------------
# 运行时定位
# --------------------------------------------------------------------------
def _version_key(name: str):
    parts = []
    for piece in str(name or "").split("."):
        try:
            parts.append(int(piece))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def runtime_root() -> Optional[str]:
    """找到 computer-use 插件根目录（含 bin/workbuddy-cua.exe）。"""
    for env_key in ("BOT_CUA_ROOT", "WORKBUDDY_COMPUTER_USE_ROOT"):
        root = str(os.environ.get(env_key) or "").strip()
        if root and os.path.isfile(os.path.join(root, "bin", "workbuddy-cua.exe")):
            return root
    base = os.path.join(_HOME, ".workbuddy", "plugins", "cache",
                        "workbuddy-computer-use", "computer-use")
    if not os.path.isdir(base):
        return None
    versions = []
    for name in os.listdir(base):
        exe = os.path.join(base, name, "bin", "workbuddy-cua.exe")
        if os.path.isfile(exe):
            versions.append((_version_key(name), name))
    if not versions:
        return None
    versions.sort()
    return os.path.join(base, versions[-1][1])


def cua_exe() -> Optional[str]:
    root = runtime_root()
    if not root:
        return None
    exe = os.path.join(root, "bin", "workbuddy-cua.exe")
    return exe if os.path.isfile(exe) else None


def available() -> bool:
    return bool(cua_exe())


def _workbuddy_bin_dirs(root: str):
    """Extra PATH dirs needed by workbuddy-cua.exe in detached services.

    Detached services inherit a minimal PATH (C:\\Windows\\System32 only).
    ``workbuddy-cua.exe`` links DLLs shipped with WorkBuddy's managed Python
    runtime (e.g. python3xx.dll), so without those dirs on PATH it exits
    immediately with 0xC0000135 (STATUS_DLL_NOT_FOUND / rc=3221225781).
    """
    out = [os.path.join(root, "bin")]
    home = os.path.expanduser("~")
    binaries = os.path.join(home, ".workbuddy", "binaries")
    for group in ("python", "node"):
        versions = os.path.join(binaries, group, "versions")
        if os.path.isdir(versions):
            out.append(versions)
            try:
                for name in sorted(os.listdir(versions), reverse=True):
                    cand = os.path.join(versions, name)
                    if os.path.isdir(cand):
                        out.append(cand)
            except OSError:
                pass
    return [d for d in out if os.path.isdir(d)]


def _server_env(root: str) -> Dict[str, str]:
    env = dict(os.environ)
    extra = _workbuddy_bin_dirs(root)
    if extra:
        old = str(env.get("PATH") or "")
        env["PATH"] = old + (os.pathsep if old else "") + os.pathsep.join(extra)
    env.update({
        "CODEBUDDY_PLUGIN_ROOT": root,
        "TOOL_MODE": "YOUTU_CUA_MAC_CODE",
        "YOUTU_CUA_ENABLE_CDP": "0",
        "WORKBUDDY_COMPUTER_USE_ROOT": root,
        "WORKBUDDY_COMPUTER_USE_TRAJECTORY_DUMP": "0",
        "RUST_LOG": "warn",
        "WORKBUDDY_COMPUTER_USE_EXECUTION_MODE": "foreground",
        "CHILD_SESSION_ENABLE": "1",
    })
    return env


def _js_str(value) -> str:
    """JSON 字符串字面量（保留中文，可直接嵌进 JS 源码）。"""
    return json.dumps(str(value if value is not None else ""), ensure_ascii=False)


# --------------------------------------------------------------------------
# MCP stdio 调用（纯标准库实现：按行分隔 JSON-RPC 2.0，不依赖 mcp/anyio/asyncio）
# --------------------------------------------------------------------------
# owner 2026-12-21 22:55：线上群聊真实报错
#   「列目录没成功（C:/Users/Administrator/Desktop）：ExceptionGroup: unhandled
#    errors in a TaskGroup (1 sub-exception)」
# 根因是 mcp SDK 的 stdio_client 用 anyio TaskGroup 管生命周期，在机器人服务进程
# （pythonw + 线程池 + 重定向 stdout）里子异常被 ExceptionGroup 吞掉、看不到真正原因。
# 改为直接用 subprocess + 管道读写 JSON-RPC：不依赖事件循环，任何线程/服务上下文
# 都能跑，出错时能直接带出子进程退出码与 stderr 尾部，定位问题不再靠猜。
class _StdioSession:
    """一次性 MCP stdio 会话：initialize -> tools/call -> close。"""

    def __init__(self, exe: str, env: Dict[str, str]):
        kwargs: Dict[str, Any] = dict(
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env,
        )
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen([exe], **kwargs)
        self._lines: "queue.Queue[Optional[bytes]]" = queue.Queue()
        self._stderr_tail: "deque[str]" = deque(maxlen=30)
        self._next_id = 0
        self._lock = threading.Lock()
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    def _pump_stdout(self) -> None:
        try:
            for line in iter(self.proc.stdout.readline, b""):
                self._lines.put(line)
        except Exception:
            pass
        finally:
            self._lines.put(None)

    def _pump_stderr(self) -> None:
        try:
            for line in iter(self.proc.stderr.readline, b""):
                text = line.decode("utf-8", "replace").strip()
                if text:
                    self._stderr_tail.append(text)
        except Exception:
            pass

    def _stderr_text(self) -> str:
        return " | ".join(list(self._stderr_tail)[-3:])

    def _send(self, msg: Dict[str, Any]) -> None:
        if self.proc.poll() is not None:
            raise RuntimeError("MCP server exited early rc=%s: %s" % (
                self.proc.returncode, self._stderr_text()))
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
        except OSError as exc:
            raise RuntimeError("write to MCP server failed: %s; stderr=%s" % (
                exc, self._stderr_text()))

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def request(self, method: str, params: Optional[Dict[str, Any]],
                timeout: float) -> Dict[str, Any]:
        with self._lock:
            self._next_id += 1
            rid = self._next_id
            self._send({"jsonrpc": "2.0", "id": rid, "method": method,
                        "params": params or {}})
            deadline = time.time() + max(1.0, float(timeout))
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise TimeoutError("MCP %s timed out after %.0fs; stderr=%s" % (
                        method, timeout, self._stderr_text()))
                try:
                    raw = self._lines.get(timeout=remaining)
                except queue.Empty:
                    raise TimeoutError("MCP %s timed out after %.0fs; stderr=%s" % (
                        method, timeout, self._stderr_text()))
                if raw is None:
                    # stdout EOF 常早于进程退出码可见；短暂等待以拿到真实 rc。
                    try:
                        self.proc.wait(timeout=0.3)
                    except Exception:
                        pass
                    raise RuntimeError("MCP server closed stdout (rc=%s): %s" % (
                        self.proc.poll(), self._stderr_text()))
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue  # 服务端打到 stdout 的噪声行忽略
                if not isinstance(obj, dict) or obj.get("id") != rid:
                    continue  # 通知或其它消息
                if "error" in obj:
                    err = obj.get("error") or {}
                    raise RuntimeError("MCP error %s: %s" % (
                        (err.get("code") if isinstance(err, dict) else None),
                        str(err.get("message") if isinstance(err, dict) else err)[:200]))
                return obj.get("result") or {}

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=1.5)
        except Exception:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=1.0)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass


def _extract_mcp_result(result: Any) -> Dict[str, Any]:
    result = result if isinstance(result, dict) else {}
    texts = []
    for item in (result.get("content") or []):
        if isinstance(item, dict):
            text = item.get("text")
            if text:
                texts.append(str(text))
    raw = "\n".join(texts).strip()
    is_error = bool(result.get("isError") or result.get("is_error"))

    def _with_advisor(obj: Dict[str, Any]) -> Dict[str, Any]:
        # 视觉子代理把步骤/结论放在 run_js 响应顶层，不在 cell 返回值里。
        for key in ("advisor", "advisor_tasks"):
            if key in result and key not in obj:
                obj[key] = result[key]
        return obj

    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                if is_error and "ok" not in obj:
                    obj["ok"] = False
                return _with_advisor(obj)
            return _with_advisor({"ok": not is_error, "value": obj})
        except ValueError:
            return _with_advisor({"ok": not is_error, "text": raw})
    return _with_advisor({"ok": not is_error, "value": None})


_PERSIST: Dict[str, Any] = {"session": None, "lock": threading.Lock()}


def _get_session(root: str) -> "_StdioSession":
    """常驻 MCP 会话（进程内单例）：initialize 一次，之后复用。"""
    with _PERSIST["lock"]:
        session = _PERSIST.get("session")
        if session is not None:
            proc = getattr(session, "proc", None)
            if proc is not None and proc.poll() is None:
                return session
            _PERSIST["session"] = None
        exe = os.path.join(root, "bin", "workbuddy-cua.exe")
        session = _StdioSession(exe, _server_env(root))
        try:
            session.request("initialize", {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "dingtalk-bot", "version": "1.0"},
            }, timeout=15.0)
            session.notify("notifications/initialized")
        except Exception:
            try:
                session.close()
            except Exception:
                pass
            raise
        _PERSIST["session"] = session
        return session


def reset_session() -> None:
    """关闭并丢弃常驻会话（出错重连 / 退出清理用）。"""
    with _PERSIST["lock"]:
        session = _PERSIST.get("session")
        _PERSIST["session"] = None
    if session is not None:
        try:
            session.close()
        except Exception:
            pass


atexit.register(reset_session)


@_local_exec_guard
def _call_mcp_tool(name: str, arguments: Optional[Dict[str, Any]] = None,
                   timeout: float = 60.0) -> Dict[str, Any]:
    """调用 computer-use MCP 工具（复用常驻会话），返回解析后的字典。"""
    root = runtime_root()
    if not root:
        return {"ok": False, "error_code": "runtime_missing",
                "message": "未找到 computer-use 运行时（workbuddy-cua.exe）"}
    timeout = max(5.0, float(timeout or 60.0))
    result: Any = None
    with _LOCK:
        for attempt in range(2):
            session = None
            try:
                session = _get_session(root)
                result = session.request("tools/call", {
                    "name": str(name), "arguments": arguments or {},
                }, timeout=timeout)
                return _extract_mcp_result(result)
            except Exception as exc:
                # stdout 偶发提前关闭（rc=None）时自动重连一次，避免整条指令失败。
                tail = ""
                if attempt == 0 and "closed stdout" in str(exc) and session is not None:
                    stderr = session._stderr_text()
                    if stderr:
                        tail = " | stderr=" + stderr
                reset_session()
                if attempt == 0 and "closed stdout" in str(exc):
                    continue
                return {"ok": False, "error_code": "mcp_error",
                        "message": "%s: %s%s" % (type(exc).__name__, str(exc)[:300], tail)}
    return {"ok": False, "error_code": "mcp_error", "message": "MCP retry exhausted"}


def call_tool(name: str, arguments: Optional[Dict[str, Any]] = None,
              timeout: float = 60.0) -> Dict[str, Any]:
    return _call_mcp_tool(name, arguments, timeout)


def setup_permission(timeout: float = 110.0) -> Dict[str, Any]:
    """等待用户在官方授权卡片里完成 Windows 独立桌面授权。"""
    return _call_mcp_tool("gui_setup_permission", {}, timeout=timeout)


def apply_permission(timeout: float = 30.0) -> Dict[str, Any]:
    """授权卡片完成后重探一次授权状态。"""
    return _call_mcp_tool("gui_apply_permission", {}, timeout=timeout)


def reset_js() -> Dict[str, Any]:
    """清空 JS cell 变量/句柄，下次 run_js 会重新附带 api_doc。"""
    return _call_mcp_tool("js_reset", {}, timeout=20.0)


def run_js(code: str, timeout_ms: int = 30000) -> Dict[str, Any]:
    """在 computer-use 的 QuickJS cell 里跑一段代码，返回 {ok,value,...}。"""
    timeout_ms = max(1000, min(int(timeout_ms or 30000), 120000))
    res = call_tool("run_js", {"code": str(code or ""), "timeout_ms": timeout_ms},
                    timeout=timeout_ms / 1000.0 + 20.0)
    if isinstance(res, dict):
        res = dict(res)
        res.pop("api_doc", None)
    return res


def _cell_error(res: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": False,
            "error_code": res.get("error_code") or "run_js_failed",
            "message": res.get("error") or res.get("message") or "run_js failed"}


def permission_status() -> Dict[str, Any]:
    """查询 Windows 独立桌面的授权/就绪状态。"""
    res = call_tool("gui_permission_status", {}, timeout=30.0)
    val = res.get("value")
    if isinstance(val, list) and val and isinstance(val[0], str):
        val = val[0]
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except Exception:
            pass
    if isinstance(val, dict):
        return val
    return res


def list_sessions() -> Dict[str, Any]:
    """查询独立桌面槽位列表。"""
    res = run_js("return await list_sessions();", timeout_ms=20000)
    if res.get("ok") is False:
        return _cell_error(res)
    val = res.get("value")
    return val if isinstance(val, dict) else {"ok": False, "error_code": "unexpected_result"}


# --------------------------------------------------------------------------
# 观察 / 视觉操作
# --------------------------------------------------------------------------
def snapshot_dir() -> str:
    os.makedirs(SNAPSHOT_DIR, exist_ok=True)
    return SNAPSHOT_DIR


def _cleanup_snapshots() -> None:
    try:
        cutoff = time.time() - SCREENSHOT_TTL
        for name in os.listdir(SNAPSHOT_DIR):
            fp = os.path.join(SNAPSHOT_DIR, name)
            if os.path.isfile(fp) and os.path.getmtime(fp) < cutoff:
                os.remove(fp)
    except OSError:
        pass


def _new_snapshot_path() -> str:
    d = snapshot_dir()
    _cleanup_snapshots()
    name = "screen_%s_%03d.png" % (
        time.strftime("%Y%m%d_%H%M%S"), int(time.time() * 1000) % 1000)
    return os.path.join(d, name).replace("\\", "/")


def observe_screen(path: Optional[str] = None,
                   timeout_ms: int = 45000) -> Dict[str, Any]:
    """观察独立桌面当前画面并存成 PNG。

    返回 {ok, path, width, height, session_id, ...}；
    未授权时 {ok: False, error_code: "authorization_required", message: ...}。
    """
    p = str(path or _new_snapshot_path()).replace("\\", "/")
    try:
        os.makedirs(os.path.dirname(p) or SNAPSHOT_DIR, exist_ok=True)
    except OSError:
        pass
    js = (
        "const ss = await list_sessions();\n"
        "const list = (ss && ss.sessions) ? ss.sessions : [];\n"
        "const sid = list.length ? list[0].session_id : null;\n"
        "const target = sid ? {session_id: sid} : {};\n"
        "const st = await get_app_state(target);\n"
        "if (!st || st.error_code || st.ok === false) {\n"
        "  return {ok: false, error_code: (st && st.error_code) || 'app_state_failed',"
        "    message: (st && (st.error || st.message)) || 'get_app_state failed'};\n"
        "}\n"
        "const snap = await get_snapshot({snapshot_ref: st.snapshot_ref, path: "
        + _js_str(p) + "});\n"
        "if (!snap || snap.error_code || snap.ok === false) {\n"
        "  return {ok: false, error_code: (snap && snap.error_code) || 'snapshot_failed',"
        "    message: (snap && (snap.error || snap.message)) || 'get_snapshot failed'};\n"
        "}\n"
        "return {ok: true, session_id: sid, width: st.width, height: st.height,"
        "  ax_available: st.ax_available, snapshot_ref: st.snapshot_ref,"
        "  path: snap.path || " + _js_str(p) + ", bytes: snap.bytes || 0};\n"
    )
    res = run_js(js, timeout_ms=timeout_ms)
    if res.get("ok") is False:
        err = _cell_error(res)
        err["path"] = p
        return err
    val = res.get("value")
    if isinstance(val, dict):
        val.setdefault("path", p)
        return val
    return {"ok": False, "error_code": "unexpected_result",
            "message": "run_js returned no value", "path": p}


def _gui_batch_js(instruction, tid, steps, wait_ms, first, sid):
    """构造一批 GUI 观察→决策→执行循环；batch_limit 后用原 task_id 续跑。"""
    decision = (
        "await get_next_action(task, state.snapshot_ref)"
        if first else
        "await get_next_action({task_id: " + _js_str(tid) + ", session_id: sid},"
        " state.snapshot_ref)"
    )
    wait_line = "  await wait(%d);\n" % int(wait_ms) if int(wait_ms) > 0 else ""
    return (
        "const ss = await list_sessions();\n"
        "const list = (ss && ss.sessions) ? ss.sessions : [];\n"
        "const sid = " + json.dumps(sid, ensure_ascii=False) + " || (list.length ? list[0].session_id : null);\n"
        "const target = sid ? {session_id: sid} : {};\n"
        "const task = Object.assign({}, target, {task_id: " + _js_str(tid) + ","
        " instruction: " + _js_str(instruction) + "});\n"
        "for (let i = 0; i < " + str(steps) + "; i++) {\n"
        "  const state = await get_app_state(target);\n"
        "  if (!state || state.error_code || state.ok === false) {\n"
        "    return {ok: false, status: 'error',"
        "      error_code: (state && state.error_code) || 'app_state_failed',"
        "      message: (state && (state.error || state.message)) || 'get_app_state failed',"
        "      session_id: sid, task_id: " + _js_str(tid) + "};\n"
        "  }\n"
        "  const actions = " + decision + ";\n"
        "  if (!actions || actions.status !== 'running') {\n"
        "    return {ok: true, status: (actions && actions.status) || 'done',"
        "      result: (actions && actions.result) || '', session_id: sid,"
        "      task_id: " + _js_str(tid) + ", steps_done: i};\n"
        "  }\n"
        "  await execute_actions(actions);\n"
        + wait_line +
        "}\n"
        "return {ok: true, status: 'batch_limit', result: '', session_id: sid,"
        " task_id: " + _js_str(tid) + ", steps_done: " + str(steps) + "};\n"
    )


def run_gui_task(instruction: str, max_steps: int = 5,
                 task_id: Optional[str] = None,
                 session_id: Optional[str] = None,
                 timeout_ms: int = 110000,
                 max_rounds: int = 3,
                 wait_ms: int = 0,
                 allow_permission_setup: bool = True) -> Dict[str, Any]:
    """把自然语言指令交给视觉子代理，多批续跑直到任务完成或到达上限。

    每批在单个 run_js cell 内完成「观察→决策→执行→再观察」；
    batch_limit 后用同一个 task_id 续跑，累计最多 500 次决策（运行时上限）。
    返回 {ok, status, result, error_code, message, task_id, rounds, total_steps, advisor}。
    """
    tid = str(task_id or ("dt-%d" % int(time.time() * 1000)))
    try:
        steps = max(1, min(int(max_steps or 5), 30))
    except (TypeError, ValueError):
        steps = 5
    try:
        rounds = max(1, min(int(max_rounds or 1), 12))
    except (TypeError, ValueError):
        rounds = 1
    try:
        wait_ms = max(0, min(int(wait_ms or 0), 15000))
    except (TypeError, ValueError):
        wait_ms = 0
    try:
        budget_ms = max(5000, int(timeout_ms or 110000))
    except (TypeError, ValueError):
        budget_ms = 110000
    started = time.time()
    sid = session_id
    total_steps = 0
    permission_retried = False

    for round_no in range(rounds):
        if total_steps >= 500:
            break
        remaining = int(budget_ms - (time.time() - started) * 1000)
        if remaining <= 1000:
            break
        js = _gui_batch_js(instruction, tid, steps, wait_ms,
                           first=(round_no == 0), sid=sid)
        res = run_js(js, timeout_ms=max(5000, min(120000, remaining)))
        val = res.get("value") if isinstance(res.get("value"), dict) else None
        if res.get("ok") is False:
            err = _cell_error(res)
            err["status"] = "error"
            val = err
        if val is None:
            return {"ok": False, "status": "error", "error_code": "unexpected_result",
                    "message": "run_js returned no value", "task_id": tid,
                    "rounds": round_no + 1, "total_steps": total_steps}
        val = dict(val)
        val.setdefault("task_id", tid)
        val["rounds"] = round_no + 1
        val["total_steps"] = total_steps
        for key in ("advisor", "advisor_tasks"):
            if key in res:
                val[key] = res[key]
        code = str(val.get("error_code") or "")
        if code in ("authorization_required", "credential_required") and allow_permission_setup:
            if not permission_retried:
                permission_retried = True
                setup = setup_permission(timeout=max(30.0, budget_ms / 1000.0 + 10.0))
                if setup.get("all_granted"):
                    apply_permission()
                    continue
                val["waiting"] = bool(setup.get("waiting"))
                if setup.get("waiting"):
                    val["message"] = "授权卡片已弹出，请在主机上完成后重试"
                if setup.get("reboot_required"):
                    val["error_code"] = "reboot_required"
            return val
        if val.get("ok") and val.get("status") == "batch_limit" and round_no + 1 < rounds:
            sid = val.get("session_id") or sid
            total_steps += int(val.get("steps_done") or steps)
            continue
        return val
    return {"ok": False, "status": "batch_limit",
            "message": "到达步数或时间上限，任务未完成", "task_id": tid,
            "rounds": rounds, "total_steps": total_steps}


def open_app(app: str, timeout_ms: int = 40000) -> Dict[str, Any]:
    """在独立桌面启动应用（如 Notepad / Chrome）。"""
    js = "return await open_app({app: %s});" % _js_str(app)
    res = run_js(js, timeout_ms=timeout_ms)
    if res.get("ok") is False:
        return _cell_error(res)
    val = res.get("value")
    if isinstance(val, dict):
        return val
    return {"ok": bool(val), "value": val}


# --------------------------------------------------------------------------
# 本机文件系统（fs.* 工具层）
# --------------------------------------------------------------------------
def _fs_call(expr: str, timeout_ms: int = 20000) -> Dict[str, Any]:
    res = run_js("return await %s;" % expr, timeout_ms=timeout_ms)
    if res.get("ok") is False:
        return _cell_error(res)
    val = res.get("value")
    if isinstance(val, dict):
        return val
    return {"ok": False, "error_code": "unexpected_result", "message": "no value"}


def _s(path: str) -> str:
    return str(path or "").replace("\\", "/")


def _rp(path: str) -> str:
    """fs 调用前统一把别名/相对路径补全，避免直接拿「桌面」当路径。"""
    raw = _s(path)
    return _s(resolve_path(raw)) if raw else ""


def fs_list(path: str, limit: int = 100) -> Dict[str, Any]:
    try:
        n = max(1, min(int(limit or 100), 500))
    except (TypeError, ValueError):
        n = 100
    return _fs_call("fs.list(%s, {limit: %d})" % (_js_str(_rp(path)), n))


def fs_read(path: str, max_bytes: int = 8192) -> Dict[str, Any]:
    try:
        n = max(256, min(int(max_bytes or 8192), 1024 * 1024))
    except (TypeError, ValueError):
        n = 8192
    return _fs_call("fs.read(%s, {max_bytes: %d})" % (_js_str(_rp(path)), n))


def fs_write(path: str, content: str) -> Dict[str, Any]:
    return _fs_call("fs.write(%s, %s)" % (_js_str(_rp(path)), _js_str(content)))


def fs_mkdir(path: str) -> Dict[str, Any]:
    return _fs_call("fs.mkdir(%s)" % _js_str(_rp(path)))


def fs_move(src: str, dst: str, overwrite: bool = False) -> Dict[str, Any]:
    return _fs_call("fs.move(%s, %s, {overwrite: %s})" % (
        _js_str(_rp(src)), _js_str(_rp(dst)), "true" if overwrite else "false"))


def fs_copy(src: str, dst: str, overwrite: bool = False) -> Dict[str, Any]:
    return _fs_call("fs.copy(%s, %s, {overwrite: %s})" % (
        _js_str(_rp(src)), _js_str(_rp(dst)), "true" if overwrite else "false"))


def fs_delete(path: str) -> Dict[str, Any]:
    return _fs_call("fs.delete(%s)" % _js_str(_rp(path)))


def resolve_path(path: str = "", default: str = "") -> str:
    """把「桌面/下载/文档/~」等别名或相对路径解析成本机绝对路径。

    支持别名带子路径：``桌面/a.txt``、``~/桌面/a.txt``、``下载/report.pdf``。
    """
    raw = str(path or "").strip().strip('"').strip("'")
    if not raw:
        raw = str(default or "").strip()
    if not raw:
        return ""
    home = _HOME.replace("\\", "/").rstrip("/")

    def _alias_path(head: str, rest: str) -> Optional[str]:
        for alias, target in _PATH_ALIASES.items():
            if head.lower() == alias.lower():
                base = os.path.join(home, target) if target else home
                return os.path.join(base, rest) if rest else base
        return None

    tilde = raw.startswith("~")
    if tilde:
        tail = raw[1:].lstrip("\\/")
        parts = re.split(r"[\\/]+", tail, maxsplit=1)
        mapped = _alias_path(parts[0], parts[1] if len(parts) > 1 else "")
        raw = mapped if mapped is not None else os.path.expanduser(raw)
    else:
        parts = re.split(r"[\\/]+", raw, maxsplit=1)
        mapped = _alias_path(parts[0], parts[1] if len(parts) > 1 else "")
        if mapped is not None:
            raw = mapped
        elif not os.path.isabs(raw):
            raw = os.path.join(home, raw)
    out = raw.replace("\\", "/")
    # 折叠重复斜杠（D://x -> D:/x），保 UNC 前缀 //server/share
    if out.startswith("//"):
        out = "//" + re.sub(r"/{2,}", "/", out[2:])
    elif re.match(r"^[A-Za-z]:", out):
        out = out[0] + ":" + re.sub(r"/{2,}", "/", out[2:])
    else:
        out = re.sub(r"/{2,}", "/", out)
    return out


# --------------------------------------------------------------------------
# 主桌面（用户当前交互桌面）辅助（owner 2026-12-22）：
#   MCP 的 run_js 只能操作独立桌面；但单实例 Electron 应用（CodeBuddy CN 等）
#   已在主桌面运行时，在独立桌面 open_app 会被单实例握手转交回主桌面实例。
#   这里提供检测 / 截主屏 / 置前窗口的纯标准库实现，供答案层先做二次确认。
# --------------------------------------------------------------------------
def enum_main_windows() -> List[Dict[str, Any]]:
    """枚举当前（用户）桌面上的可见顶层窗口。"""
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return []
    user32 = ctypes.windll.user32
    try:
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsIconic.argtypes = [wintypes.HWND]
    except Exception:
        pass
    rows: List[Dict[str, Any]] = []

    def _cb(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 2)
            user32.GetWindowTextW(hwnd, buf, n + 2)
            title = buf.value.strip()
            if not title:
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            rows.append({
                "hwnd": int(hwnd or 0),
                "pid": int(pid.value),
                "title": title,
                "minimized": bool(user32.IsIconic(hwnd)),
            })
        except Exception:
            pass
        return True

    try:
        cb = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(_cb)
        user32.EnumWindows(cb, 0)
    except Exception:
        return []
    return rows


def _process_exe(pid: int) -> str:
    if os.name != "nt" or not pid:
        return ""
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return ""
    k32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    try:
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    except Exception:
        return ""
    if not h:
        return ""
    try:
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    except Exception:
        return ""
    finally:
        try:
            k32.CloseHandle(h)
        except Exception:
            pass


def _is_electron_app(exe: str) -> bool:
    """按安装目录特征判断是否 Electron 应用（resources/app 或 app.asar）。"""
    exe = str(exe or "")
    if not exe:
        return False
    base = os.path.dirname(exe)
    for rel in ("resources/app.asar", "resources/app", "app.asar"):
        try:
            if os.path.exists(os.path.join(base, rel)):
                return True
        except OSError:
            continue
    return False


def main_app_running(app: str) -> Dict[str, Any]:
    """检查 app 是否已在（用户）主桌面打开，以及是否 Electron 应用。

    返回 {ok, running, electron, exe, pid, windows:[{hwnd,pid,title,minimized}]}。
    """
    name = str(app or "").strip().strip('"').strip("'")
    if not name or os.name != "nt":
        return {"ok": False, "running": False, "electron": False, "windows": []}
    key = os.path.splitext(os.path.basename(name.replace("\\", "/")))[0].lower().strip()
    if not key:
        return {"ok": False, "running": False, "electron": False, "windows": []}
    windows = enum_main_windows()
    hits: Dict[str, Dict[str, Any]] = {}
    exe_cache: Dict[int, str] = {}
    for w in windows:
        title = str(w.get("title") or "")
        if "workbuddy控制电脑" in title.lower():
            continue  # 独立桌面的画中画预览窗，不算主桌面应用
        pid = w.get("pid") or 0
        if pid not in exe_cache:
            exe_cache[pid] = _process_exe(pid)
        exe = exe_cache.get(pid) or ""
        if not exe:
            continue
        stem = os.path.splitext(os.path.basename(exe))[0].lower()
        hit = bool(stem) and (key == stem or key in stem or stem in key or key in title.lower())
        if hit:
            ent = hits.setdefault(exe, {"exe": exe, "pid": pid, "windows": []})
            ent["windows"].append(w)
    if not hits:
        return {"ok": True, "running": False, "electron": False, "windows": []}
    best = None
    for exe, ent in hits.items():
        stem = os.path.splitext(os.path.basename(exe))[0].lower()
        if stem == key:
            best = ent
            break
    if best is None:
        best = list(hits.values())[0]
    return {
        "ok": True, "running": True, "electron": _is_electron_app(best["exe"]),
        "exe": best["exe"], "pid": best["pid"], "windows": best["windows"],
        "all_matches": list(hits.keys()),
    }


# --------------------------------------------------------------------------
# 应用名称自动发现（owner 2026-12-22）
# --------------------------------------------------------------------------
# 不再硬编码「记事本/Chrome/CodeBuddy…」名单：候选词来自本机真实安装/运行的应用。
_APP_DISCOVERY = {"ts": 0.0, "names": {}}
_APP_DISCOVERY_TTL = 180.0
_APP_NAME_STOPWORDS = {
    "app", "application", "windows", "microsoft", "程序", "应用", "软件", "客户端",
    "文件", "文件夹", "桌面", "屏幕", "显示器", "电脑", "主机", "本机", "机器",
    "帮助", "设置", "更新", "卸载", "安装", "文档", "下载", "图片", "音乐", "视频",
    "工具", "新建", "打开", "运行", "查看", "管理", "中心", "首页", "主页", "个人中心",
    "管理员", "工作树", "readme", "md", "txt", "lnk", "exe", "工作区", "控制台",
}


def _add_app_name_variant(out: Dict[str, str], raw: str) -> None:
    """规范化一个候选应用名，同时登记空格/连字符切出的短词。"""
    s = re.sub(r"\.(exe|lnk|app)$", "", str(raw or ""), flags=re.I)
    s = re.sub(r"[\[(（][^\])）]*[\])）]", "", s)
    s = re.sub(r"\s+", " ", s).strip(" -_\t")
    if not (2 <= len(s) <= 40) or s.lower() in _APP_NAME_STOPWORDS:
        return
    out.setdefault(s.lower(), s)
    for tok in re.split(r"[\s\-_/]+", s):
        t = tok.strip()
        if 3 <= len(t) <= 24 and t.lower() not in _APP_NAME_STOPWORDS:
            out.setdefault(t.lower(), t)


def _registry_display_names() -> List[str]:
    if winreg is None:
        return []
    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    found: List[str] = []
    for hive, path in roots:
        try:
            key = winreg.OpenKey(hive, path)
        except OSError:
            continue
        try:
            count = winreg.QueryInfoKey(key)[1]
            for i in range(count):
                try:
                    name, value, _ = winreg.EnumValue(key, i)
                except OSError:
                    continue
                if str(name).lower() == "displayname" and isinstance(value, str) and value.strip():
                    found.append(value.strip())
        finally:
            winreg.CloseKey(key)
    return found


def discover_app_names() -> Dict[str, str]:
    """本机应用名候选：{小写名: 展示名}（带 180s 缓存）。

    来源：运行中进程的 exe 名、窗口标题首段、开始菜单快捷方式、卸载注册表。
    这样「打开workbuddy…」「打开codebuddy…」这类说法不用再往正则里塞名字。
    """
    now = time.time()
    cached = _APP_DISCOVERY.get("names") or {}
    if cached and now - float(_APP_DISCOVERY.get("ts") or 0) < _APP_DISCOVERY_TTL:
        return dict(cached)
    out: Dict[str, str] = {}
    for w in enum_main_windows():
        title = str(w.get("title") or "")
        if "workbuddy控制电脑" in title.lower():
            continue
        first = re.split(r"\s+[-—|]\s+", title, maxsplit=1)[0].strip()
        if first:
            _add_app_name_variant(out, first)
        exe = _process_exe(int(w.get("pid") or 0))
        if exe:
            _add_app_name_variant(out, os.path.basename(exe))
    for root in (
        os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs"),
        os.path.join(os.environ.get("PROGRAMDATA", ""), r"Microsoft\Windows\Start Menu\Programs"),
    ):
        if not root:
            continue
        try:
            links = glob.glob(os.path.join(root, "**", "*.lnk"), recursive=True)
        except OSError:
            continue
        for link in links[:2000]:
            _add_app_name_variant(out, os.path.splitext(os.path.basename(link))[0])
    for name in _registry_display_names():
        _add_app_name_variant(out, name)
    _APP_DISCOVERY["ts"] = now
    _APP_DISCOVERY["names"] = dict(out)
    return dict(out)


def match_app_name(text: str) -> str:
    """从用户原话里最长匹配本机应用名；找不到返回空串。"""
    names = discover_app_names()
    if not names:
        return ""
    low_text = str(text or "").lower()
    for key in sorted(names, key=len, reverse=True):
        if key in _APP_NAME_STOPWORDS or not key:
            continue
        if key in low_text:
            return names[key]
    return ""


def get_main_window_rect(hwnd: int) -> Dict[str, Any]:
    """取主桌面窗口屏幕矩形 {ok,left,top,right,bottom}。"""
    if os.name != "nt" or not hwnd:
        return {"ok": False, "error_code": "bad_args", "message": "无效窗口句柄"}
    try:
        import ctypes
        from ctypes import wintypes

        class RECT(ctypes.Structure):
            _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                        ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

        rect = RECT()
        if not ctypes.windll.user32.GetWindowRect(wintypes.HWND(int(hwnd)),
                                                  ctypes.byref(rect)):
            return {"ok": False, "error_code": "get_rect_failed", "message": "取窗口矩形失败"}
        return {"ok": True, "left": int(rect.left), "top": int(rect.top),
                "right": int(rect.right), "bottom": int(rect.bottom)}
    except Exception as exc:
        return {"ok": False, "error_code": "get_rect_failed", "message": str(exc)[:200]}


def is_main_window_foreground(hwnd: int) -> bool:
    """目标窗口当前是否处于前台（避免点击落到别的应用上）。"""
    if os.name != "nt" or not hwnd:
        return False
    try:
        import ctypes
        return int(ctypes.windll.user32.GetForegroundWindow()) == int(hwnd)
    except Exception:
        return False


@_local_exec_guard
def click_main_point(x: int, y: int) -> Dict[str, Any]:
    """在主桌面点击屏幕坐标（仅用于用户明确确认后的 GUI 步骤）。"""
    if os.name != "nt":
        return {"ok": False, "error_code": "unsupported", "message": "仅 Windows 支持"}
    try:
        x, y = int(x), int(y)
    except (TypeError, ValueError):
        return {"ok": False, "error_code": "bad_args", "message": "坐标不是整数"}
    try:
        import ctypes
        user32 = ctypes.windll.user32
        w, h = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        if not (0 <= x < w and 0 <= y < h):
            return {"ok": False, "error_code": "out_of_screen",
                    "message": f"坐标越界: {x},{y} (屏幕 {w}x{h})"}
        user32.SetCursorPos(x, y)
        user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
        user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
        return {"ok": True, "x": x, "y": y}
    except Exception as exc:
        return {"ok": False, "error_code": "click_failed", "message": str(exc)[:200]}


@_local_exec_guard
def mouse_main_action(action: str, x: int = 0, y: int = 0,
                      to_x: Optional[int] = None, to_y: Optional[int] = None,
                      amount: int = 3, direction: str = "down") -> Dict[str, Any]:
    """主桌面扩展鼠标动作：double_click / right_click / scroll / drag。

    action=scroll 时 amount 为格数（每格 120 wheel delta），direction=up|down；
    action=drag 时 (x,y) 为起点、(to_x,to_y) 为终点。
    """
    if os.name != "nt":
        return {"ok": False, "error_code": "unsupported", "message": "仅 Windows 支持"}
    act = str(action or "").strip().lower()
    if act not in ("double_click", "right_click", "scroll", "drag"):
        return {"ok": False, "error_code": "bad_args", "message": f"不支持的鼠标动作: {act}"}
    try:
        x, y = int(x), int(y)
    except (TypeError, ValueError):
        return {"ok": False, "error_code": "bad_args", "message": "坐标不是整数"}
    try:
        import ctypes
        import time as _t
        user32 = ctypes.windll.user32
        w, h = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        if not (0 <= x < w and 0 <= y < h):
            return {"ok": False, "error_code": "out_of_screen",
                    "message": f"坐标越界: {x},{y} (屏幕 {w}x{h})"}
        user32.SetCursorPos(x, y)
        if act == "double_click":
            for _ in range(2):
                user32.mouse_event(0x0002, 0, 0, 0, 0)
                user32.mouse_event(0x0004, 0, 0, 0, 0)
                _t.sleep(0.06)
        elif act == "right_click":
            user32.mouse_event(0x0008, 0, 0, 0, 0)  # RIGHTDOWN
            user32.mouse_event(0x0010, 0, 0, 0, 0)  # RIGHTUP
        elif act == "scroll":
            try:
                steps = max(1, min(int(amount or 1), 20))
            except (TypeError, ValueError):
                steps = 1
            delta = 120 * steps * (1 if str(direction or "down").lower() == "up" else -1)
            user32.mouse_event(0x0800, 0, 0, delta & 0xFFFFFFFF, 0)  # WHEEL
        elif act == "drag":
            try:
                tx, ty = int(to_x), int(to_y)
            except (TypeError, ValueError):
                return {"ok": False, "error_code": "bad_args", "message": "拖拽终点坐标无效"}
            if not (0 <= tx < w and 0 <= ty < h):
                return {"ok": False, "error_code": "out_of_screen",
                        "message": f"终点越界: {tx},{ty} (屏幕 {w}x{h})"}
            user32.mouse_event(0x0002, 0, 0, 0, 0)
            try:
                parts = 8
                for i in range(1, parts + 1):
                    cx = int(x + (tx - x) * i / parts)
                    cy = int(y + (ty - y) * i / parts)
                    user32.SetCursorPos(cx, cy)
                    _t.sleep(0.02)
            finally:
                user32.mouse_event(0x0004, 0, 0, 0, 0)
        return {"ok": True, "action": act, "x": x, "y": y,
                "to_x": to_x, "to_y": to_y, "amount": amount, "direction": direction}
    except Exception as exc:
        return {"ok": False, "error_code": "mouse_action_failed", "message": str(exc)[:200]}


_MAIN_VK = {
    "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B,
    "tab": 0x09, "space": 0x20, "backspace": 0x08, "delete": 0x2E,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10,
    "win": 0x5B, "meta": 0x5B,
}
for _ch in "abcdefghijklmnopqrstuvwxyz":
    _MAIN_VK[_ch] = ord(_ch.upper())
for _digit in "0123456789":
    _MAIN_VK[_digit] = ord(_digit)


@_local_exec_guard
def hotkey_main(combo: str) -> Dict[str, Any]:
    """主桌面按键/组合键，如 'enter'、'ctrl+a'、'ctrl+shift+v'。"""
    if os.name != "nt":
        return {"ok": False, "error_code": "unsupported", "message": "仅 Windows 支持"}
    parts = [p.strip().lower() for p in str(combo or "").split("+") if p.strip()]
    if not parts:
        return {"ok": False, "error_code": "bad_args", "message": "按键为空"}
    codes = [_MAIN_VK.get(p) for p in parts]
    if any(c is None for c in codes):
        return {"ok": False, "error_code": "bad_args",
                "message": "不支持的按键: " + ",".join(p for p, c in zip(parts, codes) if c is None)}
    try:
        import ctypes
        user32 = ctypes.windll.user32
        for c in codes:
            user32.keybd_event(c, 0, 0, 0)
        for c in reversed(codes):
            user32.keybd_event(c, 0, 2, 0)
        return {"ok": True, "key": combo, "codes": codes}
    except Exception as exc:
        return {"ok": False, "error_code": "key_failed", "message": str(exc)[:200]}


@_local_exec_guard
def bring_main_window(hwnd: int) -> Dict[str, Any]:
    """把主桌面上的窗口恢复并置前（best-effort）。"""
    if os.name != "nt" or not hwnd:
        return {"ok": False, "error_code": "bad_args", "message": "无效窗口句柄"}
    try:
        import ctypes
        from ctypes import wintypes
    except Exception as exc:
        return {"ok": False, "error_code": "ctypes_missing", "message": str(exc)[:200]}
    user32 = ctypes.windll.user32
    try:
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        h = wintypes.HWND(int(hwnd))
        user32.ShowWindow(h, 9)  # SW_RESTORE
        user32.BringWindowToTop(h)
        ok = bool(user32.SetForegroundWindow(h))
        return {"ok": True, "foreground": ok}
    except Exception as exc:
        return {"ok": False, "error_code": "bring_failed", "message": str(exc)[:200]}


def _new_main_snapshot_path() -> str:
    ts = time.strftime("%Y%m%d_%H%M%S")
    ms = int((time.time() % 1) * 1000)
    return os.path.join(SNAPSHOT_DIR, "main_%s_%03d.png" % (ts, ms)).replace("\\", "/")


@_local_exec_guard
def grab_main_screen(path: Optional[str] = None) -> Dict[str, Any]:
    """截取用户主桌面整屏，存成 PNG。"""
    p = str(path or _new_main_snapshot_path()).replace("\\", "/")
    try:
        parent = os.path.dirname(p)
        if parent:
            os.makedirs(parent, exist_ok=True)
    except OSError:
        pass
    try:
        from PIL import ImageGrab
    except Exception as exc:
        return {"ok": False, "error_code": "pil_missing", "message": str(exc)[:200]}
    try:
        img = ImageGrab.grab()
    except Exception as exc:
        return {"ok": False, "error_code": "grab_failed", "message": str(exc)[:200]}
    try:
        img.save(p)
    except Exception as exc:
        return {"ok": False, "error_code": "save_failed", "message": str(exc)[:200]}
    return {"ok": True, "path": p, "width": img.size[0], "height": img.size[1]}
