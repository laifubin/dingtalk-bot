#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OA approval helper: list pending items, approve/reject by explicit reply,
and notify the owner when a NEW approval arrives.

Safety rules:
- Source code contains no real person / process / group names.  All identities
  come from config.json (query_whitelist / direct_reply / oa_approval).
- This module NEVER approves or rejects automatically.  A write command is
  issued only after the owner explicitly replies with 同意/驳回 and a valid
  item number from a freshly fetched /审批 snapshot.
- The watcher seeds a baseline on first run, so approvals that already exist
  when the feature is deployed are not treated as "new".
"""
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime

import bot as g

try:
    import dws_direct as _dws_direct
except Exception:
    _dws_direct = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CFG = g.CFG
AP = CFG.get("oa_approval") or {}
DR = CFG.get("direct_reply") or {}

ENABLED = bool(AP.get("enabled", True))
LIST_CMD = str(AP.get("list_command", "/审批"))
APPROVE_WORDS = tuple(AP.get("approve_words") or ["同意", "通过", "批准"])
REJECT_WORDS = tuple(AP.get("reject_words") or ["驳回", "拒绝", "不同意"])
DRY_RUN = bool(AP.get("dry_run", False))
MAX_ITEMS = int(AP.get("max_items", 20))
POLL_SECONDS = float(AP.get("poll_seconds", 60))
INITIAL_DELAY = float(AP.get("initial_delay_seconds", 20))
STATE_PATH = os.path.join(BASE_DIR, AP.get("state_file") or "oa_approval_state.json")
SEEN_PATH = os.path.join(BASE_DIR, AP.get("seen_file") or "oa_approval_seen.json")
SEEN_CAP = int(AP.get("seen_cap", 500))
SCOPE_CAP = int(AP.get("scope_cap", 20))

ADMIN_IDS = {str(x).strip() for x in (AP.get("admins") or []) if str(x).strip()}
ADMIN_NAMES = {str(x).strip() for x in (AP.get("admin_names") or []) if str(x).strip()}
for _n in (CFG.get("query_whitelist") or []):
    _n = str(_n).strip()
    if _n and not _n.startswith("DiS"):
        ADMIN_NAMES.add(_n)
SELF_ID = str(DR.get("self_open_dingtalk_id") or "").strip()
NOTIFY_ID = str(AP.get("notify_open_dingtalk_id") or SELF_ID).strip()

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
# The unit suffix (号/条/项) is ONLY consumed when it is a standalone token.
# Otherwise "驳回 1 项目紧急请勿休假" would lose the leading 项 of 项目.
_ACTION_RE = re.compile(
    r"^\s*(" + "|".join(re.escape(w) for w in (APPROVE_WORDS + REJECT_WORDS))
    + r")\s*(?:第)?\s*([0-9０-９一二三四五六七八九十]+)?\s*"
      r"(?:(?:号|条|项)(?=\s|$))?\s*(.*)$"
)


def _log(level, msg):
    try:
        g.log(level, msg)
    except Exception:
        print(f"[oa_approval][{level}] {msg}", flush=True)


def _dws_json(args, timeout=45):
    """Call dws with a list (shell=False) and parse JSON robustly.

    Windows dws is a .cmd shim; passing a list with shell=False avoids the
    quote-mangling that broke earlier JSON arguments.
    """
    flags = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    full = [str(a) for a in args]
    if _dws_direct is not None:
        qcfg = CFG.get("query") or {}
        cmd, kw, _ = _dws_direct.build_cmd(
            full,
            scope=str(qcfg.get("dws_direct_scope", "read") or "read"),
            node_override=str(qcfg.get("dws_direct_node", "") or ""),
            js_override=str(qcfg.get("dws_direct_js", "") or ""),
            legacy_list=True, legacy_kwargs=flags,
        )
    else:
        dws = g.shutil.which("dws") if hasattr(g, "shutil") else None
        cmd, kw = [dws or "dws"] + full, flags
    def _once():
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", timeout=timeout,
            **kw
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode != 0:
            raise RuntimeError(f"dws rc={proc.returncode}: {err[:300] or out[:300]}")
        try:
            data = json.loads(out)
        except Exception:
            raise RuntimeError(f"bad dws json: {out[:300] or err[:300]}")
        # Some dws commands report business errors with rc=0.
        if isinstance(data, dict):
            code = data.get("errorCode", data.get("errcode", 0))
            try:
                code = int(code or 0)
            except (TypeError, ValueError):
                code = 0
            if code not in (0, 200):
                raise RuntimeError(f"dws business error: {str(data)[:300]}")
            if data.get("success") is False and not data.get("result"):
                raise RuntimeError(f"dws not success: {str(data)[:300]}")
        return data

    # Detached workers still see an occasional rc=5 with empty output even on
    # the direct node entry (scheduler.py has the same observation).  Retry
    # only that transient class; business errors must surface immediately.
    last = None
    for attempt in range(3):
        try:
            return _once()
        except RuntimeError as exc:
            last = exc
            if "rc=5" in str(exc) and attempt < 2:
                _log("WARN", f"dws rc=5 transient (attempt {attempt + 1}/3), retrying")
                time.sleep(0.8 * (attempt + 1))
                continue
            raise
    raise last


def _read_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, obj):
    try:
        g.atomic_write_json(path, obj)
    except Exception:
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)


def is_admin(sender="", sender_id=""):
    sid = str(sender_id or "").strip()
    name = str(sender or "").strip()
    if sid and (sid in ADMIN_IDS or sid == SELF_ID or sid == NOTIFY_ID):
        return True
    return bool(name and name in ADMIN_NAMES)


def _clean_html(text):
    s = str(text or "")
    s = re.sub(r"<br\s*/?>", "；", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", s).strip(" ；;")


def _fmt_time(ms):
    try:
        v = int(ms)
        if v > 10_000_000_000:
            v //= 1000
        return datetime.fromtimestamp(v).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def list_pending():
    """Return normalised pending approval items (read-only)."""
    data = _dws_json([
        "oa", "approval", "list-pending",
        "--limit", str(MAX_ITEMS), "--page", "1", "--format", "json",
    ])
    result = data.get("result") or {}
    values = result.get("values")
    if values is None:
        values = result.get("list") or result.get("items") or []
    out = []
    for v in values:
        if not isinstance(v, dict):
            continue
        iid = str(v.get("processInstanceId") or v.get("instanceId") or "").strip()
        if not iid:
            continue
        out.append({
            "id": iid,
            "title": str(v.get("title") or "审批申请").strip(),
            "originator": str(v.get("originatorName") or "").strip(),
            "create_time": _fmt_time(v.get("processCreateTime") or v.get("createTime")),
            "form": _clean_html(v.get("formMassage") or v.get("formMessage") or ""),
            "url": str(v.get("url") or "").strip(),
            "task_id": str(v.get("taskId") or "").strip(),
            "status": str(v.get("status") or "RUNNING").strip(),
        })
    return out[:MAX_ITEMS]


def _short_id(item_id):
    return str(item_id or "")[-8:]


def format_list(items, with_usage=True):
    if not items:
        return "当前没有待你处理的审批。"
    lines = [f"待你审批（{len(items)}）："]
    for i, it in enumerate(items, 1):
        lines.append(f"{i}. {it.get('title') or '审批申请'}")
        meta = []
        if it.get("originator"):
            meta.append(f"发起人：{it['originator']}")
        if it.get("create_time"):
            meta.append(f"发起：{it['create_time']}")
        if meta:
            lines.append("   " + " ｜ ".join(meta))
        if it.get("form"):
            lines.append("   " + it["form"][:180])
        lines.append(f"   编号：{_short_id(it.get('id'))}")
    if with_usage:
        lines.append("")
        lines.append("回复「同意 1」或「驳回 1 原因」；也可说 /审批 刷新列表。")
    return "\n".join(lines)


def format_notification(item):
    lines = [
        "【新审批待处理】",
        item.get("title") or "审批申请",
    ]
    if item.get("originator"):
        lines.append(f"发起人：{item['originator']}")
    if item.get("create_time"):
        lines.append(f"发起时间：{item['create_time']}")
    if item.get("form"):
        lines.append(f"内容：{item['form'][:180]}")
    lines.append(f"编号：{_short_id(item.get('id'))}")
    lines.append("回复「/审批」查看并操作：同意 编号 / 驳回 编号 原因。")
    return "\n".join(lines)


def save_snapshot(scope, items):
    state = _read_json(STATE_PATH, {})
    if not isinstance(state, dict):
        state = {}
    state[str(scope or "default")] = {
        "ts": time.time(),
        "items": [{"index": i, **it} for i, it in enumerate(items, 1)],
    }
    for k in list(state.keys())[:-SCOPE_CAP]:
        state.pop(k, None)
    _write_json(STATE_PATH, state)


def load_snapshot(scope):
    state = _read_json(STATE_PATH, {})
    if not isinstance(state, dict):
        return []
    entry = state.get(str(scope or "default")) or {}
    return list(entry.get("items") or [])


def _cn_to_int(token):
    token = str(token or "").strip().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if token.isdigit():
        return int(token)
    if token == "十":
        return 10
    if token.startswith("十"):
        return 10 + _CN_DIGITS.get(token[1:], 0)
    if "十" in token:
        a, b = token.split("十", 1)
        return _CN_DIGITS.get(a, 1) * 10 + _CN_DIGITS.get(b, 0)
    return _CN_DIGITS.get(token)


def parse_action(raw):
    """Return (kind, index_or_token, remark) or None."""
    m = _ACTION_RE.match(str(raw or ""))
    if not m:
        return None
    word, token, remark = m.group(1), m.group(2), (m.group(3) or "").strip()
    kind = "approve" if word in APPROVE_WORDS else "reject"
    idx = _cn_to_int(token) if token else None
    return kind, (idx if idx is not None else (token or "")), remark


def _resolve_item(items, token):
    if isinstance(token, int):
        if 1 <= token <= len(items):
            return items[token - 1]
        return None
    key = str(token or "").strip().lower()
    if not key:
        return items[0] if len(items) == 1 else None
    for it in items:
        if str(it.get("id") or "").lower().startswith(key) or _short_id(it.get("id")).lower().startswith(key):
            return it
    return None


def _mark_seen(item_ids):
    seen = _read_json(SEEN_PATH, [])
    if not isinstance(seen, list):
        seen = []
    for iid in item_ids:
        if iid and iid not in seen:
            seen.append(iid)
    _write_json(SEEN_PATH, seen[-SEEN_CAP:])


def act(scope, action, operator=""):
    """Execute an explicit approve/reject.  Never called by the watcher."""
    kind, token, remark = action
    items = load_snapshot(scope)
    if not items:
        return "请先回复 /审批 获取待办列表，再操作。"
    item = _resolve_item(items, token)
    if not item:
        if not token and len(items) > 1:
            return f"当前有 {len(items)} 条待审批，请写明编号，例如「同意 1」。"
        return "没找到对应编号，请回复 /审批 刷新列表。"
    iid = str(item.get("id") or "").strip()
    if not iid:
        return "该审批缺少实例 ID，无法操作，请在 OA 里处理。"

    # Re-check live pending state before any write action.
    live = {str(x.get("id")): x for x in list_pending()}
    if iid not in live:
        return "该审批已不在待办列表，可能已被处理，未执行操作。"

    task_id = str(live[iid].get("task_id") or item.get("task_id") or "").strip()
    if not task_id:
        try:
            td = _dws_json(["oa", "approval", "tasks", "--instance-id", iid])
            tasks = ((td.get("result") or {}).get("taskIdList") or [])
            if tasks:
                task_id = str(tasks[0].get("taskId") or "").strip()
        except Exception as exc:
            return f"查询审批任务 ID 失败，未执行操作：{type(exc).__name__}: {exc}"
    if not task_id:
        return "没查到待办 taskId，未执行操作。"

    verb = "同意" if kind == "approve" else "驳回"
    if not remark:
        remark = "同意" if kind == "approve" else "不同意"
    if DRY_RUN:
        return (f"[预览] 将对审批 {_short_id(iid)} 执行{verb}，"
                f"意见：{remark}。未实际提交。")

    cmd = "approve" if kind == "approve" else "reject"
    try:
        _dws_json([
            "oa", "approval", cmd,
            "--instance-id", iid, "--task-id", task_id,
            "--remark", remark, "--yes", "-f", "json",
        ])
    except Exception as exc:
        return f"{verb}失败：{type(exc).__name__}: {exc}"
    _mark_seen([iid])
    state = _read_json(STATE_PATH, {})
    if isinstance(state, dict):
        entry = state.get(str(scope or "default")) or {}
        kept = [x for x in (entry.get("items") or []) if str(x.get("id")) != iid]
        for i, x in enumerate(kept, 1):
            x["index"] = i
        entry["items"] = kept
        state[str(scope or "default")] = entry
        _write_json(STATE_PATH, state)
    return f"已{verb}审批 {_short_id(iid)}（{item.get('title') or '审批申请'}）"


def _load_seen():
    seen = _read_json(SEEN_PATH, [])
    return set(str(x) for x in seen) if isinstance(seen, list) else set()


def poll_once(send_fn):
    """Check for NEW pending approvals and DM the owner.  No write actions."""
    items = list_pending()
    ids = [str(x.get("id")) for x in items if x.get("id")]
    seen = _load_seen()
    if not seen:
        # First run: existing approvals (including test items) are baseline only.
        _mark_seen(ids)
        _log("INFO", f"oa_approval baseline seeded count={len(ids)} (no notification)")
        return 0
    new_items = [x for x in items if str(x.get("id")) not in seen]
    sent = 0
    for it in new_items:
        try:
            send_fn(format_notification(it))
            sent += 1
            _mark_seen([str(it.get("id"))])
        except Exception as exc:
            _log("WARN", f"approval notify failed id={_short_id(it.get('id'))}: {exc}")
    if new_items:
        _log("INFO", f"oa_approval new={len(new_items)} notified={sent}")
    return sent


def start_watcher(send_fn):
    """Start the background notification loop.  Call once from direct_reply."""
    if not ENABLED:
        return None
    if not NOTIFY_ID:
        _log("WARN", "oa_approval watcher disabled: no notify_open_dingtalk_id")
        return None

    def loop():
        if INITIAL_DELAY > 0:
            time.sleep(INITIAL_DELAY)
        while True:
            try:
                poll_once(send_fn)
            except Exception as exc:
                _log("WARN", f"oa_approval poll failed: {type(exc).__name__}: {exc}")
            time.sleep(max(10, POLL_SECONDS))

    th = threading.Thread(target=loop, daemon=True, name="oa-approval-watcher")
    th.start()
    _log("INFO", f"oa_approval watcher started poll={POLL_SECONDS:.0f}s "
                 f"initial_delay={INITIAL_DELAY:.0f}s dry_run={DRY_RUN}")
    return th
