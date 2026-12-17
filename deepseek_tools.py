#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DeepSeek 官方「网页搜索与抓取」工具 API 封装。

接口（与 DeepSeek API 同源 Bearer 鉴权）：
    POST https://api.deepseek.com/v1/tools/search
    POST https://api.deepseek.com/v1/tools/fetch

文档：https://api-docs.deepseek.com/zh-cn/guides/search
- search: query(1~128 字符)、count(1~50)、ori_question、localization(字符串 IP)、need_content
- search 响应 results[]: title/url/snippet/summary/content/site_name/date/authority/rerank_score
- fetch: {"url": ...} -> {"title": ..., "content": ...}（Markdown 正文）
- 计费：每个成功请求 $0.75/1000 次；空结果、失败、超时不计费
- 408 / 429 / 5xx 可重试，其余 4xx 不要原样重试

设计要点：
- 不硬编码密钥：优先 deepseek_tools.api_key，回退 llm.providers.deepseek.api_key
- config.json 按 mtime 热加载（与 bot.py 的配置热更新行为一致）
- 结果映射成项目既有的 {title, url, snippet} 结构，额外字段供上层直接使用
- configure() 支持进程内覆盖配置，方便单测与临时开关
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
FALLBACK_LOG_PATH = os.path.join(BASE_DIR, "deepseek_tools.log")

DEFAULT_CONFIG = {
    "enabled": True,
    "search_url": "https://api.deepseek.com/v1/tools/search",
    "fetch_url": "https://api.deepseek.com/v1/tools/fetch",
    "api_key": "",                 # 留空则复用 llm.providers.deepseek.api_key
    "localization": "",            # 可选：用于本地化结果的 IP 字符串
    "need_content": True,          # search 直接带回正文，省掉逐条 fetch
    "timeout_seconds": 15,
    "max_retries": 2,
    "retry_backoff_seconds": 0.6,
    "fallback_to_legacy": True,    # 失败/空结果时回退百度+Bing / urllib+curl
    "skip_local_rank": True,       # 保留 DeepSeek 的语义 rerank 顺序
    "max_response_bytes": 4000000,
}

_OVERRIDES = {}
_CACHE = {"sig": None, "cfg": None}


def _log(level, msg):
    """复用 bot.log（如果在同一进程里），独立调用时写自己的日志。"""
    mod = sys.modules.get("bot")
    fn = getattr(mod, "log", None) if mod else None
    if callable(fn):
        try:
            fn(level, msg)
            return
        except Exception:
            pass
    line = "[%s] [%s] %s" % (
        time.strftime("%Y-%m-%d %H:%M:%S"), level, msg)
    try:
        with open(FALLBACK_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _signature():
    try:
        st = os.stat(CONFIG_PATH)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def configure(overrides=None, **kwargs):
    """进程内覆盖配置（测试/临时开关用）；reset_config() 可清除。"""
    if isinstance(overrides, dict):
        _OVERRIDES.update(overrides)
    _OVERRIDES.update(kwargs)
    return dict(load_config())


def reset_config():
    """清除进程内覆盖并强制下次重新读取 config.json。"""
    _OVERRIDES.clear()
    _CACHE["sig"] = None
    _CACHE["cfg"] = None


def load_config(force=False):
    """读取 deepseek_tools 配置 + 解析 api_key，结果按 config.json mtime 缓存。"""
    sig = _signature()
    if force or _CACHE["sig"] != sig or _CACHE["cfg"] is None:
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                full = json.load(f)
        except Exception as exc:
            _log("WARN", "deepseek_tools config load failed: %s" % type(exc).__name__)
            full = {}
        cfg = dict(DEFAULT_CONFIG)
        section = full.get("deepseek_tools") or {}
        if isinstance(section, dict):
            cfg.update(section)
        providers = (full.get("llm") or {}).get("providers") or {}
        ds_provider = providers.get("deepseek") or {}
        cfg["_api_key"] = str(
            cfg.get("api_key") or ds_provider.get("api_key") or ""
        ).strip()
        _CACHE["sig"] = sig
        _CACHE["cfg"] = cfg
    out = dict(_CACHE["cfg"])
    if _OVERRIDES:
        out.update(_OVERRIDES)
        if _OVERRIDES.get("api_key"):
            out["_api_key"] = str(_OVERRIDES["api_key"]).strip()
    return out


def enabled(cfg=None):
    """是否启用：配置开关 + 有可用 API Key。"""
    try:
        cfg = cfg or load_config()
        return bool(cfg.get("enabled")) and bool(cfg.get("_api_key"))
    except Exception:
        return False


def _post(path, body, cfg=None):
    """POST 一个工具 API，408/429/5xx 与网络异常做有限重试。"""
    cfg = cfg or load_config()
    key = str(cfg.get("_api_key") or "")
    if not key:
        raise RuntimeError("deepseek api_key not configured")
    url = str(cfg.get(path + "_url") or DEFAULT_CONFIG[path + "_url"])
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
    }
    try:
        timeout = max(2.0, float(cfg.get("timeout_seconds", 15)))
        retries = max(0, int(cfg.get("max_retries", 2)))
        backoff = max(0.0, float(cfg.get("retry_backoff_seconds", 0.6)))
        max_bytes = int(cfg.get("max_response_bytes", 4000000))
    except (TypeError, ValueError):
        timeout, retries, backoff, max_bytes = 15.0, 2, 0.6, 4000000
    last = ""
    for attempt in range(retries + 1):
        if attempt:
            time.sleep(backoff * attempt)
        try:
            req = urllib.request.Request(url, data=payload, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(max_bytes).decode("utf-8", "ignore")
            return json.loads(raw)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "ignore")[:200]
            except Exception:
                pass
            last = "HTTP %s: %s" % (exc.code, detail)
            if exc.code in (408, 429, 500, 502, 503, 504) and attempt < retries:
                _log("WARN", "deepseek %s retry %d after %s" % (path, attempt + 1, last))
                continue
            raise RuntimeError(last)
        except Exception as exc:
            last = "%s: %s" % (type(exc).__name__, str(exc)[:160])
            if attempt < retries:
                _log("WARN", "deepseek %s retry %d after %s" % (path, attempt + 1, last))
                continue
            raise RuntimeError(last)
    raise RuntimeError(last or "deepseek %s failed" % path)


