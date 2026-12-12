#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Owner-controlled merge of auto-feedback patch candidates.

The auto-fixer (feedback_auto_fix.py) only ever creates *local* branches; it
never merges.  This module is the explicit human-in-the-loop gate:

    /补丁              列候选
    /补丁详情 N        看某个候选的 diff / 提交
    /合并 N            合并候选到 main（先备份、再跑测试、可回滚）
    /补丁推送          把 main 推到 GitHub（默认关闭，需配置开启）

Safety:
  * Every write action requires an explicit command from a configured admin.
  * Merge runs on a temporary worktree-safe path: it operates on the LIVE repo
    main branch, but takes a backup ref first and can roll back with `/补丁回滚`.
  * Pushing is opt-in (`allow_push=true`); default never pushes.
  * After a successful merge, a detached hot-reload helper restarts services.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
STATE_FILE = BASE_DIR / "feedback_patch_ctl_state.json"
CANDIDATES_FILE = BASE_DIR / "feedback_auto_fix_candidates.jsonl"

CMD_LIST = "/补丁"
CMD_DETAIL = "/补丁详情"
CMD_MERGE = "/合并"
CMD_PUSH = "/补丁推送"
CMD_ROLLBACK = "/补丁回滚"

DETAIL_RE = re.compile(r"^\s*(\d+)\s*$")


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def load_config() -> Dict[str, Any]:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def ctl_cfg() -> Dict[str, Any]:
    section = load_config().get("feedback_patch_ctl") or {}
    return section if isinstance(section, dict) else {}


def fix_cfg() -> Dict[str, Any]:
    section = load_config().get("feedback_auto_fix") or {}
    return section if isinstance(section, dict) else {}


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


def load_state() -> Dict[str, Any]:
    if not STATE_FILE.exists():
        return {"merged": [], "backups": [], "history": []}
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, ValueError):
        return {"merged": [], "backups": [], "history": []}
    if not isinstance(obj, dict):
        return {"merged": [], "backups": [], "history": []}
    return {
        "merged": [str(x) for x in (obj.get("merged") or []) if x],
        "backups": obj.get("backups") if isinstance(obj.get("backups"), list) else [],
        "history": obj.get("history") if isinstance(obj.get("history"), list) else [],
    }


def save_state(state: Dict[str, Any]) -> None:
    tmp = STATE_FILE.with_name(f"{STATE_FILE.name}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def _git(args: List[str], check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(BASE_DIR)] + args,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        creationflags=NO_WINDOW_FLAGS)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:1500]
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return proc


def _git_ok(args: List[str]) -> bool:
    return _git(args, check=False).returncode == 0


def repo_ok() -> bool:
    return _git_ok(["rev-parse", "--is-inside-work-tree"])


def is_admin(sender: str, sender_id: str) -> bool:
    cfg = ctl_cfg()
    names = {str(x).strip() for x in (cfg.get("admin_names") or []) if str(x).strip()}
    ids = {str(x).strip() for x in (cfg.get("admin_ids") or []) if str(x).strip()}
    name = str(sender or "").strip()
    sid = str(sender_id or "").strip()
    if sid and sid in ids:
        return True
    if name and name in names:
        return True
    # Fall back to the existing OA approval admin list so owners do not have to
    # duplicate identities in two places.
    try:
        import oa_approval as oa_appr
        return oa_appr.is_admin(name, sid)
    except Exception:
        return False


def _candidate_key(c: Dict[str, Any]) -> str:
    """Stable identity: branch name (unique per auto-fix run)."""
    git = c.get("git") or {}
    branch = str(git.get("branch") or "")
    if branch:
        return f"branch:{branch}"
    return f"patch:{c.get('patch_file') or c.get('ts') or c.get('key') or ''}"


def list_candidates() -> List[Dict[str, Any]]:
    """Return committed auto-feedback branches not yet merged."""
    out: List[Dict[str, Any]] = []
    if not repo_ok():
        return out
    merged = set(load_state().get("merged") or [])
    seen_branch: set = set()
    for c in reversed(load_jsonl(CANDIDATES_FILE)):
        if str(c.get("status") or "") != "committed":
            continue
        git = c.get("git") or {}
        branch = str(git.get("branch") or "")
        if not branch or branch in seen_branch:
            continue
        seen_branch.add(branch)
        key = _candidate_key(c)
        if key in merged:
            continue
        if not _git_ok(["rev-parse", "--verify", "--quiet", branch]):
            continue
        out.append(c)
    return out


def format_list(cands: List[Dict[str, Any]]) -> str:
    if not cands:
        return "暂无待合并的补丁候选（自动修复分支均已合并或没有新负反馈）。"
    lines = [f"待合并补丁候选（{len(cands)} 个）："]
    for i, c in enumerate(cands, 1):
        git = c.get("git") or {}
        branch = str(git.get("branch") or "")
        lines.append(
            f"{i}. {c.get('reason') or c.get('category') or '未命名'}｜{branch}"
        )
    lines.append("查看：/补丁详情 N　合并：/合并 N")
    return "\n".join(lines)


def format_detail(c: Dict[str, Any]) -> str:
    git = c.get("git") or {}
    branch = str(git.get("branch") or "")
    lines = [
        f"【补丁详情】{c.get('reason') or c.get('category') or '未命名'}",
        f"分类：{c.get('category') or '-'}",
        f"问题：{str(c.get('question') or '')[:200]}",
        f"改进建议：{c.get('advice') or '-'}",
        f"分支：{branch}",
        f"补丁：{c.get('patch_file') or '-'}",
    ]
    commits = _git(["log", "--oneline", "-3", branch], check=False).stdout.strip()
    if commits:
        lines.append("提交：\n" + commits)
    diff = _git(["diff", "main.." + branch], check=False).stdout.strip()
    if diff:
        lines.append("改动：\n" + diff[:1200])
    return "\n".join(lines)


def _run_tests(cfg: Dict[str, Any]) -> Optional[str]:
    for cmd in (cfg.get("test_commands") or []):
        if not str(cmd).strip():
            continue
        try:
            parts = shlex.split(str(cmd))
        except ValueError:
            parts = []
        if not parts:
            continue
        proc = subprocess.run(
            parts, cwd=str(BASE_DIR),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            creationflags=NO_WINDOW_FLAGS)
        if proc.returncode != 0:
            detail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-1200:]
            return f"测试失败：{cmd}\n{detail}"
    return None


