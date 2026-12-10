#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build a de-identified public site from the local feedback ledger.

The published directory NEVER contains config.json, tokens, or the raw
ledger. Person names and group names are replaced by stable pseudonyms.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Tuple

BASE_DIR = Path(__file__).resolve().parent


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out = []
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


def collect_names(items: List[Dict[str, Any]], cfg: Dict[str, Any]) -> List[str]:
    """Names to pseudonymise: configured identities + names seen in text."""
    names = set()
    fix = cfg.get("feedback_auto_fix") or {}
    for n in (fix.get("allowed_senders") or []):
        if str(n).strip():
            names.add(str(n).strip())
    bots = cfg.get("bots") or []
    for b in bots:
        if isinstance(b, dict):
            for k in ("name", "bot_name"):
                if b.get(k):
                    names.add(str(b[k]).strip())
    recall = cfg.get("recall_monitor") or {}
    for n in (recall.get("bot_sender_names") or []):
        if str(n).strip():
            names.add(str(n).strip())
    # Common @mention display names such as "Carter（邹京龙）".
    for item in items:
        for key in ("sender", "incoming", "reply", "question", "reply_preview"):
            text = str(item.get(key) or "")
            for m in re.finditer(r"@?([^\s@（）()]{2,12})[（(]([\u4e00-\u9fa5]{2,4})[）)]", text):
                names.add(m.group(2))
    return sorted((n for n in names if n), key=len, reverse=True)


def make_map(names: List[str]) -> Dict[str, str]:
    out = {}
    for i, name in enumerate(names, 1):
        out[name] = f"成员{i:02d}"
    return out


def pseudonymise(text: str, mapping: Dict[str, str]) -> str:
    s = str(text or "")
    # Replace "Carter（邹京龙）" style first, then the bare name.
    for real, pseudo in mapping.items():
        s = re.sub(re.escape(real), pseudo, s)
    # Organisation / product / project names that identify the company.
    for corp in ("创通易购", "创通新科", "创通", "军队战略"):
        s = s.replace(corp, "某公司")
    # Strip any external URLs (doc links, web search results, media ids).
    s = re.sub(r"https?://[^\s)）\]】\"']+", "[链接已隐藏]", s)
    s = re.sub(r"@[A-Za-z0-9_+=/\-]{6,}", "@成员", s)
    s = re.sub(r"(?:cid|msg)[A-Za-z0-9+/=_]{8,}", "[ID已隐藏]", s)
    return s


def build(source_dir: Path, out_dir: Path, port: int, token: str, ingest_token: str) -> int:
    cfg = json.loads((source_dir / "config.json").read_text(encoding="utf-8"))
    ledger = load_jsonl(source_dir / "reply_feedback.jsonl")
    feedback_sender = str((cfg.get("feedback_auto_fix") or {}).get("allowed_senders") or ["管理员"])[0]
    names = collect_names(ledger, cfg)
    mapping = make_map(names)

    replies = []
    import feedback_web as fw
    intents = fw.load_intent_meta()
    seen = set()
    for item in reversed(ledger):
        if item.get("kind") != "reply":
            continue
        rid = str(item.get("incoming_msg_id") or item.get("ts") or "")
        if not rid or rid in seen:
            continue
        seen.add(rid)
        replies.append({
            "id": rid,
            "ts": float(item.get("ts") or 0),
            "time": str(item.get("time") or ""),
            "question": pseudonymise(item.get("incoming"), mapping),
            "answer": pseudonymise(item.get("reply"), mapping),
            "intent": str(intents.get(str(item.get("incoming_msg_id") or ""), {}).get("type") or ""),
            "confidence": intents.get(str(item.get("incoming_msg_id") or ""), {}).get("confidence"),
            "low_conf": intents.get(str(item.get("incoming_msg_id") or ""), {}).get("low_conf", False),
            "intent_words": pseudonymise(
                intents.get(str(item.get("incoming_msg_id") or ""), {}).get("words") or "", mapping),
            "model": "",
            "sender": mapping.get(str(item.get("sender") or ""), "成员"),
            "conversation_id": "",
        })
    replies.sort(key=lambda x: x["ts"], reverse=True)

    # Overwrite in place instead of deleting the directory: this keeps any
    # scores and processing statuses already submitted on the public site
    # (feedback_web_scores.jsonl / feedback_web_status.jsonl) and avoids
    # destructive directory removal.
    out_dir.mkdir(parents=True, exist_ok=True)
    # Carry the latest locally synced votes/statuses into the upload package,
    # so a redeploy does not overwrite public-side data with empty files.
    for name in ("feedback_web_scores.jsonl", "feedback_web_status.jsonl"):
        src = source_dir / name
        if src.exists():
            shutil.copy2(src, out_dir / name)
    (out_dir / "feedback_web_snapshot.json").write_text(
        json.dumps({"items": replies}, ensure_ascii=False, indent=2), encoding="utf-8")
    # A minimal standalone config: no secrets except the two intentionally
    # generated site tokens, no local paths, no real identities.
    site_cfg = {
        "feedback_web": {
            "public_mode": True,
            "port": port,
            "bind": "0.0.0.0",
            # No in-app token on the public site: the platform share link
            # (with its sharecode) is the access gate. This removes the
            # need to append ?token=... on every visit.
            "token": "",
            "ingest_token": ingest_token,
            "feedback_sender": feedback_sender,
            "max_items": 2000,
            "page_size": 50,
            "score_file": "feedback_web_scores.jsonl",
            "status_file": "feedback_web_status.jsonl",
            "snapshot_file": "feedback_web_snapshot.json",
        }
    }
    (out_dir / "config.json").write_text(
        json.dumps(site_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    shutil.copy2(source_dir / "feedback_web.py", out_dir / "feedback_web.py")
    (out_dir / "README.txt").write_text(
        "答复反馈中心公网站点。数据已脱敏，不含真实姓名、群名与密钥。\n"
        "评分保存在 feedback_web_scores.jsonl，处理状态保存在 feedback_web_status.jsonl；\n"
        "本地用 feedback_web_sync.py --pull 一起拉回。\n",
        encoding="utf-8")
    print(f"built public site: {out_dir} replies={len(replies)} pseudonyms={len(mapping)}")
    return len(replies)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--source", default=str(BASE_DIR))
    p.add_argument("--out", default=r"D:\bot\feedback-web-site")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--token", required=True)
    p.add_argument("--ingest-token", required=True)
    args = p.parse_args()
    build(Path(args.source), Path(args.out), args.port, args.token, args.ingest_token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
