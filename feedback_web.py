#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Web-based reply feedback: list, detail, 1-5 star scoring.

Local mode (default):
    Reads reply_feedback.jsonl directly. Scores are appended to
    feedback_web_scores.jsonl. When the score is <= 3, or tags/note were
    supplied, a ``kind=feedback`` row is also written to reply_feedback.jsonl
    so the existing auto-fix watcher picks it up.

Public mode (--public):
    Serves a JSON snapshot and stores submitted scores in its own file.
    Use --export locally and POST /api/ingest to refresh the public site;
    GET /api/scores and /api/statuses on the public site pull scores and
    processing statuses back for local import.

Processing statuses are 未处理 / 已处理 / 无需处理, stored in
feedback_web_status.jsonl and filterable from the list page.

Standard library only.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

BASE_DIR = Path(__file__).resolve().parent
CFG_PATH = BASE_DIR / "config.json"
CFG = json.loads(CFG_PATH.read_text(encoding="utf-8")) if CFG_PATH.exists() else {}
WEB_CFG = CFG.get("feedback_web") or {}

LEDGER = BASE_DIR / str((CFG.get("reply_feedback") or {}).get("ledger_file", "reply_feedback.jsonl"))
SCORE_FILE = BASE_DIR / str(WEB_CFG.get("score_file", "feedback_web_scores.jsonl"))
STATUS_FILE = BASE_DIR / str(WEB_CFG.get("status_file", "feedback_web_status.jsonl"))
SNAPSHOT = BASE_DIR / str(WEB_CFG.get("snapshot_file", "feedback_web_snapshot.json"))
LOG_FILE = BASE_DIR / "feedback_web.log"
PORT = int(WEB_CFG.get("port", 47834))
BIND = str(WEB_CFG.get("bind", "127.0.0.1"))
TOKEN = str(WEB_CFG.get("token", "") or "")
INGEST_TOKEN = str(WEB_CFG.get("ingest_token", "") or "")
FEEDBACK_SENDER = str(WEB_CFG.get("feedback_sender", "管理员") or "管理员")
MAX_ITEMS = max(1, min(5000, int(WEB_CFG.get("max_items", 2000))))
PAGE_SIZE = max(10, min(200, int(WEB_CFG.get("page_size", 50))))
LOCK = threading.Lock()

TAGS = [
    "跑题", "理解错", "编造", "事实错", "缺证据", "数据错",
    "太长", "太短", "排版乱", "表达不清",
    "执行失败", "没做完", "语气差", "态度敷衍", "其他",
]
TAG_CATEGORY = {
    "编造": "factual", "事实错": "factual", "缺证据": "factual", "数据错": "factual",
    "跑题": "understanding", "理解错": "understanding",
    "太长": "expression", "太短": "expression", "排版乱": "expression",
    "表达不清": "expression",
    "执行失败": "execution", "没做完": "execution",
    "语气差": "tone", "态度敷衍": "tone",
    "其他": "general",
}
STATUS_LABELS = {"pending": "未处理", "done": "已处理", "skip": "无需处理"}
PUBLIC_MODE = False


def normalise_status(value: Any) -> str:
    st = str(value or "pending")
    return st if st in STATUS_LABELS else "pending"


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except ValueError:
            continue
    return out


def _append_jsonl(path: Path, item: Dict[str, Any]) -> None:
    with LOCK:
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")


def _load_snapshot() -> List[Dict[str, Any]]:
    if not SNAPSHOT.exists():
        return []
    try:
        data = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        return [x for x in (data.get("items") or []) if isinstance(x, dict)]
    except Exception as exc:
        log(f"snapshot load failed: {exc}")
        return []


def _score_index() -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for item in _load_jsonl(SCORE_FILE):
        if item.get("kind") != "web_score":
            continue
        rid = str(item.get("reply_msg_id") or "")
        if rid:
            out[rid] = item  # last write wins
    return out


def _status_index() -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for item in _load_jsonl(STATUS_FILE):
        if item.get("kind") != "web_status":
            continue
        rid = str(item.get("reply_msg_id") or "")
        if rid:
            out[rid] = item  # last write wins
    return out