def search(query, count=6, ori_question="", need_content=None, cfg=None):
    """网页搜索，返回既有 {title,url,snippet} 结构 + DeepSeek 扩展字段。

    失败时抛异常，无结果返回 []，由调用方决定是否回退旧引擎。
    """
    cfg = cfg or load_config()
    q = str(query or "").strip()
    if not q:
        return []
    q = q[:128]                      # 官方 query 上限 128 Unicode 字符
    try:
        n = max(1, min(50, int(count)))
    except (TypeError, ValueError):
        n = 6
    want_content = (bool(cfg.get("need_content", True))
                    if need_content is None else bool(need_content))
    body = {"query": q, "count": n, "need_content": want_content}
    oq = str(ori_question or "").strip()[:128]
    if oq:
        body["ori_question"] = oq
    loc = str(cfg.get("localization") or "").strip()
    if loc:
        body["localization"] = loc
    t0 = time.time()
    data = _post("search", body, cfg)
    rows = (data or {}).get("results") or []
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        u = str(r.get("url") or "").strip()
        if not u.startswith("http"):
            continue
        out.append({
            "title": str(r.get("title") or "").strip(),
            "url": u,
            "snippet": str(r.get("snippet") or "").strip(),
            "summary": str(r.get("summary") or "").strip(),
            "content": str(r.get("content") or "").strip(),
            "site_name": str(r.get("site_name") or "").strip(),
            "site_icon": str(r.get("site_icon") or "").strip(),
            "date": r.get("date"),
            "authority": r.get("authority"),
            "rerank_score": r.get("rerank_score"),
            "_source": "deepseek",
        })
    _log("INFO", "deepseek search q=%r count=%d results=%d %.2fs"
                 % (q[:40], n, len(out), time.time() - t0))
    return out


def fetch(url, cfg=None):
    """网页抓取，返回 {"title": ..., "content": ...}（content 为 Markdown）。"""
    cfg = cfg or load_config()
    u = str(url or "").strip()
    if not u.lower().startswith(("http://", "https://")):
        raise RuntimeError("deepseek fetch needs an http(s) url")
    t0 = time.time()
    data = _post("fetch", {"url": u[:8192]}, cfg)
    doc = {
        "title": str((data or {}).get("title") or "").strip(),
        "content": str((data or {}).get("content") or "").strip(),
    }
    _log("INFO", "deepseek fetch url=%s title=%s content_len=%d %.2fs"
                 % (u[:80], doc["title"][:40], len(doc["content"]), time.time() - t0))
    return doc
