#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jenkins cookie 到期前提醒 + 401/403 即时告警（owner 2026-12-18 17:21）。

- 解析 config.json -> jenkins.cookie 里 remember-me 的到期时间
  （base64: user:expireEpochMillis:hash），到期前 warn_days_before 天告警；
- 真实 Jenkins 请求返回 401/403 时，bot._jenkins_request 调 report_403() 即时告警；
- daemon 每 check_interval_seconds 主动探测 crumbIssuer，没人触发构建也能发现失效；
- 全部告警按 alert_cooldown_seconds 节流，状态存 jenkins_cookie_alert_state.json。

告警通道：私聊 alert_names（默认取 query_whitelist 里的人名）→ 可选 alert_group
→ 兜底 send_webhook。模块不 import bot，除发送时才惰性加载，避免拖慢 worker 启动。
"""
import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "jenkins_cookie_guard.log"
_LOCK = threading.Lock()

DEFAULTS = {
    "enabled": True,
    "warn_days_before": 2,
    "check_interval_seconds": 300,
    "alert_cooldown_seconds": 1800,
    "expiry_cooldown_seconds": 86400,
    "alert_names": [],
    "alert_group": "",
    "probe": True,
    "probe_path": "/crumbIssuer/api/json",
    "probe_timeout_seconds": 10,
    "state_file": "jenkins_cookie_alert_state.json",
}

NL = chr(10)


def log(level, msg):
    line = "[%s] [%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), level, msg)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + NL)
    except Exception:
        pass


def _read_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        log("WARN", "config read failed: %s: %s" % (type(exc).__name__, exc))
        return {}


def load_config():
    """unified_workers._run_worker 的 get_cfg 契约：每次循环重读配置。"""
    cfg = dict(DEFAULTS)
    raw = (_read_config().get("jenkins") or {}).get("cookie_alert") or {}
    if isinstance(raw, dict):
        cfg.update(raw)
    return cfg


def _cfg():
    return load_config()


def _state_path():
    return BASE_DIR / str(_cfg().get("state_file") or DEFAULTS["state_file"])


def _load_state():
    try:
        with open(_state_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_state(state):
    p = _state_path()
    tmp = str(p) + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
    except Exception as exc:
        log("WARN", "state save failed: %s: %s" % (type(exc).__name__, exc))


def parse_expiry(cookie):
    """remember-me = base64(user:expireEpochMillis:hash) -> epoch seconds."""
    for item in str(cookie or "").split(";"):
        item = item.strip()
        if "=" not in item or not item.lower().startswith("remember-me"):
            continue
        raw = item.split("=", 1)[1].strip()
        try:
            decoded = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode(
                "utf-8", "ignore")
            return float(int(decoded.split(":")[1])) / 1000.0
        except Exception:
            return None
    return None


def current_cookie():
    return str(((_read_config().get("jenkins") or {}).get("cookie") or ""))


def _alert_names():
    cfg = _cfg()
    names = [str(x).strip() for x in (cfg.get("alert_names") or []) if str(x).strip()]
    if names:
        return names
    # 默认取管理员白名单里的人名（排除 openDingTalkId 这类纯字母数字 ID）。
    out = []
    for x in (_read_config().get("query_whitelist") or []):
        name = str(x).strip()
        # openDingTalkId 是纯 ASCII 字母数字，中文姓名要保留（isalnum
        # 对汉字同样为 True，不能直接拿它当排除条件）。
        if name and not (name.isascii() and name.isalnum()):
            out.append(name)
    return out


def _send(msg):
    """Send one alert; return True when at least one channel succeeded."""
    ok = False
    try:
        import forward_msg as fwd
    except Exception as exc:
        fwd = None
        log("WARN", "forward_msg import failed: %s" % type(exc).__name__)
    if fwd:
        for name in _alert_names():
            try:
                fwd.send_forward("person", name, msg)
                ok = True
                log("INFO", "alert dm sent to %s" % name)
            except Exception as exc:
                log("WARN", "alert dm failed %s: %s" % (name, type(exc).__name__))
    group = str(_cfg().get("alert_group") or "").strip()
    if group:
        try:
            import bot
            bot.jenkins_group_finish(group, msg)
            ok = True
        except Exception as exc:
            log("WARN", "alert group failed: %s" % type(exc).__name__)
    if not ok:
        try:
            import bot
            bot.send_webhook(msg)
            ok = True
        except Exception as exc:
            log("WARN", "alert webhook fallback failed: %s" % type(exc).__name__)
    return ok


def notify(title, detail, key, now=None, cooldown=None):
    """Emit one alert, throttled by key + cooldown. Return True when sent."""
    cfg = _cfg()
    if not cfg.get("enabled", True):
        return False
    now = float(now if now is not None else time.time())
    cd = float(cooldown if cooldown is not None
               else cfg.get("alert_cooldown_seconds", 1800))
    with _LOCK:
        state = _load_state()
        if now - float(state.get(key) or 0) < cd:
            return False
        sent = _send("%s%s%s" % (title, NL, detail))
        if sent:
            state[key] = now
            state["last_alert"] = now
            _save_state(state)
            log("INFO", "alert sent key=%s title=%s" % (key, title))
        return sent


def clear_403():
    """Called after a successful probe so the next failure alerts immediately."""
    with _LOCK:
        state = _load_state()
        if state.get("403"):
            state["403"] = 0
            _save_state(state)
            log("INFO", "403 alert state cleared after successful probe")


def report_403(path="", detail="", now=None):
    """Called by bot._jenkins_request on 401/403: alert immediately."""
    exp = parse_expiry(current_cookie())
    exp_line = ("cookie 到期：%s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(exp))
                if exp else "cookie 到期时间无法解析")
    lines = [
        "- 现象：Jenkins API 返回 401/403（重定向登录页，会话已失效）",
        "- 请求：%s" % str(path or "")[:160],
        "- %s" % exp_line,
        "- 影响：构建状态/日志/触发构建会一直失败，直到更换 cookie",
        "- 处理：钉钉浏览器重新登录后，把新 Cookie 串更新到 config.json 的 jenkins.cookie（配置热加载，无需重启）",
    ]
    return notify("⚠️ Jenkins Cookie 已失效（403）", NL.join(lines),
                  "403", now=now)


def check_expiry(now=None):
    """Warn before (or right after) the remember-me token expires."""
    cfg = _cfg()
    if not cfg.get("enabled", True):
        return {"reason": "disabled"}
    now = float(now if now is not None else time.time())
    exp = parse_expiry(current_cookie())
    if exp is None:
        return {"reason": "no_expiry", "expire": None}
    left = exp - now
    days = float(cfg.get("warn_days_before", 2))
    stage = "expired" if left <= 0 else ("soon" if left <= days * 86400 else "ok")
    if stage == "ok":
        return {"reason": "ok", "expire": exp, "days_left": left / 86400}
    key = "expiry:%s:%s" % (int(exp), stage)
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(exp))
    left_line = ("已过期 %.1f 小时" % (-left / 3600) if stage == "expired"
                 else "剩余 %.1f 天" % (left / 86400))
    lines = [
        "- 到期时间：%s（%s）" % (when, left_line),
        "- 影响：到期后 Jenkins 状态/日志/触发构建会返回 403",
        "- 处理：钉钉浏览器重新登录后，把新 Cookie 串更新到 config.json 的 jenkins.cookie（热加载生效）",
        "- 新 cookie 的 remember-me 有效期通常 14 天，建议提前轮换",
    ]
    title = ("⚠️ Jenkins Cookie 已过期" if stage == "expired"
             else "⏰ Jenkins Cookie 即将过期")
    sent = notify(title, NL.join(lines), key, now=now,
                   cooldown=float(cfg.get("expiry_cooldown_seconds", 86400)))
    return {"reason": stage, "expire": exp, "days_left": left / 86400,
            "sent": sent}


def probe_once(now=None):
    """Read-only GET crumbIssuer to detect an expired cookie proactively."""
    cfg = _cfg()
    if not cfg.get("enabled", True) or not cfg.get("probe", True):
        return {"reason": "probe_disabled"}
    conf = _read_config()
    j = conf.get("jenkins") or {}
    base = str(j.get("base_url") or "").rstrip("/")
    if not base:
        return {"reason": "no_base_url"}
    url = base + str(cfg.get("probe_path") or DEFAULTS["probe_path"])
    req = urllib.request.Request(
        url, headers={"Accept": "application/json",
                      "Cookie": str(j.get("cookie") or "")})
    try:
        with urllib.request.urlopen(
                req, timeout=float(cfg.get("probe_timeout_seconds", 10))) as r:
            r.read(2048)
        clear_403()
        return {"reason": "ok", "code": 200}
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return {"reason": "auth_failed", "code": exc.code,
                    "sent": report_403(url, "", now=now)}
        return {"reason": "http", "code": exc.code}
    except Exception as exc:
        return {"reason": "error", "error": type(exc).__name__}


def check_once(now=None):
    expiry = check_expiry(now=now)
    probe = probe_once(now=now)
    return {"expiry": expiry, "probe": probe}


def daemon(cfg=None):
    """Polling loop for unified_workers._run_worker."""
    interval = max(30, int((cfg or _cfg()).get("check_interval_seconds", 300)))
    log("INFO", "jenkins cookie guard daemon started interval=%ss" % interval)
    while True:
        try:
            result = check_once()
            log("INFO", "jenkins cookie guard check: %s" %
                json.dumps(result, ensure_ascii=False)[:300])
        except Exception as exc:
            log("ERROR", "jenkins cookie guard check failed: %s: %s" %
                (type(exc).__name__, exc))
        time.sleep(interval)
