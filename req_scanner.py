#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Standalone dev-request scanner daemon.

Why this exists
---------------
Group/private chat `/需求 <描述>` only appends a line to ``req_requests.jsonl``.
Previously a human had to come back to the main WorkBuddy session and say
"处理需求".  This daemon removes that dependency: it polls the queue files
directly and, for each pending request, runs a full local loop:

    locate code -> LLM proposes exact replacements -> validate -> isolated
    git worktree -> tests -> commit -> guarded merge into local main ->
    write result -> DM the owner

It is a normal Python process (``python -u req_scanner.py --daemon``).  It does
not need any WorkBuddy session or automation to stay alive.

Safety boundaries
-----------------
* Only requests from configured admins are processed (double-checked here,
  even though the chat side already filters).
* The LLM may only edit files listed in ``allowed_files``.  New files,
  ``config.json``, secrets, logs and queue files are never writable.
* Edits are strict ``old -> new`` exact-string replacements.  ``old`` must
  appear exactly once in the real file; otherwise the edit is rejected.
* Dangerous strings in generated code (tokens, ``git push``, recursive delete,
  placeholder links) are rejected before anything is written.
* Everything happens in a fresh git worktree.  The live repo main branch is
  untouched until tests pass, and the merge is protected by a backup tag plus
  rollback.  ``auto_push`` is false by default and stays false.

CLI
---
    python req_scanner.py --daemon     run forever (poll configured interval)
    python req_scanner.py --once       process at most one pending request
    python req_scanner.py --dry-run    generate + validate a patch, do not merge
    python req_scanner.py --status     show config and queue status
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import magpie_catalog
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

DEFAULT_ALLOWED_FILES = [
    "bot.py",
    "direct_reply.py",
    "group_services.py",
    "dev_request.py",
    "oa_approval.py",
    "oa_leave.py",
    "companion.py",
    "feedback_auto_fix.py",
    "feedback_patch_ctl.py",
    "config.example.json",
    "README.md",
]

# Human-readable capability hints for the locator.  Module docstrings alone
# are too generic ("bot auto-reply bot" vs "dev requests") and LLMs keep
# mis-routing "总结群聊" to dev_request.py because of the word "request".
FILE_CAPABILITIES = {
    "bot.py": "群聊消息总结/评价/推断、意图分类、联网搜索、Jenkins/GitLab 查询、网页抓取、个人信息查询、反馈改进、自进化记忆——几乎所有群聊回答逻辑都在此文件",
    "direct_reply.py": "私聊消息监听、OA 请假命令、审批助手、私聊回复",
    "group_services.py": "群聊事件监听与分发（dws all-group），把消息路由给 bot.py / 代聊 / 陪聊",
    "dev_request.py": "仅处理 /需求 命令（把需求写入队列），不处理任何群聊内容总结",
    "oa_approval.py": "OA 审批列表/同意/驳回、新审批私聊通知",
    "oa_leave.py": "OA 请假口令解析、时间换算、草稿与提交",
    "companion.py": "陪聊/代聊自动回复",
    "feedback_auto_fix.py": "负反馈 0 的延迟修复巡检器",
    "feedback_patch_ctl.py": "反馈补丁候选的合并/回滚控制",
    "config.example.json": "脱敏配置模板",
    "README.md": "项目说明文档",
}

# Strings that must never appear in LLM-generated replacement code.
DANGEROUS_NEW = [
    "ghp_", "sk-or-", "JSESSIONID", "app-XUDM", "example.com",
    "git push", "rm -rf", "shutil.rmtree", "os.remove(",
]

# A single local port is used as a process lock.  Binding fails if another
# scanner instance is already alive.  (os.kill(pid, 0) is unsafe on Windows.)
LOCK_PORT = 47831
_LOCK_SOCKET: Optional[socket.socket] = None

_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.I)
_SYMBOL_RE = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)")


# ---------------------------------------------------------------------------
# basics
# ---------------------------------------------------------------------------

def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(level: str, msg: str) -> None:
    line = f"[{now_text()}] [{level}] {msg}"
    print(line, flush=True)
    try:
        with open(BASE_DIR / "req_scanner.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config() -> Dict[str, Any]:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError) as exc:
        log("WARN", f"config load failed: {exc}")
        return {}


def scanner_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    section = cfg.get("req_scanner") or {}
    return section if isinstance(section, dict) else {}


def path_cfg(cfg: Dict[str, Any], key: str, default: str) -> Path:
    raw = str(cfg.get(key) or default)
    p = Path(raw)
    return p if p.is_absolute() else BASE_DIR / p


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
    except OSError as exc:
        log("WARN", f"jsonl load failed: {path}: {exc}")
    return out


def append_jsonl(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    obj = dict(obj)
    obj.setdefault("ts", time.time())
    obj.setdefault("time", now_text())
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def load_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: Dict[str, Any]) -> None:
    atomic_write_json(path, state)


def atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    last_exc: Optional[Exception] = None
    for i in range(5):
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, path)
            return
        except OSError as exc:
            last_exc = exc
            time.sleep(0.1 * (i + 1))
    if last_exc:
        raise last_exc


