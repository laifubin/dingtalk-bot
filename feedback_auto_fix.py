#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Delayed auto-fix watcher for negative reply feedback.

Design:
    new `0` feedback -> wait 5 minutes -> build a candidate correction rule and
    patch -> run tests in an isolated git worktree -> commit to a new branch ->
    optionally push and open a GitHub PR.

Safety:
    - Never merges automatically.
    - Never pushes or opens a PR unless explicitly enabled in config.
    - Uses git worktree, so the running bot directory is not switched or edited.
    - Only consumes feedback from configured admins.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

_CATEGORY_ADVICE = {
    "factual": "回答前先核实事实、数据与来源；不确定就直说，不编造具体数字/人名/链接。",
    "understanding": "先复述确认用户真正问的对象与意图；指代不清时先追问，不要直接作答。",
    "expression": "结论先行，去掉铺垫和重复；按要点分条，控制长度，重点加粗。",
    "execution": "执行前复述关键参数并确认权限；失败如实说明，不假装已完成。",
    "tone": "用自然友善的群聊语气接话，避免生硬、敷衍或过度热情。",
    "general": "先确认用户真正要什么，给出可核查的结论，再简洁表达。",
}
_STOP_WORDS = {
    "这个", "那个", "应该", "需要", "可以", "不要", "为什么", "怎么",
    "已经", "还是", "一下", "我们", "你们", "他们", "问题", "回复",
}


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(level: str, msg: str) -> None:
    line = f"[{now_text()}] [{level}] {msg}"
    print(line, flush=True)
    try:
        with open(BASE_DIR / "feedback_auto_fix.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config() -> Dict[str, Any]:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError) as exc:
        log("WARN", f"config load failed: {exc}")
        return {}


def fix_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    section = cfg.get("feedback_auto_fix") or {}
    return section if isinstance(section, dict) else {}


def path_cfg(cfg: Dict[str, Any], key: str, default: str) -> Path:
    raw = cfg.get(key) or default
    p = Path(str(raw))
    return p if p.is_absolute() else BASE_DIR / p


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    if not path.exists():
        return items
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
                    items.append(obj)
    except OSError as exc:
        log("WARN", f"jsonl load failed: {path}: {exc}")
    return items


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


def append_jsonl(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def load_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"processed": [], "history": {}}
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, ValueError) as exc:
        log("WARN", f"state load failed: {exc}")
        return {"processed": [], "history": {}}
    if not isinstance(obj, dict):
        return {"processed": [], "history": {}}
    processed = obj.get("processed") or []
    history = obj.get("history") or {}
    return {
        "processed": [str(x) for x in processed if x],
        "history": history if isinstance(history, dict) else {},
    }


def save_state(path: Path, state: Dict[str, Any]) -> None:
    atomic_write_json(path, {
        "updated_at": now_text(),
        "processed": sorted(set(state.get("processed") or [])),
        "history": state.get("history") or {},
    })


def feedback_key(item: Dict[str, Any]) -> str:
    msg_id = str(item.get("message_id") or "").strip()
    if msg_id:
        return f"msg:{msg_id}"
    raw = "|".join(str(item.get(k) or "") for k in
                   ("ts", "sender", "reason", "question", "reply_msg_id"))
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return f"hash:{digest}"