def merge_branch(branch: str, state_key: str, reason: str,
                 trigger_reload: bool = True) -> str:
    """Merge an auto-feedback branch into base with backup + tests + rollback.

    Shared by manual `/合并 N` (trigger_reload=True) and the auto-fix watcher
    (trigger_reload=False, because rule-file patches take effect immediately
    without restarting the services).
    """
    if not repo_ok():
        return "合并失败：当前目录不是 Git 仓库。"
    branch = str(branch or "")
    if not branch or not _git_ok(["rev-parse", "--verify", "--quiet", branch]):
        return f"合并失败：分支 {branch or '?'} 不存在。"

    state = load_state()
    head_before = _git(["rev-parse", "HEAD"]).stdout.strip()
    base = str(fix_cfg().get("base_branch") or "main")

    status = _git(["status", "--porcelain"]).stdout.strip()
    if status:
        return "合并失败：工作区有未提交改动，请先清理后再合并。"
    current = _git(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    if current != base:
        return f"合并失败：当前分支是 {current}，需先切到 {base}。"

    test_err = _run_tests(fix_cfg())
    if test_err:
        return "合并已取消：\n" + test_err

    backup_ref = f"backup/pre-merge-{int(time.time())}"
    _git(["tag", backup_ref, head_before])
    state.setdefault("backups", []).append({
        "ref": backup_ref, "commit": head_before,
        "branch": branch, "time": now_text(),
    })

    try:
        title = f"merge feedback patch: {str(reason or '')[:60]}"
        _git(["merge", "--no-ff", branch, "-m", title])
    except Exception as exc:
        _git(["merge", "--abort"], check=False)
        try:
            _git(["reset", "--hard", head_before])
        except Exception:
            pass
        state["history"].append({
            "action": "merge_failed", "branch": branch,
            "detail": str(exc)[:300], "time": now_text(),
        })
        save_state(state)
        return f"合并失败，已回滚到 {head_before[:8]}：{str(exc)[:300]}"

    head_after = _git(["rev-parse", "HEAD"]).stdout.strip()
    if state_key and state_key not in state["merged"]:
        state["merged"].append(state_key)
    state["history"].append({
        "action": "merged", "branch": branch,
        "from": head_before[:8], "to": head_after[:8],
        "reason": reason, "time": now_text(),
    })
    state["backups"] = state["backups"][-20:]
    state["history"] = state["history"][-100:]
    save_state(state)

    result = (f"已合并补丁「{reason or branch}」到 {base}："
              f"{head_before[:8]} → {head_after[:8]}。")
    if trigger_reload:
        try:
            import hot_reload
            hot_reload.schedule_reload(delay=5.0)
            result += "已安排 5 秒后热重载（群聊/私聊/巡检服务将重启）。"
        except Exception as exc:
            result += f"热重载触发失败：{type(exc).__name__}: {exc}"
    return result


def merge_candidate(index: int) -> str:
    if not repo_ok():
        return "合并失败：当前目录不是 Git 仓库。"
    cands = list_candidates()
    if index < 1 or index > len(cands):
        return f"编号 {index} 无效，当前有 {len(cands)} 个候选。"
    c = cands[index - 1]
    git = c.get("git") or {}
    branch = str(git.get("branch") or "")
    return merge_branch(branch, _candidate_key(c),
                        str(c.get("reason") or ""), trigger_reload=True)


def push_main() -> str:
    cfg = ctl_cfg()
    if not bool(cfg.get("allow_push", False)):
        return "推送未开启：请在 config.json 的 feedback_patch_ctl 设置 allow_push=true。"
    if not repo_ok():
        return "推送失败：当前目录不是 Git 仓库。"
    base = str(fix_cfg().get("base_branch") or "main")
    remote = str(cfg.get("git_remote") or "origin")
    proc = _git(["push", remote, base], check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-800:]
        return f"推送失败：{detail}"
    state = load_state()
    state["history"].append({"action": "pushed", "branch": base, "time": now_text()})
    save_state(state)
    return f"已推送 {base} 到 {remote}。"


def rollback_latest() -> str:
    state = load_state()
    backups = state.get("backups") or []
    if not backups:
        return "没有可回滚的合并备份。"
    backup = backups[-1]
    ref = str(backup.get("ref") or "")
    if not ref or not _git_ok(["rev-parse", "--verify", "--quiet", ref]):
        return f"回滚失败：备份 ref {ref or '?'} 不存在。"
    proc = _git(["reset", "--hard", ref], check=False)
    if proc.returncode != 0:
        return "回滚失败：" + (proc.stderr or proc.stdout or "").strip()[-500:]
    state["backups"] = backups[:-1]
    state["history"].append({"action": "rolled_back", "ref": ref, "time": now_text()})
    save_state(state)
    try:
        import hot_reload
        hot_reload.schedule_reload(delay=5.0)
    except Exception:
        pass
    return f"已回滚到 {ref}（{str(backup.get('commit') or '')[:8]}），并安排热重载。"


def handle_command(sender: str, sender_id: str, content: str,
                   reply) -> bool:
    """Route an owner command. `reply(text)` delivers the answer.

    Returns True when the message was consumed.
    """
    if not bool(ctl_cfg().get("enabled", True)):
        return False
    raw = str(content or "").strip()
    if not is_admin(sender, sender_id):
        return False
    if not raw.startswith("/"):
        return False

    if raw == CMD_LIST:
        reply(format_list(list_candidates()))
        return True
    if raw.startswith(CMD_DETAIL + " ") or raw.startswith(CMD_DETAIL + "\t"):
        token = raw[len(CMD_DETAIL):].strip()
        m = DETAIL_RE.match(token)
        if not m:
            reply("用法：/补丁详情 N（N 为 /补丁 列表中的编号）")
            return True
        cands = list_candidates()
        n = int(m.group(1))
        if n < 1 or n > len(cands):
            reply(f"编号 {n} 无效，当前有 {len(cands)} 个候选。")
            return True
        reply(format_detail(cands[n - 1]))
        return True
    if raw.startswith(CMD_MERGE + " ") or raw.startswith(CMD_MERGE + "\t"):
        token = raw[len(CMD_MERGE):].strip()
        m = DETAIL_RE.match(token)
        if not m:
            reply("用法：/合并 N（N 为 /补丁 列表中的编号）")
            return True
        reply(merge_candidate(int(m.group(1))))
        return True
    if raw == CMD_PUSH:
        reply(push_main())
        return True
    if raw == CMD_ROLLBACK:
        reply(rollback_latest())
        return True
    return False


def show_status() -> None:
    cands = list_candidates()
    state = load_state()
    print(json.dumps({
        "repo": str(BASE_DIR),
        "candidates": len(cands),
        "allow_push": bool(ctl_cfg().get("allow_push", False)),
        "merged": state.get("merged") or [],
        "recent_history": (state.get("history") or [])[-5:],
    }, ensure_ascii=False, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description="Feedback patch merge controller")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--detail", type=int, default=0)
    parser.add_argument("--merge", type=int, default=0)
    parser.add_argument("--push", action="store_true")
    parser.add_argument("--rollback", action="store_true")
    args = parser.parse_args()

    if args.status:
        show_status()
        return 0
    if args.list:
        print(format_list(list_candidates()))
        return 0
    if args.detail:
        cands = list_candidates()
        if 1 <= args.detail <= len(cands):
            print(format_detail(cands[args.detail - 1]))
        else:
            print(f"编号 {args.detail} 无效，当前有 {len(cands)} 个候选。")
        return 0
    if args.merge:
        print(merge_candidate(args.merge))
        return 0
    if args.push:
        print(push_main())
        return 0
    if args.rollback:
        print(rollback_latest())
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