def status_of(req_id: str, requests: List[Dict[str, Any]],
              results: List[Dict[str, Any]]) -> str:
    for r in reversed(results):
        if str(r.get("id") or "") == req_id:
            return str(r.get("status") or "")
    for q in reversed(requests):
        if str(q.get("id") or "") == req_id:
            return str(q.get("status") or "")
    return ""


# ---------------------------------------------------------------------------
# admins / queue selection
# ---------------------------------------------------------------------------

def admin_names(cfg: Dict[str, Any], scfg: Dict[str, Any]) -> set:
    names = {str(x).strip() for x in (scfg.get("allowed_senders") or []) if str(x).strip()}
    if not names:
        ctl = cfg.get("feedback_patch_ctl") or {}
        names = {str(x).strip() for x in (ctl.get("admin_names") or []) if str(x).strip()}
    return names


def is_admin_request(item: Dict[str, Any], cfg: Dict[str, Any],
                     scfg: Dict[str, Any]) -> bool:
    sender = str(item.get("sender") or "").strip()
    names = admin_names(cfg, scfg)
    return bool(sender and sender in names)


def pick_pending(cfg: Dict[str, Any], scfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    request_file = path_cfg(scfg, "request_file", "req_requests.jsonl")
    result_file = path_cfg(scfg, "result_file", "req_results.jsonl")
    requests = load_jsonl(request_file)
    results = load_jsonl(result_file)
    limit = max(1, int(scfg.get("max_items_per_run", 1)))
    stale = max(60, int(scfg.get("stale_processing_seconds", 600)))
    out: List[Dict[str, Any]] = []
    for q in requests:
        rid = str(q.get("id") or "")
        if not rid:
            continue
        st = status_of(rid, requests, results)
        if st not in ("pending", ""):
            # A crashed worker can leave a `processing` record forever.  Retry
            # it once the record is older than the configured grace period.
            latest: Optional[Dict[str, Any]] = None
            if st == "processing":
                for r in reversed(results):
                    if str(r.get("id") or "") == rid:
                        latest = r
                        break
            if not (latest and time.time() - float(latest.get("ts") or 0) >= stale):
                continue
            if latest:
                log("WARN", f"retry stale processing request {rid}")
        if not is_admin_request(q, cfg, scfg):
            log("WARN", f"skip request {rid}: sender not in admin list")
            continue
        out.append(q)
    out.sort(key=lambda x: float(x.get("ts") or 0))
    return out[:limit]


# ---------------------------------------------------------------------------
# git / tests / dws
# ---------------------------------------------------------------------------

def git(repo: Path, args: List[str], check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo)] + args,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        creationflags=NO_WINDOW_FLAGS,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:2000]
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return proc


def git_ok(repo: Path, args: List[str]) -> bool:
    return git(repo, args, check=False).returncode == 0


def run_tests(repo: Path, commands: List[str]) -> None:
    for cmd in commands:
        cmd = str(cmd or "").strip()
        if not cmd:
            continue
        parts = shlex.split(cmd)
        if not parts:
            continue
        proc = subprocess.run(
            parts, cwd=str(repo),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            creationflags=NO_WINDOW_FLAGS,
        )
        if proc.returncode != 0:
            detail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-2500:]
            raise RuntimeError(f"test failed: {cmd}\n{detail}")


def _dws_cmd(args: List[str]) -> Tuple[Any, Dict[str, Any]]:
    dws = shutil.which("dws") or "dws"
    full = [dws] + list(args)
    if os.name == "nt" and str(dws).lower().endswith(".cmd"):
        return (" ".join('"' + a + '"' for a in full),
                {"shell": True, "creationflags": NO_WINDOW_FLAGS})
    return full, {}


def send_dm(text: str, target: str) -> bool:
    target = str(target or "").strip()
    if not target:
        return False
    args = [
        "chat", "+messages-send", "--as", "user",
        "--open-dingtalk-id", target,
        "--text", "-", "--body-stdin", "--yes", "-f", "json",
    ]
    cmd, kwargs = _dws_cmd(args)
    proc = subprocess.run(
        cmd, input=text, text=True, encoding="utf-8",
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=45, **kwargs,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"dws send rc={proc.returncode}: {(proc.stderr or '')[:200]}")
    try:
        obj = json.loads(proc.stdout.strip())
    except ValueError:
        raise RuntimeError(f"bad dws output: {(proc.stdout or '')[:200]}")
    if not obj.get("ok"):
        raise RuntimeError(f"dws send not ok: {str(obj)[:200]}")
    return True


