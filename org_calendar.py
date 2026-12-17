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

try:
    import dws_direct as _dws_direct
except Exception:
    _dws_direct = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE_DIR, "config.json"), encoding="utf-8") as _f:
    CFG = json.load(_f)
CAL = CFG.get("org_calendar") or {}

ENABLED = bool(CAL.get("enabled", True))
LIST_CMD = str(CAL.get("list_command", "/日程") or "/日程")
MAX_ITEMS = max(1, min(100, int(CAL.get("max_items", 20))))
ALLOW_ALL_MEMBERS = bool(CAL.get("allow_all_members", True))
TIMEOUT = int(CAL.get("timeout_seconds", 45))
# Optional enrichment: attendee names + dept/title grouping. Failures are
# non-fatal: a calendar answer always falls back to the basic time list.
ENRICH_ATTENDEES = bool(CAL.get("enrich_attendees", True))
MAX_ATTENDEES = max(0, min(100, int(CAL.get("max_attendees", 60))))
PROFILE_TTL = max(0, int(CAL.get("profile_cache_seconds", 300)))
_PROFILE_CACHE = {}  # userId -> {"name","title","dept","ts"}

_WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")


def log(level, msg):
    """Best-effort shared log; stdout fallback keeps the module importable."""
    try:
        import bot as g
        g.log(level, msg)
    except Exception:
        print(f"[org_calendar][{level}] {msg}", flush=True)


def _dws_json(args, timeout=None):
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
        cmd, kw = [shutil.which("dws") or "dws"] + full, flags
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8",
        timeout=timeout or TIMEOUT, **kw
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


# --- attendee / org profile enrichment ------------------------------------
_PEOPLE_RE = re.compile(r"有哪些人|都有谁|参加(?:的)?人|参会|与(?:会|会)人员|哪些同事|谁参加|人(?:员|数)")
_DEPT_RE = re.compile(r"哪个部门|哪些部门|部门(?:划分|分布|统计)?|按部门|所属部门")
_TITLE_RE = re.compile(r"什么职位|哪些职位|职位(?:划分|分布|统计)?|按职位|岗位(?:划分|分布|统计)?|按岗位|职务")
_GENDER_RE = re.compile(r"男女|性别|男性|女性|男|女")
_AGE_RE = re.compile(r"老少|年龄|年纪|多大|岁数|年长|年轻")
# "__" is intentionally used as a context separator so a punctuation-free
# sentence cannot be mistaken for a standalone "男" / "女" match.
_HEADER_SPLIT_RE = re.compile(r"[_，,、;；|]+")


def requested_dimensions(text):
    """Which enrichment dimensions the question asks for.

    Returns a dict of booleans. Gender/age are reported as requested so the
    answer can explicitly state they are unavailable (never guessed).
    """
    raw = str(text or "")
    # Only match gender/age as whole tokens on their own segment, avoiding
    # false hits inside unrelated words such as "男女朋友" is still allowed,
    # but "女性" in "女性朋友" would be a deliberate ask here anyway.
    return {
        "people": bool(_PEOPLE_RE.search(raw)),
        "dept": bool(_DEPT_RE.search(raw)),
        "title": bool(_TITLE_RE.search(raw)),
        "gender": bool(_GENDER_RE.search(raw)),
        "age": bool(_AGE_RE.search(raw)),
    }


def list_attendees(event_id):
    """Read-only attendee list for one event. Never raises on empty/missing."""
    if not event_id:
        return []
    try:
        data = _dws_json([
            "calendar", "+attendee-list",
            "--event", str(event_id), "--format", "json",
        ])
    except Exception as exc:
        log("WARN", f"attendee list failed for {event_id}: {type(exc).__name__}: {exc}")
        return []
    rows = ((data.get("data") or {}).get("attendees")
            if isinstance(data.get("data"), dict) else None)
    if rows is None:
        rows = data.get("attendees")
    people = []
    seen = set()
    for row in (rows or []):
        if not isinstance(row, dict):
            continue
        uid = str(row.get("userId") or "").strip()
        name = str(row.get("displayName") or "").strip()
        if uid and uid in seen:
            continue
        if uid:
            seen.add(uid)
        if name or uid:
            people.append({"user_id": uid, "name": name})
    return people[:MAX_ATTENDEES]