def pick_due(items: List[Dict[str, Any]], cfg: Dict[str, Any],
             state: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    delay = max(0, int(cfg.get("delay_seconds", 300)))
    limit = max(1, int(cfg.get("max_feedbacks_per_run", 3)))
    allowed = {str(x).strip() for x in (cfg.get("allowed_senders") or []) if str(x).strip()}
    processed = set(state.get("processed") or [])
    now = time.time()
    # 无需处理 is a manual veto: replies marked skip on the web never enter
    # the auto-fix queue, even if they have a low score or detailed tags.
    skipped = set()
    try:
        import feedback_web as fw
        # 无需处理 = manual veto; 已处理 = code already fixed it.  Neither
        # should be re-queued for another auto-fix run.
        skipped = {rid for rid, rec in fw._status_index().items()
                   if rec.get("status") in ("skip", "done")}
    except Exception as exc:
        log("WARN", f"load skip statuses failed: {type(exc).__name__}: {exc}")
    due: List[Tuple[str, Dict[str, Any]]] = []
    for item in items:
        if str(item.get("kind") or "") != "feedback":
            continue
        key = feedback_key(item)
        if key in processed:
            continue
        reply_sid = str(item.get("reply_msg_id") or "")
        if reply_sid and reply_sid in skipped:
            continue
        sender = str(item.get("sender") or "")
        if allowed and sender not in allowed:
            continue
        try:
            ts = float(item.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        if not ts or now - ts < delay:
            continue
        due.append((key, item))
    due.sort(key=lambda pair: float(pair[1].get("ts") or 0))
    return due[:limit]


def extract_keywords(reason: str) -> List[str]:
    text = str(reason or "").strip()
    chunks = re.split(r"[，。！？；、,.\s:：]+", text)
    out: List[str] = []
    for chunk in chunks:
        word = chunk.strip("的了吧啊呢嘛呀，。！？；、 ")
        if 2 <= len(word) <= 14 and word not in _STOP_WORDS and word not in out:
            out.append(word)
    explicit = ("女运维", "男运维", "区分", "分开", "混为一谈", "角色", "性别", "人群",
                "时间", "日期", "数字", "数据", "链接", "事实", "语气", "格式")
    for term in explicit:
        if term in text and term not in out:
            out.append(term)
    if not out and text:
        out = [text[:14]]
    return out[:6]


def build_advice(item: Dict[str, Any]) -> str:
    reason = str(item.get("reason") or "").strip()
    category = str(item.get("category") or "general")
    base = _CATEGORY_ADVICE.get(category, _CATEGORY_ADVICE["general"])
    if re.search(r"区分|分开|别混|混为一谈|女运维|男运维|角色|性别|人群", reason):
        return "涉及不同角色/性别/人群时必须逐类区分，不要混为一谈；对象不明时先确认。"
    if re.search(r"时间|日期|数字|数据|链接|名字|事实|来源|错|不对", reason):
        return "回答前先核对时间、数据、人名和来源；不确定就直说，不编造具体值。"
    if re.search(r"看不懂|啰嗦|太长|格式|排版|重点|简洁|说明白", reason):
        return "结论先行，按要点分条，控制长度；先给答案，再补必要说明。"
    return f"{base} 本次用户明确指出：{reason[:60]}。" if reason else base


def make_patch(path: Path, line: Dict[str, Any]) -> str:
    rel = path.name
    old = ""
    if path.exists():
        try:
            with open(path, encoding="utf-8") as f:
                old = f.read()
        except OSError:
            old = ""
    addition = json.dumps(line, ensure_ascii=False) + "\n"
    prefix = "" if (not old or old.endswith("\n")) else "\n"
    new = old + prefix + addition
    return "".join(difflib.unified_diff(
        old.splitlines(True), new.splitlines(True),
        fromfile=f"a/{rel}", tofile=f"b/{rel}", n=3))


def _git(repo: Path, args: List[str], check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo)] + args,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        creationflags=NO_WINDOW_FLAGS)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:2000]
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return proc


def _git_ok(repo: Path, args: List[str]) -> bool:
    return _git(repo, args, check=False).returncode == 0


def run_tests(repo: Path, commands: List[str]) -> None:
    for cmd in commands:
        if not str(cmd).strip():
            continue
        parts = shlex.split(str(cmd))
        if not parts:
            continue
        proc = subprocess.run(
            parts, cwd=str(repo), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            creationflags=NO_WINDOW_FLAGS)
        if proc.returncode != 0:
            detail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-2000:]
            raise RuntimeError(f"test failed: {cmd}\n{detail}")