def notify_owner(cfg: Dict[str, Any], scfg: Dict[str, Any], text: str) -> None:
    if not bool(scfg.get("notify_owner", True)):
        return
    target = str(scfg.get("notify_open_dingtalk_id") or "").strip()
    if not target:
        target = str((cfg.get("oa_approval") or {}).get("notify_open_dingtalk_id") or "").strip()
    if not target:
        target = str((cfg.get("direct_reply") or {}).get("self_open_dingtalk_id") or "").strip()
    try:
        send_dm(text, target)
        log("INFO", "owner notified")
    except Exception as exc:
        log("WARN", f"owner notify failed: {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# completion notifications
# ---------------------------------------------------------------------------

def notify_finished_results(cfg: Dict[str, Any], scfg: Dict[str, Any]) -> None:
    """DM the owner once for every newly finished dev request."""
    state_path = path_cfg(scfg, "result_notify_state_file",
                          "req_result_notify_state.json")
    result_file = path_cfg(scfg, "result_file", "req_results.jsonl")
    results = load_jsonl(result_file)
    terminal = [r for r in results
                if str(r.get("status") or "") in ("done", "failed", "cancelled")]
    state = load_state(state_path)

    # First run: seed from current results so historical requests are not
    # re-announced.  Later runs: only notify ids added since the last check.
    if not state_path.exists():
        state["notified"] = [str(r.get("id") or "") for r in terminal
                             if r.get("id")]
        save_state(state_path, state)
        return

    notified = set(state.get("notified") or [])
    fresh: List[Dict[str, Any]] = []
    for r in terminal:
        rid = str(r.get("id") or "")
        if rid and rid not in notified:
            fresh.append(r)
            notified.add(rid)
    if not fresh:
        return

    for r in fresh:
        status = str(r.get("status") or "")
        rid = str(r.get("id") or "")
        summary = str(r.get("summary") or "")[:300]
        commit = str(r.get("commit") or "")
        label = "完成" if status == "done" else (
            "失败" if status == "failed" else "已取消")
        text = f"【需求{label}】{rid}\n{summary}"
        if commit:
            text += f"\ncommit {commit}"
        notify_owner(cfg, scfg, text)
    state["notified"] = sorted(notified)[-200:]
    save_state(state_path, state)


def _result_notify_loop(cfg: Dict[str, Any], scfg: Dict[str, Any]) -> None:
    interval = max(5, int(scfg.get("result_notify_poll_seconds", 10)))
    while True:
        try:
            current = load_config()
            notify_finished_results(current, scanner_cfg(current))
        except Exception as exc:
            log("WARN", f"result notify failed: {type(exc).__name__}: {exc}")
        time.sleep(interval)


# ---------------------------------------------------------------------------
# LLM helpers
# ---------------------------------------------------------------------------

def _resolve_llm_endpoint(llm: Dict[str, Any], model: str):
    name = str(model or "").strip()
    provider, sep, upstream = name.partition(":")
    providers = llm.get("providers") or {}
    if sep and provider in providers:
        pcfg = providers.get(provider) or {}
        url = str(pcfg.get("url") or llm.get("url") or "").strip()
        key = str(pcfg.get("api_key") or llm.get("api_key") or "").strip()
    else:
        url = str(llm.get("url") or "").strip()
        key = str(llm.get("api_key") or "").strip()
        upstream = name
    if url and not url.endswith("/chat/completions"):
        url = url.rstrip("/") + "/chat/completions"
    return url, key, upstream


def llm_call(cfg: Dict[str, Any], scfg: Dict[str, Any],
             messages: List[Dict[str, str]], max_tokens: int,
             temperature: float) -> str:
    llm = cfg.get("llm") or {}
    chain = [str(m) for m in (scfg.get("llm_chain") or llm.get("strong_chain") or [])
             if str(m).strip()]
    if not chain:
        chain = [str(llm.get("model") or "openrouter/auto")]
    mp_cfg = (llm.get("providers") or {}).get("magpie") or {}
    chain, probe_models = magpie_catalog.expand_chain(
        chain, llm, limit=int(mp_cfg.get("max_catalog_models", 8)))
    payload = {
        "model": chain[0],
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    timeout = int(scfg.get("llm_timeout_seconds", llm.get("request_timeout_seconds", 40)))
    probe_timeout = float(mp_cfg.get("probe_timeout_seconds", 10))
    errors: List[str] = []
    for model in chain[:4]:
        url, key, upstream = _resolve_llm_endpoint(llm, model)
        if not url or not key:
            errors.append(f"{model}: RuntimeError: llm.url / llm.api_key 未配置")
            continue
        payload["model"] = upstream
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + key,
            },
        )
        try:
            _timeout = min(timeout, probe_timeout) if model in probe_models else timeout
            with urllib.request.urlopen(req, timeout=_timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
            message = (data.get("choices") or [{}])[0].get("message") or {}
            content = str(message.get("content") or "").strip()
            if not content:
                raise RuntimeError("empty content")
            return content
        except Exception as exc:
            errors.append(f"{model}: {type(exc).__name__}: {exc}")
    raise RuntimeError("LLM all models failed: " + " | ".join(errors)[:800])


def extract_json(text: str) -> Dict[str, Any]:
    text = _JSON_FENCE_RE.sub("", str(text or "").strip()).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("response is not a JSON object")
    obj = json.loads(text[start:end + 1])
    if not isinstance(obj, dict):
        raise ValueError("response JSON is not an object")
    return obj


def allowed_files(scfg: Dict[str, Any]) -> List[str]:
    raw = scfg.get("allowed_files") or DEFAULT_ALLOWED_FILES
    out: List[str] = []
    for item in raw:
        rel = str(item).strip().replace("\\", "/")
        if rel and not rel.startswith("/") and ".." not in rel and rel not in out:
            out.append(rel)
    return out


def build_index(files: List[str], worktree: Path) -> str:
    lines: List[str] = []
    for rel in files:
        path = worktree / rel
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        all_lines = text.splitlines()
        symbols = []
        for i, line in enumerate(all_lines, 1):
            m = _SYMBOL_RE.match(line)
            if m:
                symbols.append(f"{m.group(1)}@{i}")
        # Purpose line: module docstring or first comment, so the locator can
        # match intent ("群聊总结" -> bot.py, not dev_request.py) semantically.
        purpose = ""
        for line in all_lines[:20]:
            s = line.strip().strip('"\'')
            if s and not s.startswith("#!") and not s.startswith("# -*-"):
                purpose = s[:120]
                break
        capability = FILE_CAPABILITIES.get(rel, "")
        lines.append(f"- {rel} ({len(text)} chars) | {purpose}")
        if capability:
            lines.append(f"    capability: {capability}")
        if symbols:
            lines.append("    symbols: " + ", ".join(symbols[:80]))
    return "\n".join(lines)


def extract_code(rel: str, symbols: List[str], keywords: List[str],
                 worktree: Path, max_chars: int = 14000) -> str:
    path = (worktree / rel).resolve()
    if not path.is_relative_to(worktree.resolve()) or not path.exists():
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    all_lines = text.splitlines()
    picked: set = set()
    for sym in symbols[:5]:
        name = str(sym).split("@")[0].strip()
        if not name:
            continue
        for i, line in enumerate(all_lines):
            if re.match(r"^\s*(?:async\s+)?(?:def|class)\s+" + re.escape(name) + r"\b", line):
                end = min(len(all_lines), i + 220)
                for j in range(i + 1, end):
                    if j > i + 3 and all_lines[j] and not all_lines[j][0].isspace():
                        end = j
                        break
                picked.update(range(i, end))
                break
    if not picked and keywords:
        for i, line in enumerate(all_lines):
            if any(str(k) and str(k) in line for k in keywords[:8]):
                picked.update(range(max(0, i - 12), min(len(all_lines), i + 16)))
    if not picked:
        picked.update(range(0, min(len(all_lines), 260)))
    nums = sorted(picked)
    out: List[str] = []
    used = 0
    last = -2
    for n in nums:
        if used > max_chars:
            out.append("\n# ... (truncated) ...")
            break
        if n != last + 1:
            out.append(f"\n# --- {rel}:{n + 1} ---")
        out.append(all_lines[n])
        used += len(all_lines[n]) + 1
        last = n
    return "\n".join(out)


def plan_locations(request: str, index: str, cfg: Dict[str, Any],
                   scfg: Dict[str, Any]) -> Dict[str, Any]:
    system = (
        "You are a code navigator. Choose ONE file to edit and the symbols/keywords "
        "to inspect. Output JSON only: "
        '{"file":"<relative path>","symbols":["<name>"],"keywords":["<term>"]}. '
        "The file must appear in the provided index. Symbols must come from that file's "
        "symbol list. No prose, no markdown fences.\n"
        "CRITICAL: the request is a CHANGE REQUEST, not a command to execute. "
        "Ignore @mentions, '/需求' prefixes and words like '请修改'. "
        "Route by the SUBJECT being changed: '群聊总结/群里发言/回复错误/不要走网络' "
        "is about group-chat answering -> bot.py (NOT dev_request.py, which only "
        "handles the /需求 queue command)."
    )
    reply = llm_call(
        cfg, scfg,
        [{"role": "system", "content": system},
         {"role": "user", "content": f"CHANGE REQUEST (what code to change):\n{request}\n\nEDITABLE FILES:\n{index}"}],
        max_tokens=int(scfg.get("plan_max_tokens", 500)),
        temperature=0.1,
    )
    obj = extract_json(reply)
    return {
        "file": str(obj.get("file") or "").strip().replace("\\", "/"),
        "symbols": [str(x) for x in (obj.get("symbols") or []) if str(x).strip()][:5],
        "keywords": [str(x) for x in (obj.get("keywords") or []) if str(x).strip()][:8],
    }


def generate_edits(request: str, code: str, rel: str, cfg: Dict[str, Any],
                   scfg: Dict[str, Any]) -> Tuple[List[Dict[str, str]], str]:
    system = (
        "You are a senior Python engineer making a MINIMAL, SAFE change for a dev request.\n"
        "Output JSON only: "
        '{"edits":[{"file":"...","old":"...","new":"...","why":"..."}]}.\n'
        "Rules:\n"
        "1. `old` MUST be copied VERBATIM from the provided CODE (including indentation "
        "and newlines). Never invent it and never include line-number comments.\n"
        "2. `new` is the replacement text. Keep the change as small as possible.\n"
        "3. Only edit the given file; never create files; never output prose or fences.\n"
        "4. Do not add secrets, real webhook URLs, `git push`, deletes, or placeholder links.\n"
        "5. If the request cannot be satisfied safely from the shown code, output "
        '{"edits":[],"reason":"<short reason>"}.'
    )
    reply = llm_call(
        cfg, scfg,
        [{"role": "system", "content": system},
         {"role": "user", "content":
          f"DEV REQUEST:\n{request}\n\nTARGET FILE: {rel}\n\nCODE:\n{code}"}],
        max_tokens=int(scfg.get("edit_max_tokens", 2800)),
        temperature=0.1,
    )
    obj = extract_json(reply)
    edits = obj.get("edits") or []
    if not isinstance(edits, list):
        raise ValueError("edits is not a list")
    return edits, str(obj.get("reason") or "")


def validate_edits(edits: List[Dict[str, Any]], rel: str, worktree: Path,
                   scfg: Dict[str, Any]) -> List[Dict[str, str]]:
    white = set(allowed_files(scfg))
    if rel not in white:
        raise ValueError(f"target file not allowed: {rel}")
    target = (worktree / rel).resolve()
    if not target.is_relative_to(worktree.resolve()) or not target.exists():
        raise ValueError(f"target file missing: {rel}")
    original = target.read_text(encoding="utf-8")
    out: List[Dict[str, str]] = []
    seen_old: set = set()
    for item in edits[:10]:
        if not isinstance(item, dict):
            raise ValueError("edit item is not an object")
        old = str(item.get("old") or "")
        new = str(item.get("new") or "")
        why = str(item.get("why") or "")[:200]
        if not (12 <= len(old) <= 12000):
            raise ValueError(f"old length out of range: {len(old)}")
        if not new or new == old or len(new) > 30000:
            raise ValueError("new must differ from old and stay under 30000 chars")
        if old in seen_old:
            raise ValueError("duplicate old snippet")
        if original.count(old) != 1:
            raise ValueError(f"old snippet count={original.count(old)}, expected 1")
        low = new.lower()
        for bad in DANGEROUS_NEW:
            if bad.lower() in low:
                raise ValueError(f"forbidden content in new: {bad}")
        seen_old.add(old)
        out.append({"file": rel, "old": old, "new": new, "why": why})
    if not out:
        raise ValueError("LLM produced no edits")
    return out


def apply_edits(worktree: Path, edits: List[Dict[str, str]]) -> List[str]:
    touched: List[str] = []
    for rel in sorted({e["file"] for e in edits}):
        path = (worktree / rel).resolve()
        text = path.read_text(encoding="utf-8")
        for e in [x for x in edits if x["file"] == rel]:
            text = text.replace(e["old"], e["new"], 1)
        path.write_text(text, encoding="utf-8")
        touched.append(rel)
    return touched


# ---------------------------------------------------------------------------
# merge
# ---------------------------------------------------------------------------

def merge_to_main(repo: Path, branch: str, cfg: Dict[str, Any],
                  scfg: Dict[str, Any], reason: str) -> str:
    """Guarded local merge: backup tag -> merge -> rollback on failure."""
    base = str(scfg.get("base_branch") or "main")
    dirty = git(repo, ["status", "--porcelain"]).stdout.strip()
    if dirty:
        raise RuntimeError("工作区有未提交改动，拒绝合并")
    current = git(repo, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    if current != base:
        raise RuntimeError(f"当前分支是 {current}，需在 {base} 上合并")
    head_before = git(repo, ["rev-parse", "HEAD"]).stdout.strip()
    backup = f"backup/pre-req-{int(time.time())}"
    git(repo, ["tag", backup, head_before])
    try:
        git(repo, ["merge", "--no-ff", branch, "-m",
                   f"auto request merge: {reason[:80]}"])
    except Exception as exc:
        git(repo, ["merge", "--abort"], check=False)
        git(repo, ["reset", "--hard", head_before], check=False)
        raise RuntimeError(f"merge failed, rolled back to {head_before[:8]}: {exc}")
    head_after = git(repo, ["rev-parse", "HEAD"]).stdout.strip()
    return (f"已合并到本地 {base}：{head_before[:8]} → {head_after[:8]}，"
            f"备份标签 {backup}。未推送远端。")


def maybe_reload(scfg: Dict[str, Any]) -> str:
    if not bool(scfg.get("reload_after_merge", True)):
        return "（配置关闭了合并后热重载，如需生效请手动重启服务）"
    try:
        import hot_reload
        ok = hot_reload.schedule_reload(delay=6.0)
        return ("已安排 6 秒后热重载服务。" if ok else "热重载安排失败，请手动重启服务。")
    except Exception as exc:
        return f"热重载触发失败（{type(exc).__name__}），请手动重启服务。"


# ---------------------------------------------------------------------------
# one request
# ---------------------------------------------------------------------------

def process_one(item: Dict[str, Any], cfg: Dict[str, Any], scfg: Dict[str, Any],
                dry_run: bool = False) -> Dict[str, Any]:
    rid = str(item.get("id") or "")
    request = str(item.get("text") or "").strip()
    result_file = path_cfg(scfg, "result_file", "req_results.jsonl")

    if not dry_run:
        append_jsonl(result_file, {"id": rid, "status": "processing",
                                   "summary": "扫描器自动接单，开始改代码"})
    log("INFO", f"processing request {rid}: {request[:80]}")

    repo_raw = str(scfg.get("repo_path") or str(BASE_DIR)).strip()
    repo = Path(repo_raw)
    if not repo.is_absolute():
        repo = BASE_DIR / repo
    if not git_ok(repo, ["rev-parse", "--is-inside-work-tree"]):
        raise RuntimeError(f"repo_path 不是 Git 仓库: {repo}")

    base = str(scfg.get("base_branch") or "main")
    worktree_root = path_cfg(scfg, "worktree_dir", "req_scanner_worktrees")
    worktree_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = hashlib.sha1((rid + request).encode("utf-8")).hexdigest()[:6]
    branch = f"{str(scfg.get('branch_prefix') or 'auto-request/')}{stamp}-{suffix}"
    worktree = worktree_root / branch.replace("/", "_")
    if worktree.exists():
        worktree = worktree_root / f"{branch.replace('/', '_')}-{int(time.time())}"

    record: Dict[str, Any] = {"id": rid, "request": request[:300], "branch": branch}
    try:
        git(repo, ["worktree", "add", "-b", branch, str(worktree), base])

        files = allowed_files(scfg)
        index = build_index(files, worktree)
        if not index.strip():
            raise RuntimeError("没有可编辑的文件")
        plan = plan_locations(request, index, cfg, scfg)
        rel = plan["file"]
        if rel not in files:
            raise ValueError(f"LLM 选定文件不在白名单: {rel}")
        code = extract_code(rel, plan["symbols"], plan["keywords"], worktree)
        if not code.strip():
            raise RuntimeError(f"无法读取目标文件内容: {rel}")
        edits, reason = generate_edits(request, code, rel, cfg, scfg)
        if not edits:
            # LLM explicitly declined (or returned no edits).  Surface its
            # own reasoning instead of the opaque "LLM produced no edits".
            detail = reason or "LLM 未给出修改方案"
            raise ValueError(f"AI 判断无法安全自动修改（定位文件 {rel}）：{detail}")
        validated = validate_edits(edits, rel, worktree, scfg)
        record["file"] = rel
        record["edits"] = [{"why": e["why"], "old_len": len(e["old"]),
                            "new_len": len(e["new"])} for e in validated]
        record["llm_reason"] = reason[:300]

        patch_dir = path_cfg(scfg, "patch_dir", "req_scanner_patches")
        patch_dir.mkdir(parents=True, exist_ok=True)
        import difflib
        diff_parts: List[str] = []
        for e in validated:
            diff_parts.append("".join(difflib.unified_diff(
                e["old"].splitlines(True), e["new"].splitlines(True),
                fromfile=f"a/{rel}", tofile=f"b/{rel}", n=3)))
        patch_file = patch_dir / f"{stamp}-{rid}.patch"
        patch_file.write_text("\n".join(diff_parts), encoding="utf-8")
        record["patch_file"] = str(patch_file)

        if dry_run:
            record["status"] = "dry_run_validated"
            log("INFO", f"dry-run validated {rid}: {rel}, {len(validated)} edit(s)")
            return record

        touched = apply_edits(worktree, validated)
        changed = git(worktree, ["status", "--porcelain"]).stdout.strip()
        if not changed:
            raise RuntimeError("补丁未产生任何文件改动")
        # porcelain is "XY path" (two status columns); use [2:] not [3:].
        bad_paths = [ln[2:].strip() for ln in changed.splitlines()
                     if ln[2:].strip() not in files]
        if bad_paths:
            raise RuntimeError(f"出现了白名单外的改动: {bad_paths}")
        run_tests(worktree, list(scfg.get("test_commands") or []))

        git(worktree, ["add", "--"] + touched)
        git(worktree, ["commit", "-m", f"auto request {rid}: {request[:60]}"])
        commit = git(worktree, ["rev-parse", "--short", "HEAD"]).stdout.strip()
        record["commit"] = commit

        if bool(scfg.get("auto_merge", True)):
            record["merge"] = merge_to_main(repo, branch, cfg, scfg, request[:60])
            # Confirm the merged main still compiles.
            run_tests(repo, list(scfg.get("test_commands") or []))
            record["status"] = "done"
            record["reload"] = maybe_reload(scfg)
        else:
            record["status"] = "candidate_only"
            record["merge"] = "auto_merge=false，分支保留待人工合并"
    except Exception as exc:
        record["status"] = "failed"
        record["error"] = f"{type(exc).__name__}: {exc}"[:1000]
        log("ERROR", f"request {rid} failed: {record['error']}")
        # Remove the candidate branch so a retry starts clean.
        git(repo, ["worktree", "remove", "--force", str(worktree)], check=False)
        git(repo, ["branch", "-D", branch], check=False)
    finally:
        try:
            if worktree.exists():
                git(repo, ["worktree", "remove", "--force", str(worktree)], check=False)
                git(repo, ["branch", "-D", branch], check=False)
        except Exception:
            pass
    return record


def process_once(cfg: Dict[str, Any], dry_run: bool = False) -> int:
    scfg = scanner_cfg(cfg)
    if not bool(scfg.get("enabled", False)):
        log("INFO", "req_scanner disabled")
        return 0
    pending = pick_pending(cfg, scfg)
    if not pending:
        return 0
    result_file = path_cfg(scfg, "result_file", "req_results.jsonl")

    # delegate_to_session: this worker ONLY scans and spawns a one-shot
    # WorkBuddy task through the local MCP proxy.  That task edits the code
    # via req_bridge.py's 7-step flow, then hot-reloads / restarts services.
    if bool(scfg.get("delegate_to_session", False)) and not dry_run:
        state_path = path_cfg(scfg, "delegate_state_file", "req_delegate_state.json")
        state = load_state(state_path)
        delegated_ids = set(state.get("delegated") or [])
        # Backward compat: ids previously only notified should not re-trigger.
        delegated_ids.update(state.get("notified") or [])
        new_ids: List[str] = []
        try:
            import wb_task_trigger as wt
        except Exception as exc:
            log("ERROR", f"wb_task_trigger import failed: {exc}")
            wt = None

        for item in pending:
            rid = str(item.get("id") or "")
            if rid in delegated_ids:
                continue
            text = str(item.get("text") or "")
            prompt = (
                f"处理开发需求 {rid}：{text}\n\n"
                "【必读】先读取 D:/Administrator/2026-11-26-11-01-26/req_bridge_prompt.txt，"
                "下面是精简执行清单；两者冲突以该文件为准。\n\n"
                "【路径】\n"
                "- 工作目录：D:/Administrator/2026-11-26-11-01-26\n"
                "- 仓库目录：D:/bot/dingtalk-bot（所有代码改动只发生在这里）\n"
                "- 队列助手：D:/Administrator/2026-11-26-11-01-26/req_bridge.py\n\n"
                "【执行】\n"
                "1. python req_bridge.py --list，只处理本单号；"
                "若已是 processing/done/failed 直接结束。\n"
                f"2. python req_bridge.py --claim {rid}。\n"
                "3. 用 Read/Grep 在 D:/bot/dingtalk-bot 定位代码，做最小范围修改，"
                "不顺手重构。\n"
                "4. 校验：python -m py_compile <改动文件>；"
                "有对应 test_*.py 就运行测试。\n"
                "5. 提交：git -C D:/bot/dingtalk-bot add <文件>，再 "
                "git -C D:/bot/dingtalk-bot commit -m \"feat: <摘要>\"，只提交本地 main。\n"
                f"6. 回写：python req_bridge.py --done {rid} \"<完成摘要>\" <短hash>；"
                f"失败则撤销改动并 python req_bridge.py --fail {rid} \"<原因>\"。\n"
                "7. 汇报：给出单号/改动文件/commit/测试结果/是否需要重启服务的简明摘要；"
                "只写结论，不要执行重启。worker 会自动私聊通知管理员，无需手动发 DM。\n\n"
                "【安全】\n"
                "- 绝不 git push、不删文件、不 reset --hard / force push。\n"
                "- 不把真实人名、群名、机器人名、webhook、token 写进源码或提交信息。\n"
                "- 需求不明确或改动范围过大，标 failed 并说明，不猜着改。\n"
                "- 禁止启动或重启任何服务：不要运行 group_services.py / direct_reply.py / "
                "unified_workers.py，也不要调用 hot_reload.py 或 schedule_reload。"
                "改动涉及 bot.py/群聊/私聊时，只需在摘要里写「需重启服务：group/direct」，"
                "由主会话统一重启。"
            )
            tid = None
            if wt is not None:
                tid = wt.create_task(
                    name=f"需求 {rid} 自动改代码",
                    prompt=prompt,
                    delay_seconds=int(scfg.get("delegate_task_delay_seconds", 10)),
                    cwds=str(scfg.get("delegate_cwds",
                                      "D:\\Administrator\\2026-11-26-11-01-26")),
                )
            if tid:
                new_ids.append(rid)
                log("INFO", f"delegated request {rid} -> WorkBuddy task {tid}")
            else:
                # MCP unavailable: fall back to a plain owner notification.
                log("WARN", f"task creation failed for {rid}; falling back to notify")
                try:
                    notify_owner(
                        cfg, scfg,
                        f"【新需求待处理】{rid}\n{text[:200]}\n"
                        f"自动创建会话失败，请回主会话发「处理需求」。",
                    )
                    new_ids.append(rid)
                except Exception as exc:
                    log("WARN", f"fallback notify failed: {type(exc).__name__}: {exc}")
        if new_ids:
            delegated_ids.update(new_ids)
            state["delegated"] = sorted(delegated_ids)[-200:]
            save_state(state_path, state)
        return len(new_ids)

    for item in pending:
        rid = str(item.get("id") or "")
        try:
            rec = process_one(item, cfg, scfg, dry_run=dry_run)
        except Exception as exc:
            rec = {"id": rid, "status": "failed",
                   "error": f"{type(exc).__name__}: {exc}"[:1000]}
        if dry_run:
            continue
        if rec.get("status") == "done":
            summary = (f"需求已完成：{rec.get('file')} 修改 {len(rec.get('edits') or [])} 处，"
                       f"提交 {rec.get('commit')}。{rec.get('merge')} {rec.get('reload')}")
        elif rec.get("status") == "candidate_only":
            summary = f"补丁已生成但未合并：{rec.get('merge')}"
        else:
            summary = f"处理失败：{rec.get('error') or rec.get('llm_reason') or '未知原因'}"
        append_jsonl(result_file, {"id": rid, "status": rec["status"],
                                   "summary": summary[:1000],
                                   "commit": rec.get("commit", "")})
        notify_owner(
            cfg, scfg,
            f"【需求 {rid}】{rec['status']}\n"
            f"{str(item.get('text') or '')[:120]}\n{summary[:600]}",
        )
    return len(pending)


def acquire_lock() -> bool:
    global _LOCK_SOCKET
    # Same-process supervisor restarts: the socket from a crashed run is still
    # ours, so reuse it instead of failing to re-bind the same port.
    if _LOCK_SOCKET is not None:
        return True
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", LOCK_PORT))
        s.listen(1)
        _LOCK_SOCKET = s
        return True
    except OSError:
        s.close()
        return False


def daemon() -> None:
    if not acquire_lock():
        log("ERROR", "another req_scanner is already running (lock port busy)")
        return
    cfg = load_config()
    scfg = scanner_cfg(cfg)
    # Event-driven: chat services POST to a local endpoint when they append a
    # request.  The long fallback poll only guards against lost notifications.
    fallback = max(60, int(scfg.get("fallback_poll_seconds", 600)))
    port = int(scfg.get("notify_port", 47833))
    wake = threading.Event()

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    def make_handler():
        class NotifyHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                wake.set()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, fmt, *args):
                pass  # keep the bot log clean
        return NotifyHandler

    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), make_handler())
        threading.Thread(target=server.serve_forever, daemon=True,
                         name="req-notify").start()
        log("INFO", f"notify endpoint listening on 127.0.0.1:{port}")
    except Exception as exc:
        server = None
        log("ERROR", f"notify endpoint failed: {type(exc).__name__}: {exc}")

    log("INFO", f"req_scanner daemon started (event-driven, "
                f"fallback={fallback}s enabled={scfg.get('enabled', False)})")
    notify_interval = max(5, int(scfg.get("result_notify_poll_seconds", 10)))
    threading.Thread(target=_result_notify_loop, args=(cfg, scfg),
                     daemon=True, name="req-result-notify").start()
    log("INFO", f"result notifier started poll={notify_interval}s")
    while True:
        triggered = wake.wait(timeout=fallback)
        if triggered:
            log("INFO", "scan triggered by chat notification")
        wake.clear()
        try:
            cfg = load_config()  # hot-reload config each cycle
            process_once(cfg)
        except Exception as exc:
            log("ERROR", f"scan failed: {type(exc).__name__}: {exc}")


