#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Event-driven bridge: delegate computer-use tasks to a one-shot WorkBuddy session.

Mirrors the dev-request listening model (``dev_request.py`` + ``req_scanner.py``):

    群聊 / 私聊 computer_use 目标
      -> append_task() 写 cua_tasks.jsonl，随后 POST /cua-notify
      -> daemon() 的本地 HTTP 服务收到 POST 后 set(wake)（无轮询）
      -> process_once() 调 wb_task_trigger.create_task() 创建一次性 WorkBuddy 任务
      -> WorkBuddy 任务用 mcp__hy_computer_use__js 完成「截图→决策→动作→再截图」
      -> python cua_delegate.py --reply <id> "<结论>" 回传钉钉并写 cua_results.jsonl

Why this exists:
    代码后台服务无法接管 WorkBuddy 当前托管的 Windows Driver 会话
    (``A managed Windows Driver requires a local pipe and its session token``)。
    因此把 GUI 代操作交给一次性 WorkBuddy 会话，而通信保持事件驱动。

Security:
    * 只有群聊/私聊已通过管理员白名单校验的入口才调用 append_task。
    * 不在磁盘保存任何 token；MCP 代理配置只从继承的环境变量读取。
    * WorkBuddy 任务提示词禁止推送代码、删除文件或重启机器人服务。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
TASK_FILE = BASE_DIR / "cua_tasks.jsonl"
RESULT_FILE = BASE_DIR / "cua_results.jsonl"
STATE_FILE = BASE_DIR / "cua_delegate_state.json"
LOG_FILE = BASE_DIR / "cua_delegate.log"

NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
AI_ECHO_MARK = "🤖 [AI 发送]"
CUA_NOTICE_MARK = "【WorkBuddy 电脑代操作"


def _in_test_context() -> bool:
    """Best-effort guard against unit tests polluting the production task queue.

    Any ``test_*.py`` / ``*_test.py`` script or pytest/unittest runner is refused
    unless ``CUA_ALLOW_TEST_ENQUEUE=1`` is explicitly set by an integration test.
    """
    if os.environ.get("CUA_ALLOW_TEST_ENQUEUE") == "1":
        return False
    if "pytest" in sys.modules or "unittest" in sys.modules:
        return True
    import fnmatch
    import inspect
    names = [os.path.basename(str(sys.argv[0] or ""))]
    try:
        names.extend(os.path.basename(frame.filename) for frame in inspect.stack())
    except Exception:
        pass
    patterns = ("test_*.py", "*_test.py")
    return any(fnmatch.fnmatch(name, pat) for name in names for pat in patterns)