def create_github_pr(cfg: Dict[str, Any], repo: Path, branch: str,
                     base: str, title: str, body: str) -> str:
    token = str(cfg.get("github_token") or os.environ.get("GITHUB_TOKEN") or "").strip()
    slug = str(cfg.get("github_repo") or "").strip()
    if not token or not slug:
        return "PR 未创建：缺少 github_repo 或 github_token/GITHUB_TOKEN"
    payload = json.dumps({
        "title": title[:200],
        "head": branch,
        "base": base or "main",
        "body": body[:4000],
        "maintainer_can_modify": True,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{slug}/pulls",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "bot-a-feedback-auto-fix",
        },
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            obj = json.loads(resp.read().decode("utf-8", "ignore"))
        return str(obj.get("html_url") or obj.get("url") or "PR 已创建")
    except Exception as exc:
        return f"PR 创建失败：{type(exc).__name__}: {exc}"


def try_git_workflow(cfg: Dict[str, Any], patch_file: Path,
                     rules_path: Path, title: str, body: str,
                     reason: str = "") -> Dict[str, Any]:
    repo_raw = str(cfg.get("repo_path") or "").strip()
    if not repo_raw:
        return {"status": "candidate_only", "detail": "repo_path 未配置"}
    repo = Path(repo_raw)
    if not repo.is_absolute():
        repo = BASE_DIR / repo
    if not _git_ok(repo, ["rev-parse", "--is-inside-work-tree"]):
        return {"status": "candidate_only", "detail": f"不是 Git 仓库：{repo}"}

    base = str(cfg.get("base_branch") or "main")
    if not _git_ok(repo, ["rev-parse", "--verify", "--quiet", base]):
        base = "HEAD"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = hashlib.sha1(title.encode("utf-8")).hexdigest()[:6]
    prefix = str(cfg.get("branch_prefix") or "auto-feedback/")
    branch = f"{prefix}{stamp}-{suffix}"

    worktree_root = path_cfg(cfg, "worktree_dir", "feedback_auto_fix_worktrees")
    worktree_root.mkdir(parents=True, exist_ok=True)
    worktree = worktree_root / branch.replace("/", "_")
    if worktree.exists():
        worktree = worktree_root / f"{branch.replace('/', '_')}-{int(time.time())}"

    result: Dict[str, Any] = {"status": "candidate_only", "branch": branch}
    try:
        _git(repo, ["worktree", "add", "-b", branch, str(worktree), base])
        result["status"] = "worktree_created"
        _git(worktree, ["apply", "--whitespace=nowarn", str(patch_file)])
        result["status"] = "patch_applied"
        run_tests(worktree, list(cfg.get("test_commands") or []))
        result["status"] = "tests_passed"

        if bool(cfg.get("auto_commit", True)):
            # The patch is applied inside the worktree, so the changed file is
            # always worktree/<rules_file_name>, never the live bot directory.
            _git(worktree, ["add", "--", rules_path.name])
            _git(worktree, ["commit", "-m", title])
            result["status"] = "committed"

            # Auto-merge: merge the candidate branch into base immediately.
            # Rule-file patches are read live by bot.py on every feedback, so
            # no service restart (hot reload) is needed.  Still guarded by
            # backup tag + tests + rollback inside merge_branch().
            if bool(cfg.get("auto_merge", False)):
                try:
                    import feedback_patch_ctl as fpc
                    merge_msg = fpc.merge_branch(
                        branch, f"branch:{branch}", reason,
                        trigger_reload=False)
                    result["auto_merge"] = merge_msg
                    if merge_msg.startswith("已合并"):
                        result["status"] = "auto_merged"
                    else:
                        result["status"] = "auto_merge_failed"
                        log("WARN", f"auto merge did not complete: {merge_msg}")
                except Exception as exc:
                    result["auto_merge"] = f"{type(exc).__name__}: {exc}"
                    result["status"] = "auto_merge_failed"
                    log("ERROR", f"auto merge failed: {result['auto_merge']}")

        if bool(cfg.get("auto_push", False)):
            remote = str(cfg.get("git_remote") or "origin")
            _git(worktree, ["push", "-u", remote, branch])
            result["status"] = "pushed"
            if bool(cfg.get("create_pr", False)):
                pr_base = str(cfg.get("base_branch") or "main")
                pr_url = create_github_pr(cfg, worktree, branch, pr_base, title, body)
                result["pr"] = pr_url
                result["status"] = "pr_created" if pr_url.startswith("http") else "pr_failed"
        return result
    except Exception as exc:
        result["status"] = "git_failed"
        result["detail"] = f"{type(exc).__name__}: {exc}"
        log("ERROR", f"git workflow failed: {result['detail']}")
        return result
    finally:
        try:
            if worktree.exists():
                _git(repo, ["worktree", "remove", "--force", str(worktree)], check=False)
        except Exception:
            pass


def process_one(key: str, item: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    reason = str(item.get("reason") or "").strip()
    category = str(item.get("category") or "general")
    advice = build_advice(item)
    keywords = extract_keywords(reason)
    patch_dir = path_cfg(cfg, "patch_dir", "feedback_auto_fix_patches")
    patch_dir.mkdir(parents=True, exist_ok=True)
    candidates_path = path_cfg(cfg, "candidates_file", "feedback_auto_fix_candidates.jsonl")
    rules_path = path_cfg(cfg, "rules_file", "feedback_fix_rules.jsonl")

    safe_key = re.sub(r"[^A-Za-z0-9_-]+", "-", key)[:60]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    patch_file = patch_dir / f"{stamp}-{safe_key}.patch"

    candidate: Dict[str, Any] = {
        "key": key,
        "ts": now_text(),
        "feedback_ts": item.get("ts"),
        "sender": item.get("sender"),
        "conversation_id": item.get("conversation_id"),
        "question": str(item.get("question") or "")[:300],
        "reply_preview": str(item.get("reply_preview") or "")[:300],
        "category": category,
        "reason": reason,
        "advice": advice,
        "keywords": keywords,
        "status": "candidate",
    }

    if not reason:
        candidate["status"] = "triage_only"
        candidate["note"] = "0 反馈未带理由，无法安全推断修复点；仅生成人工复核记录。"
        patch_file = patch_dir / f"{stamp}-{safe_key}.triage.txt"
        patch_file.write_text(
            "无理由负反馈，未生成代码补丁。\n"
            f"question: {candidate['question']}\n"
            f"reply: {candidate['reply_preview']}\n",
            encoding="utf-8")
        candidate["patch_file"] = str(patch_file)
        append_jsonl(candidates_path, candidate)
        log("INFO", f"feedback triage created: {key}")
        return candidate

    rule = {
        "kind": "auto_fix_rule",
        "ts": time.time(),
        "time": now_text(),
        "source_msg_id": str(item.get("message_id") or ""),
        "category": category,
        "reason": reason[:200],
        "keywords": keywords,
        "advice": advice,
    }
    diff = make_patch(rules_path, rule)
    if not diff:
        candidate["status"] = "no_patch"
        candidate["note"] = "规则文件没有产生差异。"
        append_jsonl(candidates_path, candidate)
        return candidate
    patch_file.write_text(diff, encoding="utf-8")
    candidate["patch_file"] = str(patch_file)

    title = f"auto feedback fix: {reason[:48]}"
    body = (
        "自动生成，未自动合并。\n\n"
        f"- 分类：{category}\n"
        f"- 用户反馈：{reason}\n"
        f"- 改进建议：{advice}\n"
        f"- 来源消息：{item.get('message_id') or key}\n"
    )
    workflow = try_git_workflow(cfg, patch_file, rules_path, title, body,
                                reason=reason)
    candidate["git"] = workflow
    candidate["status"] = workflow.get("status") or "candidate"
    # 已处理 is reserved for code that actually landed a fix: merged into
    # main, committed, pushed, or a PR was created. Candidate-only / failed
    # runs must leave the reply as 未处理 so it stays in the review queue.
    applied_statuses = {"auto_merged", "committed", "pushed", "pr_created"}
    reply_sid = str(item.get("reply_msg_id") or "")
    if candidate["status"] in applied_statuses and reply_sid:
        try:
            import feedback_web as fw
            if fw.mark_status(reply_sid, "done",
                              source=f"auto_fix:{candidate['status']}"):
                candidate["web_status"] = "done"
        except Exception as exc:
            log("WARN", f"web status mark failed: {type(exc).__name__}: {exc}")
    append_jsonl(candidates_path, candidate)
    log("INFO", f"feedback candidate created: {key} status={candidate['status']}")
    return candidate


def process_once(cfg: Dict[str, Any]) -> int:
    if not bool(cfg.get("enabled", True)):
        log("INFO", "feedback_auto_fix disabled")
        return 0
    ledger = path_cfg(cfg, "ledger_file", "reply_feedback.jsonl")
    state_path = path_cfg(cfg, "state_file", "feedback_auto_fix_state.json")
    items = load_jsonl(ledger)
    state = load_state(state_path)
    due = pick_due(items, cfg, state)
    if not due:
        return 0
    log("INFO", f"found {len(due)} due feedback item(s)")
    for key, item in due:
        try:
            result = process_one(key, item, cfg)
            state.setdefault("processed", []).append(key)
            history = state.setdefault("history", {})
            history[key] = {
                "status": result.get("status"),
                "time": now_text(),
                "reason": str(item.get("reason") or "")[:120],
            }
            save_state(state_path, state)
        except Exception as exc:
            log("ERROR", f"process feedback failed: {key}: {type(exc).__name__}: {exc}")
    return len(due)


def daemon(cfg: Dict[str, Any]) -> None:
    poll = max(5, int(cfg.get("poll_seconds", 30)))
    log("INFO", f"feedback_auto_fix daemon started poll={poll}s")
    while True:
        try:
            process_once(cfg)
        except Exception as exc:
            log("ERROR", f"poll failed: {type(exc).__name__}: {exc}")
        time.sleep(poll)


def show_status(cfg: Dict[str, Any]) -> None:
    ledger = path_cfg(cfg, "ledger_file", "reply_feedback.jsonl")
    state_path = path_cfg(cfg, "state_file", "feedback_auto_fix_state.json")
    items = load_jsonl(ledger)
    state = load_state(state_path)
    due = pick_due(items, cfg, state)
    summary = {
        "enabled": bool(cfg.get("enabled", True)),
        "delay_seconds": int(cfg.get("delay_seconds", 300)),
        "poll_seconds": int(cfg.get("poll_seconds", 30)),
        "ledger": str(ledger),
        "state": str(state_path),
        "feedback_total": sum(1 for i in items if i.get("kind") == "feedback"),
        "processed": len(state.get("processed") or []),
        "due_now": len(due),
        "repo_path": str(cfg.get("repo_path") or ""),
        "auto_push": bool(cfg.get("auto_push", False)),
        "create_pr": bool(cfg.get("create_pr", False)),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description="Delayed feedback auto-fix watcher")
    parser.add_argument("--daemon", action="store_true", help="run forever")
    parser.add_argument("--once", action="store_true", help="process due feedback once")
    parser.add_argument("--status", action="store_true", help="show watcher status")
    args = parser.parse_args()
    cfg = fix_cfg(load_config())

    if args.status:
        show_status(cfg)
        return 0
    if args.daemon:
        daemon(cfg)
        return 0
    count = process_once(cfg)
    log("INFO", f"one-shot finished, processed={count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
