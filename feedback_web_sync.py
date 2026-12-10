#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Sync web feedback scores and processing statuses back to the local ledger.

Usage:
    python feedback_web_sync.py --pull   # fetch public scores + statuses, then import both
    python feedback_web_sync.py --push   # push local replies snapshot -> public site

The public URL and tokens are read from config.json (feedback_web section).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict

BASE_DIR = Path(__file__).resolve().parent
CFG = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
WEB = CFG.get("feedback_web") or {}

PUBLIC_URL = str(WEB.get("public_url", "")).rstrip("/")
TOKEN = str(WEB.get("token", "") or "")
INGEST_TOKEN = str(WEB.get("ingest_token", "") or "")
# The platform share link requires ?sharecode=... on EVERY request (GET and
# POST), otherwise the gateway returns 403. Extract it once from public_url.
SHARECODE = ""
if "sharecode=" in PUBLIC_URL:
    SHARECODE = PUBLIC_URL.split("sharecode=", 1)[1].split("&", 1)[0]
PUBLIC_BASE = PUBLIC_URL.split("?", 1)[0].rstrip("/")


def _with_sharecode(url: str) -> str:
    if not SHARECODE:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}sharecode={SHARECODE}"


def post_json(url: str, payload: Dict[str, Any], token: str = "") -> Dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Token"] = token
    req = urllib.request.Request(_with_sharecode(url), data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def pull() -> int:
    if not PUBLIC_BASE:
        print("feedback_web.public_url not configured")
        return 1
    # Public site has no in-app token; the platform sharecode is the gate.
    scores_url = _with_sharecode(f"{PUBLIC_BASE}/api/scores")
    with urllib.request.urlopen(scores_url, timeout=60) as resp:
        scores_data = json.loads(resp.read().decode("utf-8"))
    scores = scores_data.get("scores") or []
    out = BASE_DIR / "public_scores.json"
    out.write_text(json.dumps({"scores": scores}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"pulled {len(scores)} scores -> {out}")

    status_url = _with_sharecode(f"{PUBLIC_BASE}/api/statuses")
    try:
        with urllib.request.urlopen(status_url, timeout=60) as resp:
            status_data = json.loads(resp.read().decode("utf-8"))
        statuses = status_data.get("statuses") or []
    except Exception as exc:
        # Older public builds do not have /api/statuses yet.
        print(f"statuses unavailable ({type(exc).__name__}), skipped")
        statuses = []
    status_out = BASE_DIR / "public_statuses.json"
    status_out.write_text(
        json.dumps({"statuses": statuses}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"pulled {len(statuses)} statuses -> {status_out}")

    rc = 0
    if scores:
        rc = subprocess.run([sys.executable, str(BASE_DIR / "feedback_web.py"), "--import-scores"],
                            cwd=str(BASE_DIR)).returncode or rc
    if statuses:
        rc = subprocess.run([sys.executable, str(BASE_DIR / "feedback_web.py"), "--import-statuses"],
                            cwd=str(BASE_DIR)).returncode or rc
    return rc


def push() -> int:
    if not PUBLIC_BASE:
        print("feedback_web.public_url not configured")
        return 1
    # Rebuild a freshly DE-IDENTIFIED snapshot before pushing: never send the
    # raw ledger (real names, group names, links) to the public site.
    cfg = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
    import importlib
    pub = importlib.import_module("feedback_web_publish")
    ledger = pub.load_jsonl(BASE_DIR / "reply_feedback.jsonl")
    mapping = pub.make_map(pub.collect_names(ledger, cfg))
    import feedback_web as fw
    intents = fw.load_intent_meta()
    items = []
    seen = set()
    for item in reversed(ledger):
        if item.get("kind") != "reply":
            continue
        rid = str(item.get("incoming_msg_id") or item.get("ts") or "")
        if not rid or rid in seen:
            continue
        seen.add(rid)
        items.append({
            "id": rid,
            "ts": float(item.get("ts") or 0),
            "time": str(item.get("time") or ""),
            "question": pub.pseudonymise(item.get("incoming"), mapping),
            "answer": pub.pseudonymise(item.get("reply"), mapping),
            "intent": str(intents.get(rid, {}).get("type") or ""),
            "confidence": intents.get(rid, {}).get("confidence"),
            "low_conf": intents.get(rid, {}).get("low_conf", False),
            "intent_words": pub.pseudonymise(intents.get(rid, {}).get("words") or "", mapping),
            "model": "",
            "sender": "",
            "conversation_id": "",
        })
    items.sort(key=lambda x: x["ts"], reverse=True)
    # Reuse the exact mapping from the published snapshot so existing scores
    # keep matching their reply ids and pseudonyms stay stable.
    snap = BASE_DIR / "feedback_web_snapshot.json"
    if snap.exists():
        existing = {str(x.get("id")) for x in
                    json.loads(snap.read_text(encoding="utf-8")).get("items") or []}
        items = [x for x in items if str(x.get("id")) not in existing]
    if not items:
        print("no new replies to push")
        return 0
    res = post_json(f"{PUBLIC_BASE}/api/ingest", {"replies": items}, INGEST_TOKEN)
    print(f"pushed {len(items)} new replies:", json.dumps(res, ensure_ascii=False))
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--pull", action="store_true",
                   help="pull public scores and processing statuses into local ledger")
    p.add_argument("--push", action="store_true", help="push local replies to public site")
    args = p.parse_args()
    if args.pull:
        return pull()
    if args.push:
        return push()
    p.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