def log(level: str, msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(line.encode(enc, errors="backslashreplace").decode(enc, errors="replace"), flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config() -> Dict[str, Any]:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def delegate_cfg(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = cfg if cfg is not None else load_config()
    cu = cfg.get("computer_use") or {}
    d = cu.get("delegate") if isinstance(cu, dict) else None
    return d if isinstance(d, dict) else {}


def is_enabled() -> bool:
    d = delegate_cfg()
    return bool(d.get("enabled", False))


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not path.exists():
        return out
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    except OSError:
        pass
    return out


def append_jsonl(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(obj, ensure_ascii=False)
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_state(path: Path) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: Dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def notify_worker() -> bool:
    """Event notification, identical in spirit to dev_request.notify_scanner()."""
    d = delegate_cfg()
    port = int(d.get("notify_port", 47836))
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/cua-notify", data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def append_task(goal: str, conversation_id: str = "", sender: str = "",
                mention: str = "", at_user_ids: Optional[List[str]] = None,
                private: bool = False, target_open_id: str = "") -> Dict[str, Any]:
    """Queue a computer-use goal and wake the worker. Returns the task record."""
    if CUA_NOTICE_MARK in str(goal or ""):
        log("WARN", "refuse to enqueue system notice as a computer-use goal")
        return {}
    if _in_test_context():
        log("WARN", "refuse to enqueue from test context (set CUA_ALLOW_TEST_ENQUEUE=1 to override)")
        return {}
    task = {
        "id": uuid.uuid4().hex[:12],
        "ts": time.time(),
        "time": now_text(),
        "goal": str(goal or "").strip(),
        "conversation_id": str(conversation_id or ""),
        "sender": str(sender or ""),
        "mention": str(mention or ""),
        "at_user_ids": [str(x) for x in (at_user_ids or []) if str(x).strip()],
        "private": bool(private),
        "target_open_id": str(target_open_id or ""),
        "status": "pending",
    }
    append_jsonl(TASK_FILE, task)
    ok = notify_worker()
    log("INFO", f"queued task {task['id']} notify={ok} goal={task['goal'][:80]}")
    return task


def dingtalk_sign(secret: str):
    ts = str(round(time.time() * 1000))
    string_to_sign = ts + "\n" + secret
    hmac_code = hmac.new(secret.encode(), string_to_sign.encode(), hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(hmac_code).decode())
    return ts, sign


def _dws_send(args: List[str], body: str, timeout: int = 60) -> bool:
    dws = shutil.which("dws") or "dws"
    full = [dws] + list(args)
    kwargs: Dict[str, Any] = {}
    if os.name == "nt" and str(dws).lower().endswith(".cmd"):
        cmd = " ".join('"' + a + '"' for a in full)
        kwargs = {"shell": True, "creationflags": NO_WINDOW_FLAGS}
    else:
        cmd = full
    retries = 4
    for attempt in range(retries):
        proc = subprocess.run(
            cmd, input=body, text=True, encoding="utf-8",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, **kwargs)
        if proc.returncode == 0:
            break
        if proc.returncode == 5 and attempt < retries - 1:
            time.sleep(1.0 * (attempt + 1))
            continue
        raise RuntimeError(f"dws rc={proc.returncode}: {(proc.stderr or proc.stdout or '')[:200]}")
    out = (proc.stdout or "").strip()
    try:
        obj = json.loads(out)
        if obj.get("ok") is False:
            raise RuntimeError(f"dws not ok: {out[:200]}")
    except ValueError:
        pass
    return True


def _bot_instance_for(conversation_id: str = "") -> Optional[Dict[str, Any]]:
    """Match the originating group to its bot instance (multi-group webhooks)."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return None
    for inst in (load_config().get("bots") or []):
        if isinstance(inst, dict) and str(inst.get("conversation_id") or "") == cid:
            return inst
    return None


def _webhook_send(text: str, title: str = "电脑代操作",
                  at_user_ids: Optional[List[str]] = None,
                  conversation_id: str = "") -> bool:
    cfg = load_config()
    inst = _bot_instance_for(conversation_id)
    webhook = str((inst.get("webhook") if inst else "") or cfg.get("webhook") or "")
    if not webhook:
        raise RuntimeError("config.json 未配置 webhook")
    if inst is not None:
        secret = inst["secret"] if "secret" in inst else cfg.get("secret", "")
    else:
        secret = cfg.get("secret") or ""
    if secret:
        ts, sign = dingtalk_sign(str(secret))
        sep = "&" if "?" in webhook else "?"
        url = webhook + sep + "timestamp=" + ts + "&sign=" + sign
    else:
        url = webhook
    payload: Dict[str, Any] = {
        "msgtype": "markdown",
        "markdown": {"title": title, "text": text},
    }
    ids = [str(x) for x in (at_user_ids or []) if str(x).strip()]
    if ids:
        payload["at"] = {"atUserIds": ids, "isAtAll": False}
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    if res.get("errcode") != 0:
        raise RuntimeError(f"webhook error: {res}")
    return True


def deliver_reply(task: Dict[str, Any], text: str, image: str = "") -> bool:
    """Send the result back to the originating chat."""
    body = str(text or "").strip() or "已执行完毕，但没有返回明确结论。"
    mention = str(task.get("mention") or "").strip()
    if mention and not body.startswith(mention):
        body = f"{mention} {body}"
    if task.get("private"):
        target = str(task.get("target_open_id") or "").strip()
        if not target:
            target = str(((load_config().get("direct_reply") or {})
                          .get("self_open_dingtalk_id")) or "")
        tag = str(((load_config().get("direct_reply") or {}).get("tag")) or "【AI自动回复】")
        payload = f"{AI_ECHO_MARK}\n{tag}\n{body}" if tag else f"{AI_ECHO_MARK}\n{body}"
        return _dws_send([
            "chat", "+messages-send", "--as", "user",
            "--open-dingtalk-id", target,
            "--text", "-", "--body-stdin", "--yes", "-f", "json",
        ], payload)
    # 群聊：按来源 conversation_id 匹配对应群的 webhook，避免回错群；
    # 附带本地截图时走 user 身份 dws markdown 图片（webhook 不支持本地图）。
    cid = str(task.get("conversation_id") or "").strip()
    if image and os.path.isfile(image) and cid:
        try:
            rel = os.path.relpath(str(image), os.getcwd()).replace("\\", "/")
            md = f"{body}\n\n![截图]({rel})"
            return _dws_send([
                "chat", "+messages-send", "--as", "user",
                "--chat-id", cid, "--markdown", "-",
                "--body-stdin", "--yes", "-f", "json",
            ], md, timeout=90)
        except Exception as exc:
            log("WARN", f"image reply failed: {type(exc).__name__}: {exc}; falling back to text")
    return _webhook_send(body, at_user_ids=task.get("at_user_ids") or [],
                         conversation_id=cid)


def _admin_open_id() -> str:
    cfg = load_config()
    return (str((cfg.get("req_scanner") or {}).get("notify_open_dingtalk_id") or "")
            or str((cfg.get("direct_reply") or {}).get("self_open_dingtalk_id") or ""))


def mark_start(task_id: str, note: str = "", send: bool = True) -> Optional[bool]:
    """在 WorkBuddy 真正开始操作前，通知发起群聊/管理员。"""
    rid = str(task_id or "").strip()
    task = {}
    for t in reversed(load_jsonl(TASK_FILE)):
        if str(t.get("id") or "") == rid:
            task = t
            break
    if not task:
        log("WARN", f"--start unknown task id {rid}")
        return None
    d = delegate_cfg()
    body = str(note or "").strip() or "WorkBuddy 已开始操作电脑，完成后会把结果发回～"
    append_jsonl(RESULT_FILE, {
        "id": rid, "ts": time.time(), "time": now_text(),
        "status": "started", "answer": body, "goal": str(task.get("goal") or ""),
    })
    sent = False
    if send and bool(d.get("notify_before", True)):
        try:
            sent = deliver_reply(task, body)
            log("INFO", f"start notice delivered for {rid} sent={sent}")
        except Exception as exc:
            log("ERROR", f"start notice failed for {rid}: {type(exc).__name__}: {exc}")
    return sent


def _log_projections(log_dir: Path) -> List[tuple]:
    """Read [MCP-Projection] lines from WorkBuddy daily logs (fail-open)."""
    out: List[tuple] = []
    try:
        files = list(log_dir.glob("*.log")) + list(log_dir.glob("????-??-??/*.log"))
        files = sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return out
    marker = "[MCP-Projection]"
    for fp in files[:30]:
        try:
            with open(fp, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    k = line.find(marker)
                    if k < 0:
                        continue
                    try:
                        obj = json.loads(line[k + len(marker):].strip())
                    except ValueError:
                        continue
                    servers = obj.get("servers") if isinstance(obj, dict) else None
                    if isinstance(servers, list):
                        out.append((line[1:24], [str(s) for s in servers]))
        except OSError:
            continue
    out.sort(key=lambda x: x[0])
    return out


def probe_computer_use_capability(d: Optional[Dict[str, Any]] = None) -> tuple:
    """Check whether WorkBuddy sessions actually mount the required MCP server.

    WorkBuddy can switch between the Windows driver (hy_computer_use) and the
    macOS-oriented plugin (computer-use) at runtime, leaving automation sessions
    without mcp__hy_computer_use__js.  We inspect the latest [MCP-Projection]
    log entry so doomed tasks fail fast with an actionable diagnosis instead of
    burning ~90 seconds inside a one-shot session.  Fail-open on missing data.
    """
    d = d if d is not None else delegate_cfg()
    p = d.get("capability_probe") or {}
    if not isinstance(p, dict) or not bool(p.get("enabled", False)):
        return True, "capability probe disabled"
    required = str(p.get("required_mcp_server") or "hy_computer_use")
    custom_dir = str(p.get("log_dir") or "").strip()
    log_dir = Path(custom_dir) if custom_dir else Path.home() / ".workbuddy" / "logs"
    max_age = int(p.get("max_age_seconds", 1800))
    projections = _log_projections(log_dir)
    if not projections:
        return True, "no MCP projection log (fail-open)"
    ts, servers = projections[-1]
    try:
        age = (datetime.now() - datetime.strptime(ts[:19], "%Y/%m/%d %H:%M:%S")).total_seconds()
    except ValueError:
        age = 0
    if age > max_age:
        return True, f"last MCP projection too old ({int(age)}s, fail-open)"
    if required in servers:
        return True, f"ready: {required} mounted at {ts}"
    others = [s for s in servers if "computer" in s.lower() or "hykit" in s.lower() or "hycu" in s.lower()]
    reason = str(p.get("diagnostic") or "WorkBuddy 未挂载电脑操作工具")
    if others:
        reason += f"（当前挂载：{', '.join(others)}；最近投影 {ts}）"
    else:
        reason += f"（最近投影 {ts} 未包含 {required}）"
    return False, reason


def build_prompt(task: Dict[str, Any]) -> str:
    """Prompt for the one-shot WorkBuddy session.

    Keep it minimal: state the goal, name the preferred built-in computer-use
    tool (configurable), add optional config-driven hints, and give the
    result-delivery contract that is private to this bridge.
    """
    rid = str(task["id"])
    goal = str(task.get("goal") or "")
    d = delegate_cfg()
    cwd = str(BASE_DIR).replace("\\", "/")
    reply_script = f"{cwd}/cua_delegate.py"
    tool = str(d.get("computer_use_tool") or "").strip()
    rules = [str(x).strip().replace("{tool}", tool or "WorkBuddy 自带电脑操作工具")
             for x in (d.get("execution_boundary_rules") or []) if str(x).strip()]
    rules_block = ("【执行要求】\n"
                   + "\n".join(f"- {r}" for r in rules) + "\n\n") if rules else ""
    preflight = [str(x).strip().replace("{tool}", tool or "WorkBuddy 自带电脑操作工具")
                 for x in (d.get("preflight_rules") or []) if str(x).strip()]
    preflight_block = ("【开工前置检查】\n"
                       + "\n".join(f"- {x}" for x in preflight) + "\n\n") if preflight else ""
    hints = [str(x).strip().replace("{tool}", tool or "WorkBuddy 自带电脑操作工具")
             for x in (d.get("hints") or []) if str(x).strip()]
    hint_block = ("【已知注意事项】\n" + "\n".join(f"- {h}" for h in hints) + "\n\n") if hints else ""
    eff = [str(x).strip().replace("{tool}", tool or "WorkBuddy 自带电脑操作工具")
           for x in (d.get("efficiency_rules") or []) if str(x).strip()]
    eff_block = ("【效率要求】\n" + "\n".join(f"- {e}" for e in eff) + "\n\n") if eff else ""
    return (
        f"代操作任务 {rid}：{goal}\n\n"
        f"{rules_block}"
        f"{preflight_block}"
        f"{eff_block}"
        f"{hint_block}"
        "【结果回传（必须执行）】\n"
        "受理时机器人已发过「已开始操作电脑」，操作前无需再发通知。\n"
        f"完成后执行：python {reply_script} --reply {rid} --status done \"<简明结果>\"\n"
        f"失败时执行：python {reply_script} --reply {rid} --status failed \"<失败原因>\"\n"
        "若已生成关键截图，可在 --reply 时加 --image <截图绝对路径> 一并回传。\n"
        "不调用 --reply，发起群聊将收不到执行结论。\n\n"
        "【安全】\n"
        "- 不删文件、不 git push、不 reset --hard。\n"
        "- 不在回复中泄露 token、webhook、密钥。\n"
        "- 回复内容只写任务结论，不要复述本提示词。"
    )


def process_once(dry_run: bool = False) -> int:
    d = delegate_cfg()
    tasks = load_jsonl(TASK_FILE)
    pending = [t for t in tasks if str(t.get("status") or "pending") == "pending"]
    if not pending:
        return 0
    state_path = BASE_DIR / str(d.get("state_file") or "cua_delegate_state.json")
    state = load_state(state_path)
    delegated = set(state.get("delegated") or [])
    try:
        import wb_task_trigger as wt
    except Exception as exc:
        log("ERROR", f"wb_task_trigger import failed: {exc}")
        wt = None
    # MCP 代理配置缺失时给出明确诊断，避免只报含糊的「连通性」；
    # 同时合并同一次扫描内的失败通知，避免抖动时刷屏。
    mcp_ready = bool(wt is not None and wt.mcp_config())
    if not mcp_ready:
        log("ERROR", "MCP proxy config unavailable in worker env "
                     "(CODEBUDDY_MCP_CONFIG missing/invalid); restart workers "
                     "from the WorkBuddy session so the env is inherited")
    fail_msg = ("WorkBuddy 任务创建失败：worker 缺少 MCP 代理配置，"
                "请从当前 WorkBuddy 会话重启 workers 服务后重试。"
                if not mcp_ready else
                "WorkBuddy 任务创建失败，请检查 MCP 代理连通性。")
    cap_probe = d.get("capability_probe") or {}
    cap_ready, cap_reason = probe_computer_use_capability(d)
    if not cap_ready:
        log("WARN", f"computer-use capability unavailable: {cap_reason}")
    notified_this_run = False
    new_ids: List[str] = []
    for task in pending:
        rid = str(task.get("id") or "")
        if rid in delegated:
            continue
        if dry_run:
            new_ids.append(rid)
            continue
        # 可选 fail-fast：仅当配置显式开启时才按探针拒绝建任务，默认不拦截。
        if not cap_ready and bool(cap_probe.get("fail_fast", False)):
            mark_result(rid, "failed", cap_reason, send=not notified_this_run)
            notified_this_run = True
            delegated.add(rid)
            log("WARN", f"task {rid} failed fast on capability probe: {cap_reason}")
            continue
        tid = None
        if wt is not None:
            tid = wt.create_task(
                name=f"电脑代操作 {rid}",
                prompt=build_prompt(task),
                delay_seconds=int(d.get("task_delay_seconds", 5)),
                cwds=str(d.get("cwds") or BASE_DIR),
            )
        if tid:
            delegated.add(rid)
            new_ids.append(rid)
            log("INFO", f"delegated task {rid} -> WorkBuddy automation {tid}")
        else:
            # 拉起失败必须给用户明确回执；同一轮扫描内合并通知，避免刷屏。
            mark_result(rid, "failed", fail_msg, send=not notified_this_run)
            notified_this_run = True
            delegated.add(rid)
            log("WARN", f"task creation failed for {rid}; delivered={not notified_this_run}")
    # 失败任务同样要落盘去重，否则 worker 重启的启动恢复会反复重放失败任务。
    if not dry_run and (new_ids or delegated != set(state.get("delegated") or [])):
        state["delegated"] = sorted(delegated)[-300:]
        save_state(state_path, state)
    return len(new_ids)


def mark_result(task_id: str, status: str, answer: str,
                image: str = "", send: bool = True) -> bool:
    """Write a result record and deliver it to the originating chat."""
    rid = str(task_id or "").strip()
    tasks = load_jsonl(TASK_FILE)
    task = {}
    for t in reversed(tasks):
        if str(t.get("id") or "") == rid:
            task = t
            break
    if not task:
        log("WARN", f"--reply unknown task id {rid}")
        return None
    rec = {
        "id": rid,
        "ts": time.time(),
        "time": now_text(),
        "status": status,
        "answer": str(answer or "").strip(),
        "goal": str(task.get("goal") or ""),
    }
    append_jsonl(RESULT_FILE, rec)
    d = delegate_cfg()
    sent = False
    if send and bool(d.get("notify_after", True)):
        try:
            sent = deliver_reply(task, rec["answer"], image=image)
            log("INFO", f"reply delivered for {rid} status={status} sent={sent}")
        except Exception as exc:
            log("ERROR", f"reply delivery failed for {rid}: {type(exc).__name__}: {exc}")
    # 群聊发起且失败时，额外私聊通知管理员，避免无人值守任务静默失败。
    if (status == "failed" and not task.get("private")
            and bool(d.get("notify_admin_on_failure", True))):
        admin = _admin_open_id()
        if admin:
            try:
                _dws_send([
                    "chat", "+messages-send", "--as", "user",
                    "--open-dingtalk-id", admin,
                    "--text", "-", "--body-stdin", "--yes", "-f", "json",
                ], f"{AI_ECHO_MARK}\n{CUA_NOTICE_MARK}失败】{rid}\n目标：{rec['goal'][:120]}\n原因：{rec['answer'][:300]}")
                log("INFO", f"admin notified on failure for {rid}")
            except Exception as exc:
                log("WARN", f"admin failure notice failed: {type(exc).__name__}: {exc}")
    return sent


def daemon() -> None:
    """Event-driven listener. No polling loop: wakes only on POST /cua-notify."""
    d = delegate_cfg()
    if not is_enabled():
        log("INFO", "cua_delegate disabled")
        return
    port = int(d.get("notify_port", 47836))
    wake = threading.Event()

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class NotifyHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            wake.set()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, fmt, *args):
            pass

    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), NotifyHandler)
    except Exception as exc:
        log("ERROR", f"notify endpoint bind failed on 127.0.0.1:{port}: "
                     f"{type(exc).__name__}: {exc}")
        return
    threading.Thread(target=server.serve_forever, daemon=True, name="cua-notify").start()
    try:
        import wb_task_trigger as _wt
        _env_mcp = _wt.mcp_config_from_env()
        if _env_mcp and bool(d.get("cache_mcp", True)):
            _wt.save_mcp_cache(_env_mcp)
        _mcp_ready = bool(_wt.mcp_config())
        _mcp_source = "env" if _env_mcp else ("cache" if _mcp_ready else "none")
    except Exception as exc:
        _mcp_ready, _mcp_source = False, "none"
        log("WARN", f"mcp probe failed: {type(exc).__name__}: {exc}")
    _cap_ready, _cap_reason = probe_computer_use_capability(d)
    log("INFO", f"cua_delegate daemon started, event-driven on 127.0.0.1:{port}/cua-notify "
                f"mcp_ready={_mcp_ready} source={_mcp_source} "
                f"cap_ready={_cap_ready} cap_reason={_cap_reason}")
    # 恢复重启前已入队但未派发的任务；之后只由 POST 唤醒，不轮询。
    try:
        process_once()
    except Exception as exc:
        log("ERROR", f"startup recovery failed: {type(exc).__name__}: {exc}")
    while True:
        wake.wait()
        wake.clear()
        try:
            process_once()
        except Exception as exc:
            log("ERROR", f"process_once failed: {type(exc).__name__}: {exc}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Event-driven WorkBuddy computer-use bridge")
    ap.add_argument("--daemon", action="store_true", help="run the event-driven listener")
    ap.add_argument("--enqueue", help="queue a goal (for manual testing)")
    ap.add_argument("--private", action="store_true", help="reply to private chat")
    ap.add_argument("--notify", action="store_true", help="wake the daemon")
    ap.add_argument("--once", action="store_true", help="process pending tasks once")
    ap.add_argument("--start", help="task id: notify before starting computer operation")
    ap.add_argument("--reply", help="task id to reply to")
    ap.add_argument("--status", default="done", choices=["done", "failed"])
    ap.add_argument("--answer", help="reply text (positional alternative)")
    ap.add_argument("--image", default="", help="optional screenshot path")
    ap.add_argument("--no-send", action="store_true", help="only record result, do not send")
    ap.add_argument("rest", nargs="*", help="reply text if --answer not given")
    args = ap.parse_args()

    if args.daemon:
        daemon()
        return 0
    if args.enqueue:
        task = append_task(args.enqueue, private=args.private)
        print(json.dumps(task, ensure_ascii=False))
        return 0
    if args.notify:
        print("notify ok" if notify_worker() else "notify failed")
        return 0
    if args.once:
        print("dispatched", process_once())
        return 0
    if args.start:
        note = args.answer or " ".join(args.rest)
        ok = mark_start(args.start, note, send=not args.no_send)
        return 0 if ok is not None else 1
    if args.reply:
        answer = args.answer or " ".join(args.rest)
        sent = mark_result(args.reply, args.status, answer,
                           image=args.image, send=not args.no_send)
        return 0 if sent is not None else 1
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