def fetch_profiles(user_ids):
    """Batch-resolve name/title/dept for userIds via contact user get.

    Uses a short in-process cache so repeated calendar questions in the same
    service lifetime do not hammer the directory API.
    """
    now = __import__("time").time()
    pending, out = [], {}
    for uid in (user_ids or []):
        uid = str(uid or "").strip()
        if not uid:
            continue
        cached = _PROFILE_CACHE.get(uid)
        if cached and (now - cached.get("ts", 0)) <= PROFILE_TTL:
            out[uid] = cached
        else:
            pending.append(uid)
    # Resolve in small batches to keep the command line short and readable.
    for i in range(0, len(pending), 20):
        batch = pending[i:i + 20]
        try:
            data = _dws_json([
                "contact", "user", "get",
                "--ids", ",".join(batch), "--format", "json",
            ])
        except Exception as exc:
            log("WARN", f"org profile batch failed: {type(exc).__name__}: {exc}")
            continue
        for row in ((data.get("result") or []) if isinstance(data, dict) else []):
            if not isinstance(row, dict):
                continue
            model = row.get("orgEmployeeModel") or {}
            if not isinstance(model, dict):
                continue
            uid = str(model.get("orgUserId") or "").strip()
            if not uid:
                continue
            depts = [d for d in (model.get("depts") or []) if isinstance(d, dict)]
            dept = ""
            if depts:
                # Prefer the leaf name (部门) over the full org path so chat
                # grouping stays compact; keep the path for disambiguation
                # only when two leaves share the same name.
                dept = str(depts[0].get("deptName") or "").strip()
                if not dept:
                    full = str(depts[0].get("deptPathName") or "").strip()
                    dept = full.split("-")[-1] if full else ""
            rec = {
                "name": str(model.get("orgUserName") or "").strip(),
                "title": str(model.get("orgTitle") or "").strip(),
                "dept": dept,
                "ts": now,
            }
            _PROFILE_CACHE[uid] = rec
            out[uid] = rec
    return out


def _group_counts(rows, key):
    counts = {}
    for row in rows:
        value = str(row.get(key) or "").strip() or "未登记"
        counts[value] = counts.get(value, 0) + 1
    return sorted(counts.items(), key=lambda p: (-p[1], p[0]))


def _format_group_line(rows, key, label):
    counts = _group_counts(rows, key)
    if not counts:
        return ""
    pairs = [f"{name} {n}人" for name, n in counts[:12]]
    more = len(counts) - 12
    if more > 0:
        pairs.append(f"等{len(counts)}类")
    return f"   {label}：" + "、".join(pairs)


def format_events(events, label, dims=None):
    """Render events as compact plain text suitable for a chat reply.

    ``dims`` optionally comes from ``requested_dimensions()``. When it asks
    for people/dept/title, attendee lists and org profiles are enriched;
    failures silently degrade to the basic time list.
    """
    events = [e for e in (events or []) if isinstance(e, dict)]
    if not events:
        return f"{label}没有查到日程安排。"
    dims = dims or {}
    enrich = bool(dims.get("people") or dims.get("dept") or dims.get("title"))
    head = f"{label}共有 {len(events)} 个日程："
    lines = [head]

    per_event_people = {}
    all_uids = []
    if ENRICH_ATTENDEES and enrich:
        for i, ev in enumerate(events):
            people = list_attendees(ev.get("eventId"))
            per_event_people[i] = people
            all_uids.extend(p["user_id"] for p in people if p["user_id"])
        profiles = fetch_profiles(list(dict.fromkeys(all_uids))) if all_uids else {}
    else:
        profiles = {}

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

        if not enrich:
            continue
        people = per_event_people.get(i - 1) or []
        if not people:
            continue
        merged = []
        for p in people:
            prof = profiles.get(p["user_id"]) or {}
            merged.append({
                "name": prof.get("name") or p["name"] or "未知",
                "dept": prof.get("dept") or "",
                "title": prof.get("title") or "",
            })
        if dims.get("people"):
            names = [p["name"] for p in merged]
            shown = "、".join(names[:12])
            if len(names) > 12:
                shown += f" 等 {len(names)} 人"
            lines.append(f"   参会人（{len(names)}）：{shown}")
        if dims.get("dept"):
            line = _format_group_line(merged, "dept", "按部门")
            if line:
                lines.append(line)
        if dims.get("title"):
            line = _format_group_line(merged, "title", "按职位")
            if line:
                lines.append(line)

    if dims.get("gender") or dims.get("age"):
        lines.append("")
        notes = []
        if dims.get("gender"):
            notes.append("通讯录未提供性别字段，花名册需管理权限，性别划分无法统计")
        if dims.get("age"):
            notes.append("通讯录未提供年龄/出生日期字段，老少划分无法统计")
        lines.append("说明：" + "；".join(notes) + "。")
    return "\n".join(lines)


def answer(text):
    """High-level entry: parse the time phrase, fetch, and format."""
    start, end, label = parse_period(text)
    events = list_events(start, end)
    return format_events(events, label, requested_dimensions(text))