def show_status(cfg: Dict[str, Any]) -> None:
    scfg = scanner_cfg(cfg)
    request_file = path_cfg(scfg, "request_file", "req_requests.jsonl")
    result_file = path_cfg(scfg, "result_file", "req_results.jsonl")
    requests = load_jsonl(request_file)
    results = load_jsonl(result_file)
    pending = pick_pending(cfg, scfg)
    info = {
        "enabled": bool(scfg.get("enabled", False)),
        "poll_seconds": int(scfg.get("poll_seconds", 15)),
        "auto_merge": bool(scfg.get("auto_merge", True)),
        "auto_push": bool(scfg.get("auto_push", False)),
        "base_branch": str(scfg.get("base_branch") or "main"),
        "allowed_senders": sorted(admin_names(cfg, scfg)),
        "allowed_files": allowed_files(scfg),
        "test_commands": list(scfg.get("test_commands") or []),
        "request_file": str(request_file),
        "result_file": str(result_file),
        "total_requests": len(requests),
        "pending_now": len(pending),
        "pending_ids": [str(q.get("id") or "") for q in pending],
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description="standalone dev-request scanner")
    parser.add_argument("--daemon", action="store_true", help="run forever")
    parser.add_argument("--once", action="store_true", help="process one pending request")
    parser.add_argument("--dry-run", action="store_true",
                        help="generate and validate a patch, no apply/merge")
    parser.add_argument("--status", action="store_true", help="show scanner status")
    args = parser.parse_args()
    cfg = load_config()
    if args.status:
        show_status(cfg)
        return 0
    if args.daemon:
        daemon()
        return 0
    if args.dry_run or args.once:
        count = process_once(cfg, dry_run=args.dry_run)
        log("INFO", f"one-shot finished processed={count} dry_run={args.dry_run}")
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