def mark_status(reply_id: str, status: str, source: str = "code") -> bool:
    """Mark a reply's processing status from code (not from the browser).

    ``已处理`` is reserved for successful automated processing; the web UI
    can only set ``未处理`` / ``无需处理``.
    """
    sid = str(reply_id or "")
    st = normalise_status(status)
    if not sid:
        return False
    if _status_index().get(sid, {}).get("status") == st:
        return False
    record = {
        "kind": "web_status",
        "ts": time.time(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "reply_msg_id": sid,
        "status": st,
        "source": str(source or "code"),
    }
    _append_jsonl(STATUS_FILE, record)
    log(f"status marked sid={sid} status={st} source={record['source']}")
    return True


def load_replies() -> List[Dict[str, Any]]:
    """Reply list, newest first. Public mode serves the snapshot instead."""
    statuses = _status_index()
    if PUBLIC_MODE:
        items = list(_load_snapshot())
        scores = _score_index()
        for it in items:
            rid = str(it.get("id") or "")
            sc = scores.get(rid, {})
            it["score"] = sc.get("score")
            it["score_tags"] = sc.get("tags") or []
            it["score_note"] = sc.get("note") or ""
            it["status"] = normalise_status(statuses.get(rid, {}).get("status"))
        items.sort(key=lambda x: float(x.get("ts") or 0), reverse=True)
    else:
        scores = _score_index()
        answers = _load_answer_meta()
        intents = load_intent_meta()
        items = []
        for row in _load_jsonl(LEDGER):
            if row.get("kind") != "reply":
                continue
            mid = str(row.get("incoming_msg_id") or "")
            meta = answers.get(mid, {})
            sc = scores.get(mid, {})
            im = intents.get(mid, {})
            items.append({
                "id": mid or str(row.get("ts") or ""),
                "ts": float(row.get("ts") or 0),
                "time": str(row.get("time") or ""),
                "question": str(row.get("incoming") or ""),
                "answer": str(row.get("reply") or ""),
                "intent": str(im.get("type") or meta.get("intent") or ""),
                "confidence": im.get("confidence"),
                "low_conf": im.get("low_conf", False),
                "intent_words": str(im.get("words") or ""),
                "model": str(meta.get("model") or ""),
                "sender": str(row.get("sender") or ""),
                "conversation_id": str(row.get("conversation_id") or ""),
                "score": sc.get("score"),
                "score_tags": sc.get("tags") or [],
                "score_note": sc.get("note") or "",
                "status": normalise_status(statuses.get(mid, {}).get("status")),
            })
        items.sort(key=lambda x: x["ts"], reverse=True)
    return items[:MAX_ITEMS]


def load_intent_meta() -> Dict[str, Dict[str, Any]]:
    """Parse INTENT_LOG.txt -> {msg_id: {type, confidence, low_conf, words}}.

    Log format (one line per classification):
      [12-10 09:40] @助手 | sender | raw | chat | conf=0.7 | words | id=msgXXX |
    """
    path = BASE_DIR / "INTENT_LOG.txt"
    out: Dict[str, Dict[str, Any]] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 6:
                continue
            conf = 0.0
            for part in parts:
                if part.startswith("conf="):
                    conf = float(part[5:].strip())
                    break
            msg_id = ""
            for part in parts:
                if part.startswith("id="):
                    msg_id = part[3:].strip()
                    break
            if not msg_id:
                continue
            out[msg_id] = {
                "type": parts[3] if len(parts) > 3 else "",
                "confidence": conf,
                "low_conf": conf < float(CFG.get("intent_context", {}).get("confidence_threshold", 0.5)),
                "words": parts[5] if len(parts) > 5 else "",
                "sender": parts[1] if len(parts) > 1 else "",
            }
        except (ValueError, IndexError):
            continue
    return out


def _load_answer_meta() -> Dict[str, Dict[str, Any]]:
    path = BASE_DIR / "answer_log.jsonl"
    out: Dict[str, Dict[str, Any]] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
            mid = str(row.get("msg_id") or "")
            if mid:
                out[mid] = row
        except ValueError:
            continue
    return out


def classify(reason: str):
    """Reuse bot.py classification when available, else a local fallback."""
    try:
        import bot as g
        return g.classify_feedback(reason)
    except Exception:
        text = str(reason or "")
        if any(k in text for k in ("编造", "事实错", "缺证据", "性别", "数据")):
            return "factual", "内容准确性", "回答前先核实事实、数据与来源；不确定就直说，不编造。"
        if any(k in text for k in ("跑题", "理解", "答非所问")):
            return "understanding", "理解偏差", "先复述确认用户真正问的对象与意图。"
        if any(k in text for k in ("太长", "太短", "表达")):
            return "expression", "表达不清", "结论先行，去掉铺垫和重复；按要点分条。"
        if any(k in text for k in ("语气", "态度")):
            return "tone", "语气态度", "用自然友善的群聊语气接话。"
        return "general", "未说明原因", "先确认用户真正要什么，给出可核查的结论。"


def save_score(record: Dict[str, Any], *, write_score: bool = True) -> None:
    """Persist a web score; in local mode also feed the auto-fix chain.

    Auto-fix triggers when any of these is true:
      * score <= 3
      * evaluation tags were selected
      * a free-text note was written
    """
    if write_score:
        _append_jsonl(SCORE_FILE, record)
    if PUBLIC_MODE:
        return
    score = int(record.get("score") or 0)
    tags = [str(x) for x in (record.get("tags") or [])]
    reason = str(record.get("note") or "").strip()
    triggers = []
    if score <= 3:
        triggers.append("score<=3")
    if tags:
        triggers.append("tags")
    if reason:
        triggers.append("note")
    if not triggers:
        return
    reason_text = "；".join(tags + ([reason] if reason else []))
    if not reason_text:
        reason_text = f"网页评分 {score} 分，未填写具体理由"
    code, label, advice = classify(reason_text)
    origin = record.get("source_public_id") or record.get("id") or int(time.time())
    feedback = {
        "kind": "feedback",
        "ts": time.time(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "conversation_id": str(record.get("conversation_id") or ""),
        "sender": FEEDBACK_SENDER,
        "message_id": f"web-score-{origin}",
        "reason": reason_text,
        "category": code,
        "category_label": label,
        "advice": advice,
        "question": str(record.get("question") or ""),
        "reply_preview": str(record.get("answer") or "")[:300],
        "reply_msg_id": str(record.get("reply_msg_id") or ""),
        "web_score": score,
        "web_tags": tags,
        "applied_count": 0,
    }
    _append_jsonl(LEDGER, feedback)
    log(f"web feedback recorded score={score} trigger={'+'.join(triggers)} "
        f"category={code} reason={reason_text[:80]}")


# --- HTML ------------------------------------------------------------------
HEAD = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>答复反馈</title>
<style>
:root{--bg:#1f2023;--card:#2b2d31;--line:#3c3f45;--text:#e8eaed;--muted:#9aa0a8;--blue:#5b8cff;--bluebg:#26365c;--green:#4ecb8f;--red:#ff6b6b;--input:#24262a;--chipbg:#33363b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:960px;margin:0 auto;padding:20px}h1{font-size:18px;margin:0 0 4px}h2{font-size:15px;margin:22px 0 10px}
.sub{color:var(--muted);font-size:12px}a{color:var(--blue);text-decoration:none}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:10px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.q{font-weight:600;font-size:15px;margin:6px 0}
.tag{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;background:var(--chipbg);color:var(--muted)}
.tag.blue{background:var(--bluebg);color:var(--blue)}.tag.green{background:#1e3b30;color:var(--green)}.tag.red{background:#4a2626;color:var(--red)}
.answer{white-space:pre-wrap;background:var(--input);border:1px solid var(--line);border-radius:8px;padding:12px;color:var(--text);max-height:320px;overflow:auto}
.hint{color:var(--muted);font-size:12px;margin:10px 0 6px}.stars{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0 12px}
.star{flex:1;min-width:90px;border:1px solid var(--line);border-radius:8px;background:var(--chipbg);padding:10px 4px;text-align:center;cursor:pointer}
.star b{display:block;font-size:18px}.star span{font-size:12px;color:var(--muted)}.star.on{border-color:var(--blue);background:var(--bluebg)}
.tags{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px}.chip{border:1px solid var(--line);border-radius:14px;padding:3px 10px;cursor:pointer;background:var(--chipbg);color:var(--text)}
.chip.on{border-color:var(--blue);color:var(--blue);background:var(--bluebg)}
textarea{width:100%;min-height:90px;border:1px solid var(--line);border-radius:8px;padding:10px;font:inherit;resize:vertical;background:var(--input);color:var(--text)}
.btn{border:0;border-radius:8px;padding:9px 18px;cursor:pointer;font:inherit}.btn.primary{background:var(--blue);color:#fff}.btn.ghost{background:var(--chipbg);border:1px solid var(--line);color:var(--text)}
.foot{display:flex;justify-content:space-between;align-items:center;margin-top:12px;gap:10px}.saved{color:var(--green);font-size:12px}
</style></head><body><div class="wrap">"""

# List-only layout: page never scrolls as a whole; only the card area does.
# Injected after HEAD so the detail page (which shares HEAD) is unaffected.
LIST_LAYOUT = """<style>
html,body{height:100%;overflow:hidden}
body>.wrap{height:100vh;display:flex;flex-direction:column;padding-bottom:0}
.hdr{flex:0 0 auto}
.scroll-list{flex:1 1 auto;min-height:0;overflow-y:auto;margin-top:8px;padding-right:6px}
.foot-pager{flex:0 0 auto;padding-top:8px}
.scroll-list::-webkit-scrollbar{width:8px}
.scroll-list::-webkit-scrollbar-thumb{background:var(--line);border-radius:4px}
.scroll-list::-webkit-scrollbar-track{background:transparent}
</style>"""


def esc(v: Any) -> str:
    return html.escape(str(v or ""), quote=True)


def trace_id(seed: Any) -> str:
    import hashlib
    return hashlib.sha1(str(seed or "").encode("utf-8")).hexdigest()[:8]


def render_list(items: List[Dict[str, Any]], current: str = "all", share: str = "",
                page: int = 1, page_size: int = PAGE_SIZE) -> str:
    """Render one page of the reply list; counts always use the full dataset."""
    counts = {"all": len(items), "pending": 0, "done": 0, "skip": 0}
    for it in items:
        counts[normalise_status(it.get("status"))] += 1
    current = current if current in ("all", "pending", "done", "skip") else "all"
    page_size = max(1, min(200, int(page_size or PAGE_SIZE)))

    def href(key: str, p: int = 1) -> str:
        params = []
        if key != "all":
            params.append("filter=" + key)
        if p > 1:
            params.append("page=" + str(p))
        if share:
            params.append("sharecode=" + urllib.parse.quote(share, safe=""))
        return "/" + ("?" + "&".join(params) if params else "")

    tabs = "".join(
        f"<a class='chip{' on' if current == key else ''}' href='{href(key)}'>"
        f"{label} {counts[key]}</a> "
        for key, label in (("all", "全部"), ("pending", "未处理"),
                           ("done", "已处理"), ("skip", "无需处理")))
    filtered = items if current == "all" else [
        x for x in items if normalise_status(x.get("status")) == current]
    total_pages = max(1, (len(filtered) + page_size - 1) // page_size)
    page = max(1, min(int(page or 1), total_pages))
    shown = filtered[(page - 1) * page_size: page * page_size]

    pager = ""
    if total_pages > 1:
        prev = (f"<a href='{href(current, page - 1)}'>← 上一页</a>"
                if page > 1 else "<span class='sub'>← 上一页</span>")
        nxt = (f"<a href='{href(current, page + 1)}'>下一页 →</a>"
               if page < total_pages else "<span class='sub'>下一页 →</span>")
        pager = (f"<div class='row' style='margin:12px 0 4px'>{prev}"
                 f"<span class='sub'>第 {page}/{total_pages} 页 · 本页 {len(shown)} 条</span>"
                 f"{nxt}</div>")

    parts = [
        HEAD,
        LIST_LAYOUT,
        "<div class='hdr'>",
        "<h1>答复列表</h1>",
        f"<div class='sub'>共 {len(items)} 条 · 未处理 {counts['pending']} / "
        f"已处理 {counts['done']} / 无需处理 {counts['skip']}</div>",
        f"<div class='row' style='margin:10px 0 14px'>{tabs}</div>",
        pager,
        "</div><div class='scroll-list'>",
    ]
    for it in shown:
        sid = urllib.parse.quote(str(it.get("id") or ""), safe="")
        q = esc(it.get("question") or "")
        if len(q) > 90:
            q = q[:90] + "…"
        conf = it.get("confidence")
        conf_tag = ""
        if conf is not None:
            cls = "red" if it.get("low_conf") else "blue"
            flag = " · 门控拦截" if it.get("low_conf") else ""
            conf_tag = f"<span class='tag {cls}'>置信 {conf}{flag}</span>"
        score = it.get("score")
        score_badge = (f"<span class='tag green'>人工 {esc(score)} 分</span>" if score
                       else "<span class='tag'>未评分</span>")
        st = normalise_status(it.get("status"))
        st_cls = {"done": "green", "skip": "blue"}.get(st, "")
        item_href = f"/item?sid={sid}" + (
            "&sharecode=" + urllib.parse.quote(share, safe="") if share else "")
        parts.append(
            f"<a href='{item_href}'><div class='card'><div class='row'>"
            f"<span class='sub'>{esc(it.get('time') or '')}</span></div>"
            f"<div class='q'>{q}</div><div class='row'>"
            f"<span class='tag'>意图 {esc(it.get('intent') or '未分类')}</span>"
            f"{conf_tag}{score_badge}"
            f"<span class='tag {st_cls}'>{STATUS_LABELS[st]}</span></div></div></a>")
    parts.append("</div>")  # end .scroll-list
    if pager:
        parts.append(f"<div class='foot-pager'>{pager}</div>")
    parts.append("</div></body></html>")
    return "".join(parts)


def _render_gate_card(it: Dict[str, Any]) -> str:
    """Show intent confidence and whether it passed the confidence gate."""
    conf = it.get("confidence")
    if conf is None:
        return ""
    threshold = float(CFG.get("intent_context", {}).get("confidence_threshold", 0.5))
    low = bool(it.get("low_conf"))
    status = ("<span class='tag red'>未过门控 · 已触发反问/补全</span>" if low
              else "<span class='tag green'>通过门控</span>")
    words = esc(it.get("intent_words") or "")
    return (
        "<h2>意图识别 <span class='sub'>置信度门控</span></h2>"
        "<div class='card'><div class='row'>"
        f"<span class='tag blue'>意图 {esc(it.get('intent') or '未知')}</span>"
        f"<span class='tag'>置信度 {conf} / 阈值 {threshold}</span>{status}</div>"
        + (f"<div class='hint'>识别关键词：{words}</div>" if words else "")
        + "<div class='hint'>低置信度时会先做强推理补全，仍不足则反问用户，不直接执行任务。</div></div>"
    )


def render_detail(it: Dict[str, Any]) -> str:
    sid = esc(it.get("id") or "")
    score = int(it.get("score") or 0)
    tags = list(it.get("score_tags") or [])
    note = esc(it.get("score_note") or "")
    st = normalise_status(it.get("status"))
    st_cls = {"done": "green", "skip": "blue"}.get(st, "")
    labels = {1: "很差", 2: "偏差", 3: "一般", 4: "不错", 5: "很好"}
    stars = "".join(
        f"<div class='star{' on' if n == score else ''}' data-score='{n}'>"
        f"<b>{n}</b><span>{labels[n]}</span></div>" for n in range(1, 6))
    chips = "".join(
        f"<span class='chip{' on' if t in tags else ''}' data-tag='{t}'>{t}</span>" for t in TAGS)
    js = (
        f"const SID={json.dumps(sid)};let score={score or 0};"
        f"const tags=new Set({json.dumps(tags)});"
        "document.querySelectorAll('#stars .star').forEach(el=>el.onclick=()=>{"
        "score=+el.dataset.score;document.querySelectorAll('#stars .star')"
        ".forEach(x=>x.classList.toggle('on',x===el));});"
        "document.querySelectorAll('#tags .chip').forEach(el=>el.onclick=()=>{"
        "const t=el.dataset.tag;if(tags.has(t)){tags.delete(t)}else{tags.add(t)}"
        "el.classList.toggle('on',tags.has(t));});"
        "const SHARE=(new URLSearchParams(location.search)).get('sharecode')||'';"
        "async function setStatus(v){"
        "const url='/api/status'+(SHARE?('?sharecode='+encodeURIComponent(SHARE)):'');"
        "const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({sid:SID,status:v})});"
        "const d=await r.json();if(!r.ok||!d.ok){alert(d.error||'状态保存失败');return;}"
        "location.reload();};"
        "document.querySelectorAll('#statusbar [data-status]').forEach(el=>el.onclick=()=>setStatus(el.dataset.status));"
        "async function post(next){const body={sid:SID,score,tags:[...tags],"
        "note:document.getElementById('note').value,next:!!next};"
        "const url='/api/score'+(SHARE?('?sharecode='+encodeURIComponent(SHARE)):'');"
        "const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify(body)});if(!r.ok){alert('请求失败 HTTP '+r.status);return;}"
        "const d=await r.json();"
        "if(!d.ok){alert(d.error||'保存失败');return;}"
        "document.getElementById('saved').textContent='已保存于 '+d.time;"
        "if(next){const base=SHARE?('?sharecode='+encodeURIComponent(SHARE)):'';"
        "location.href=d.next_sid?('/item?sid='+encodeURIComponent(d.next_sid)+base):('/'+base)}}"
        "document.getElementById('save').onclick=()=>post(false);"
        "document.getElementById('next').onclick=()=>post(true);"
    )
    return "".join([
        HEAD,
        "<div class='row' style='margin-bottom:6px'><a href='/'>← 返回答复列表</a></div>",
        "<h2>当前答复</h2>",
        f"<div class='card'><div class='q'>{esc(it.get('question') or '')}</div><div class='row'>",
        f"<span class='tag'>{esc(it.get('time') or '')}</span>",
        f"<span class='tag'>意图 {esc(it.get('intent') or '未知')}</span>",
        f"<span class='tag'>trace {esc(trace_id(it.get('id')))}</span></div></div>",
        _render_gate_card(it),
        "<h2>处理状态 <span class='sub'>标记后可在列表按分类筛选</span></h2>",
        "<div class='card'><div class='row'>"
        f"<span class='tag {st_cls}'>{STATUS_LABELS[st]}</span></div>"
        "<div class='foot'><span class='hint'>默认未处理；无需处理可手动跳过。已处理由代码修复成功后自动标记。</span>"
        "<div class='row' id='statusbar'>"
        "<button class='btn ghost' data-status='pending'>标记未处理</button>"
        "<button class='btn primary' data-status='skip'>无需处理</button>"
        "</div></div></div>",
        "<h2>机器人答复 <span class='sub'>原文</span></h2>",
        f"<div class='card'><div class='answer'>{esc(it.get('answer') or '')}</div></div>",
        "<h2>人工评分 <span class='sub'>给机器人一个明确的改进方向</span></h2>",
        "<div class='card'><div class='hint'>先判断整体好坏，再选择问题类型；建议写得具体些，后续容易变成评测用例。</div>",
        f"<div class='stars' id='stars'>{stars}</div><div class='tags' id='tags'>{chips}</div>",
        f"<textarea id='note' placeholder='补充说明，例如：少查询了一位，然后他问的是性别'>{note}</textarea>",
        "<div class='foot'><span class='saved' id='saved'></span><div class='row'>",
        "<button class='btn ghost' id='next'>保存并下一条</button>",
        "<button class='btn primary' id='save'>保存评分</button></div></div></div>",
        f"<script>{js}</script></div></body></html>",
    ])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _authorized(self) -> bool:
        if not TOKEN:
            return True
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return (qs.get("token", [""])[0] or self.headers.get("X-Token", "")) == TOKEN

    def _send(self, code: int, ctype: str, data: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj: Dict[str, Any], code: int = 200) -> None:
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _html(self, text: str, code: int = 200) -> None:
        self._send(code, "text/html; charset=utf-8", text.encode("utf-8"))

    def _body(self) -> Dict[str, Any]:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/health":
            self._json({"ok": True, "public_mode": PUBLIC_MODE, "items": len(load_replies())})
            return
        if not self._authorized():
            self._html("<h3>需要访问口令</h3><p>链接后加 ?token=口令</p>", 403)
            return
        qs = urllib.parse.parse_qs(parsed.query)
        share = (qs.get("sharecode") or [""])[0]
        items = load_replies()
        if parsed.path in ("/", ""):
            try:
                page = int((qs.get("page") or ["1"])[0] or 1)
            except (TypeError, ValueError):
                page = 1
            self._html(render_list(items, (qs.get("filter") or ["all"])[0],
                                   share, page, PAGE_SIZE))
        elif parsed.path == "/item":
            sid = urllib.parse.parse_qs(parsed.query).get("sid", [""])[0]
            found = next((x for x in items if str(x.get("id")) == sid), None)
            if found:
                self._html(render_detail(found))
            else:
                self._html("<h3>未找到</h3><a href='/'>返回列表</a>", 404)
        elif parsed.path == "/api/replies":
            self._json({"ok": True, "items": items})
        elif parsed.path == "/api/scores":
            self._json({"ok": True, "scores": [x for x in _load_jsonl(SCORE_FILE)
                                               if x.get("kind") == "web_score"]})
        elif parsed.path == "/api/statuses":
            self._json({"ok": True, "statuses": [x for x in _load_jsonl(STATUS_FILE)
                                                 if x.get("kind") == "web_status"]})
        else:
            self._html("<h3>404</h3>", 404)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/ingest":
            if not INGEST_TOKEN or self.headers.get("X-Token") != INGEST_TOKEN:
                self._json({"ok": False, "error": "invalid token"}, 403)
                return
            body = self._body()
            rows = body.get("replies") or []
            if not isinstance(rows, list):
                self._json({"ok": False, "error": "bad replies"})
                return
            existing = {str(x.get("id")) for x in _load_snapshot()}
            added = 0
            with LOCK:
                data = _load_snapshot()
                for item in rows:
                    rid = str(item.get("id") or "") if isinstance(item, dict) else ""
                    if not rid or rid in existing:
                        continue
                    data.append(item)
                    existing.add(rid)
                    added += 1
                data.sort(key=lambda x: float(x.get("ts") or 0), reverse=True)
                SNAPSHOT.write_text(json.dumps({"items": data[:2000]}, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
            log(f"ingest added={added} total={len(existing)}")
            self._json({"ok": True, "added": added, "total": len(existing)})
            return
        if parsed.path == "/api/status/auto":
            # Server-to-server entry: only automated processing may write
            # 已处理 (and any other status) via a configured ingest token.
            if not INGEST_TOKEN or self.headers.get("X-Token") != INGEST_TOKEN:
                self._json({"ok": False, "error": "invalid token"}, 403)
                return
            body = self._body()
            sid = str(body.get("sid") or "")
            status = str(body.get("status") or "")
            if not sid or status not in STATUS_LABELS:
                self._json({"ok": False, "error": "sid 或状态不合法"})
                return
            if not any(str(x.get("id")) == sid for x in load_replies()):
                self._json({"ok": False, "error": "未找到该答复"})
                return
            try:
                mark_status(sid, status, source=str(body.get("source") or "code"))
            except Exception as exc:
                log(f"auto status save failed: {type(exc).__name__}: {exc}")
                self._json({"ok": False, "error": "状态保存失败"})
                return
            self._json({"ok": True, "status": status})
            return
        if parsed.path == "/api/status":
            if not self._authorized():
                self._json({"ok": False, "error": "invalid token"}, 403)
                return
            body = self._body()
            sid = str(body.get("sid") or "")
            status = str(body.get("status") or "")
            if not sid or status not in STATUS_LABELS:
                self._json({"ok": False, "error": "sid 或状态不合法"})
                return
            if status == "done":
                self._json({"ok": False, "error": "已处理只能由代码处理后自动标记"}, 403)
                return
            if not any(str(x.get("id")) == sid for x in load_replies()):
                self._json({"ok": False, "error": "未找到该答复"})
                return
            record = {
                "kind": "web_status",
                "ts": time.time(),
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "reply_msg_id": sid,
                "status": status,
                "source": "web",
            }
            try:
                _append_jsonl(STATUS_FILE, record)
            except Exception as exc:
                log(f"status save failed: {type(exc).__name__}: {exc}")
                self._json({"ok": False, "error": "状态保存失败"})
                return
            log(f"status saved sid={sid} status={status}")
            self._json({"ok": True, "status": status, "time": record["time"]})
            return
        if parsed.path == "/api/score":
            if not self._authorized():
                self._json({"ok": False, "error": "invalid token"}, 403)
                return
            body = self._body()
            sid = str(body.get("sid") or "")
            score = int(body.get("score") or 0)
            if not sid or score < 1 or score > 5:
                self._json({"ok": False, "error": "sid 或评分不合法"})
                return
            items = load_replies()
            idx = next((i for i, x in enumerate(items) if str(x.get("id")) == sid), None)
            if idx is None:
                self._json({"ok": False, "error": "未找到该答复"})
                return
            it = items[idx]
            record = {
                "kind": "web_score",
                "ts": time.time(),
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "id": f"score-{int(time.time()*1000)}",
                "reply_msg_id": sid,
                "question": it.get("question") or "",
                "answer": it.get("answer") or "",
                "conversation_id": it.get("conversation_id") or "",
                "score": score,
                "tags": [str(x) for x in (body.get("tags") or [])],
                "note": str(body.get("note") or "").strip(),
            }
            try:
                save_score(record)
            except Exception as exc:
                log(f"score save failed: {type(exc).__name__}: {exc}")
                self._json({"ok": False, "error": "保存失败"})
                return
            nxt = items[idx + 1] if idx + 1 < len(items) else None
            self._json({"ok": True, "time": record["time"],
                        "next_sid": str(nxt.get("id")) if nxt else ""})
            return
        self._json({"ok": False, "error": "not found"}, 404)


def export_snapshot() -> int:
    items = []
    for it in load_replies():
        items.append({k: it.get(k) for k in (
            "id", "ts", "time", "question", "answer", "intent", "model",
            "sender", "conversation_id")})
    SNAPSHOT.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"exported {len(items)} replies to {SNAPSHOT}")
    return 0


def main() -> int:
    global PUBLIC_MODE
    parser = argparse.ArgumentParser(description="Web reply feedback server")
    parser.add_argument("--public", action="store_true", help="standalone public mode")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--export", action="store_true", help="export local replies snapshot")
    parser.add_argument("--import-scores", action="store_true",
                        help="import public scores file into local ledger")
    parser.add_argument("--import-statuses", action="store_true",
                        help="import public processing statuses into local ledger")
    args = parser.parse_args()

    PUBLIC_MODE = args.public or bool(WEB_CFG.get("public_mode", False))

    if args.export:
        return export_snapshot()
    if args.import_scores:
        path = BASE_DIR / "public_scores.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        existing = _load_jsonl(SCORE_FILE)
        added = 0
        for rec in data.get("scores") or []:
            if not isinstance(rec, dict):
                continue
            sid = str(rec.get("reply_msg_id") or "")
            origin = str(rec.get("id") or "")
            score = int(rec.get("score") or 0)
            if not sid or not origin or score < 1:
                continue
            if any(x.get("source_public_id") == origin or
                   str(x.get("id")) == f"web-score-{origin}" for x in existing):
                continue
            local = dict(rec)
            local["kind"] = "web_score"
            local["id"] = f"web-score-{origin}"
            local["source_public_id"] = origin
            local["score"] = score
            # Reuse save_score so pulled 公网低分/标签/备注也进入现有改进链路。
            save_score(local, write_score=False)
            existing.append(local)
            added += 1
        print(f"imported {added} scores")
        return 0
    if args.import_statuses:
        path = BASE_DIR / "public_statuses.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        existing = _load_jsonl(STATUS_FILE)
        added = 0
        for rec in data.get("statuses") or []:
            sid = str(rec.get("reply_msg_id") or "")
            if not sid or rec.get("status") not in STATUS_LABELS:
                continue
            if any(x.get("kind") == "web_status" and x.get("reply_msg_id") == sid
                   and x.get("ts") == rec.get("ts") for x in existing):
                continue
            _append_jsonl(STATUS_FILE, rec)
            existing.append(rec)
            added += 1
        print(f"imported {added} statuses")
        return 0

    port = args.port or int(os.environ.get("PORT") or PORT)
    bind = "0.0.0.0" if PUBLIC_MODE else BIND
    log(f"starting mode={'public' if PUBLIC_MODE else 'local'} bind={bind} port={port}")
    server = ThreadingHTTPServer((bind, port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
