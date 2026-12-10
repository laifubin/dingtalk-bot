#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Sync web feedback scores from the public site back to the local ledger.

Usage:
    python feedback_web_sync.py --pull   # fetch public scores -> public_scores.json -> local ledger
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


def post_json(url: str, payload: Dict[str, Any], token: str = "") -> Dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Token"] = token
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def pull() -> int:
    if not PUBLIC_URL:
        print("feedback_web.public_url not configured")
        return 1
    # Public site has no in-app token; the platform share link is the gate.
    url = f"{PUBLIC_URL}/api/scores"
    with urllib.request.urlopen(url, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    scores = data.get("scores") or []
    out = BASE_DIR / "public_scores.json"
    out.write_text(json.dumps({"scores": scores}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"pulled {len(scores)} scores -> {out}")
    if scores:
        r = subprocess.run([sys.executable, str(BASE_DIR / "feedback_web.py"), "--import-scores"],
                           cwd=str(BASE_DIR))
        return r.returncode
    return 0


def push() -> int:
    if not PUBLIC_URL:
        print("feedback_web.public_url not configured")
        return 1
    subprocess.run([sys.executable, str(BASE_DIR / "feedback_web.py"), "--export"], cwd=str(BASE_DIR))
    snap = BASE_DIR / "feedback_web_snapshot.json"
    items = json.loads(snap.read_text(encoding="utf-8")).get("items") or []
    # NOTE: publishing a fresh de-identified site is done by feedback_web_publish.py;
    # this push only appends missing replies to an already running public site.
    res = post_json(f"{PUBLIC_URL}/api/ingest", {"replies": items}, INGEST_TOKEN)
    print("ingest result:", json.dumps(res, ensure_ascii=False))
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--pull", action="store_true", help="pull public scores into local ledger")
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
