#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only organization calendar helper.

Answers "今天/明天/本周有什么日程" by calling the read-only dws calendar
shortcut.  No write command is ever issued.  All identity/target data comes
from the calendar API at runtime; this module contains no real names, group
names, bot names, webhooks or tokens.

Config section (config.json / config.example.json)::

    "org_calendar": {
      "enabled": true,
      "list_command": "/日程",
      "max_items": 20,
      "allow_all_members": true
    }
"""
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE_DIR, "config.json"), encoding="utf-8") as _f:
    CFG = json.load(_f)
CAL = CFG.get("org_calendar") or {}

ENABLED = bool(CAL.get("enabled", True))
LIST_CMD = str(CAL.get("list_command", "/日程") or "/日程")
MAX_ITEMS = max(1, min(100, int(CAL.get("max_items", 20))))
ALLOW_ALL_MEMBERS = bool(CAL.get("allow_all_members", True))
TIMEOUT = int(CAL.get("timeout_seconds", 45))

_WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")


def log(level, msg):
    """Best-effort shared log; stdout fallback keeps the module importable."""
    try:
        import bot as g
        g.log(level, msg)
    except Exception:
        print(f"[org_calendar][{level}] {msg}", flush=True)


def _dws_json(args, timeout=None):
    dws = shutil.which("dws") or "dws"
    proc = subprocess.run(
        [dws] + [str(a) for a in args],
        capture_output=True, text=True, encoding="utf-8",
        timeout=timeout or TIMEOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"dws rc={proc.returncode}: {err[:200] or out[:200]}")
    data = json.loads(out)
    if isinstance(data, dict):
        # Shortcut shape: {"ok": false, "error": {...}}
        if data.get("ok") is False:
            emsg = (data.get("error") or {}).get("message") or str(data.get("error"))[:200]
            raise RuntimeError(f"dws error: {emsg}")
        code = data.get("errorCode", data.get("errcode", 0))
        try:
            code = int(code or 0)
        except (TypeError, ValueError):
            code = 0
        if code not in (0, 200):
            raise RuntimeError(f"dws business error rc={code}")
    return data


def _tz():
    return datetime.now().astimezone().tzinfo


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + dt.strftime("%z")[:3] + ":" + dt.strftime("%z")[3:]


def _day_bounds(day):
    tz = _tz()
    start = datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=tz)
    end = start + timedelta(days=1) - timedelta(seconds=1)
    return start, end


def parse_period(text):
    """Return (start_iso, end_iso, label) for a Chinese/ISO time phrase.

    Supported: 今天/今日, 明天/明日, 后天, 昨天, 本周/这周, 下周,
    YYYY-MM-DD, YYYY-MM-DD~YYYY-MM-DD, M月D日, or "未来N天".
    Defaults to today.  No network, no side effects.
    """
    raw = str(text or "").strip()
    now = datetime.now(_tz())
    today = now.date()

    # Explicit date range: 2026-12-01 ~ 2026-12-05 / 12-01 至 12-05
    m = re.search(
        r"(\d{4}-\d{1,2}-\d{1,2})\s*(?:~|～|-|至|到)\s*(\d{4}-\d{1,2}-\d{1,2})", raw)
    if m:
        try:
            a = datetime.strptime(m.group(1), "%Y-%m-%d").date()
            b = datetime.strptime(m.group(2), "%Y-%m-%d").date()
            if b >= a and (b - a).days <= 366:
                s, _ = _day_bounds(a)
                _, e = _day_bounds(b)
                return _iso(s), _iso(e), f"{m.group(1)} 至 {m.group(2)}"
        except ValueError:
            pass

    # Explicit single date (ISO or 中文月日).
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", raw)
    if not m:
        m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", raw)
        if m:
            m = re.match(r"(\d{1,2})-(\d{1,2})-(\d{1,2})",
                         f"{now.year}-{m.group(1)}-{m.group(2)}")
    if m:
        try:
            day = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
            s, e = _day_bounds(day)
            return _iso(s), _iso(e), day.strftime("%Y-%m-%d")
        except ValueError:
            pass

    # "未来N天" / "接下来N天"
    m = re.search(r"(?:未来|接下来|以后)\s*(\d{1,2})\s*天", raw)
    if m:
        n = max(1, min(90, int(m.group(1))))
        s, _ = _day_bounds(today)
        _, e = _day_bounds(today + timedelta(days=n - 1))
        return _iso(s), _iso(e), f"未来 {n} 天"

    # Week: 本周/这周 (Mon..Sun), 下周.
    monday = today - timedelta(days=today.weekday())
    if "下周" in raw:
        a, b = monday + timedelta(days=7), monday + timedelta(days=13)
        s, _ = _day_bounds(a)
        _, e = _day_bounds(b)
        return _iso(s), _iso(e), "下周"
    if "本周" in raw or "这周" in raw:
        s, _ = _day_bounds(monday)
        _, e = _day_bounds(monday + timedelta(days=6))
        return _iso(s), _iso(e), "本周"

    if "后天" in raw:
        day = today + timedelta(days=2)
        label = "后天"
    elif "明天" in raw or "明日" in raw:
        day = today + timedelta(days=1)
        label = "明天"
    elif "昨天" in raw or "昨日" in raw:
        day = today - timedelta(days=1)
        label = "昨天"
    else:
        day = today
        label = "今天"
    s, e = _day_bounds(day)
    return _iso(s), _iso(e), label


def _normalise_events(data):
    """Accept both shortcut (data.events) and atomic (result.events) shapes."""
    if not isinstance(data, dict):
        return []
    events = ((data.get("data") or {}).get("events")
              if isinstance(data.get("data"), dict) else None)
    if events is None:
        events = ((data.get("result") or {}).get("events")
                  if isinstance(data.get("result"), dict) else None)
    if events is None:
        events = data.get("events")
    return [e for e in (events or []) if isinstance(e, dict)]


def list_events(start, end, limit=None):
    """Read-only fetch. Returns a list of raw event dicts."""
    data = _dws_json([
        "calendar", "+agenda",
        "--start", start, "--end", end,
        "--limit", str(limit or MAX_ITEMS), "--format", "json",
    ])
    return _normalise_events(data)[:MAX_ITEMS]


def _fmt_when(ev):
    st = ev.get("start") or {}
    en = ev.get("end") or {}
    if ev.get("isAllDay") or st.get("date"):
        a = str(st.get("date") or "")[:10]
        b = str(en.get("date") or "")[:10]
        if b and b != a:
            return f"{a} 至 {b}（全天）"
        return f"{a}（全天）" if a else "全天"
    a = str(st.get("dateTime") or st.get("date") or "").replace("T", " ")[:16]
    b = str(en.get("dateTime") or en.get("date") or "").replace("T", " ")[:16]
    if a and b:
        return f"{a} ~ {b}"
    return a or b or "时间待定"


def format_events(events, label):
    """Render events as compact plain text suitable for a chat reply."""
    events = [e for e in (events or []) if isinstance(e, dict)]
    head = f"{label}共有 {len(events)} 个日程："
    if not events:
        return f"{label}没有查到日程安排。"
    lines = [head]
    for i, ev in enumerate(events, 1):
        title = str(ev.get("summary") or ev.get("title") or "未命名日程").strip()
        if str(ev.get("status") or "").lower() == "cancelled":
            title += "（已取消）"
        lines.append(f"{i}. {title}")
        lines.append(f"   时间：{_fmt_when(ev)}")
        org = ev.get("organizer") or {}
        if isinstance(org, dict) and org.get("displayName"):
            lines.append(f"   发起人：{org['displayName']}")
        loc = str(ev.get("location") or "").strip()
        if loc:
            lines.append(f"   地点：{loc[:80]}")
    return "\n".join(lines)


def answer(text):
    """High-level entry: parse the time phrase, fetch, and format."""
    start, end, label = parse_period(text)
    events = list_events(start, end)
    return format_events(events, label)
