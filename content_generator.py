# -*- coding: utf-8 -*-
"""Content generators for cron jobs (dynamic content produced at fire time).

Design:
  * Kept out of bot.py / group_services.py: the scheduler runs in the
    unified_workers process, which must stay decoupled from chat services.
  * `bot` is imported lazily, only when a dynamic generator actually runs,
    so a static-message job never pays the import cost and a broken chat
    module cannot stop the worker loop.
  * Every generator returns plain markdown text; daemon sends it through the
    same `+messages-send --markdown -` path as static messages.
"""
import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_TIMEOUT = 90.0
TYPES = ("text", "websearch", "llm", "image", "text2image", "followup", "file_items")
BASE_DIR = Path(__file__).resolve().parent
# Keys read from config.json:scheduler_file_items.allowed_roots.  An empty
# list means "only paths inside this project directory".
_FILE_ITEMS_TEXT_KEYS = ("card", "text", "content", "body", "t", "title")

LLM_SYSTEM = (
    "你是钉钉群里的定时任务内容生成器。根据给定的提示词，直接产出这次要推送的内容，"
    "不要寒暄、不要解释你是谁、不要输出提示词本身。用简洁的中文 markdown，结论优先。"
)


def _bot():
    import bot
    return bot


def _strip(text: str) -> str:
    bot = _bot()
    fn = getattr(bot, "_strip_control_chars", None)
    return fn(text) if callable(fn) else str(text or "")


def _gen_llm(spec: Dict[str, Any]) -> Tuple[Optional[str], str]:
    prompt = str(spec.get("prompt") or "").strip()
    if not prompt:
        return None, "generator 缺少 prompt"
    bot = _bot()
    msgs = [{"role": "system", "content": str(spec.get("system") or LLM_SYSTEM)},
            {"role": "user", "content": prompt}]
    out = bot.llm_request(msgs,
                          max_tokens=spec.get("max_tokens"),
                          temperature=spec.get("temperature"))
    return (_strip(out) if out else None), ("" if out else "LLM 返回空内容")


def _gen_websearch(spec: Dict[str, Any]) -> Tuple[Optional[str], str]:
    prompt = str(spec.get("prompt") or "").strip()
    keyword = str(spec.get("keyword") or prompt).strip()
    if not prompt:
        return None, "generator 缺少 prompt"
    bot = _bot()
    out = bot.websearch_answer(keyword, prompt,
                               extra_rules=str(spec.get("extra_rules") or ""),
                               answer_mode=str(spec.get("answer_mode") or "general"))
    return (_strip(out) if out else None), ("" if out else "联网检索无结果")


def _gen_followup(spec: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """Answer/reference the content produced by an earlier job in the batch."""
    prev = str(spec.get("follow_text") or "").strip()
    if not prev:
        return None, "没有可引用的上一任务内容"
    prompt = str(spec.get("prompt") or "根据下面的内容给出答案并简要说明").strip()
    bot = _bot()
    msgs = [{"role": "system", "content": str(spec.get("system") or LLM_SYSTEM)},
            {"role": "user", "content": f"{prompt}\n\n参考内容：\n{prev[:2000]}"}]
    out = bot.llm_request(msgs,
                          max_tokens=spec.get("max_tokens"),
                          temperature=spec.get("temperature"))
    return (_strip(out) if out else None), ("" if out else "LLM 返回空内容")


def _gen_image(spec: Dict[str, Any]) -> Tuple[Optional[str], str]:
    caption = str(spec.get("caption") or spec.get("prompt") or "图片").splitlines()[0]
    source = str(spec.get("source") or "search").strip().lower()
    bot = _bot()
    urls, err = [], ""
    if source in ("generate", "text2image", "t2i"):
        prompt = str(spec.get("prompt") or "").strip()
        if not prompt:
            return None, "generator 缺少 prompt"
        url, err = bot.generate_image(prompt)
        if url:
            urls = [url]
    else:
        keyword = str(spec.get("keyword") or spec.get("prompt") or "").strip()
        if not keyword:
            return None, "generator 缺少 keyword/prompt"
        count = max(1, min(int(spec.get("count") or 1), 5))
        urls = bot.search_images(keyword, count=count) or []
    if not urls:
        return None, err or "没有拿到图片"
    lines = [f"**{caption}**"] + [f"![]({u})" for u in urls]
    return _strip("\n\n".join(lines)), ""


def _file_items_roots() -> list:
    """Allowed absolute roots for file_items generators (config-driven).

    owner 2026-12-18: BASE_DIR/local_sources_root is the project's default
    local source directory. It is appended whenever configured roots exist, so
    editing the whitelist to only external paths can't accidentally disable it;
    resolved from BASE_DIR (not cwd) to survive the scheduled-task launcher.
    An empty config keeps the old fallback of "project directory only".
    Relative whitelist entries resolve against BASE_DIR, same rule as file
    paths in _file_items_load(), so config.json stays portable across machines.
    """
    try:
        with open(BASE_DIR / "config.json", encoding="utf-8") as f:
            cfg = json.load(f)
        raw = ((cfg.get("scheduler_file_items") or {}).get("allowed_roots") or [])
        roots = []
        for r in raw:
            s = str(r or "").strip()
            if not s:
                continue
            rp = Path(s)
            if not rp.is_absolute():
                rp = BASE_DIR / rp
            if rp.exists():
                roots.append(os.path.normcase(str(rp.resolve())))
    except Exception:
        roots = []
    if not roots:
        return [os.path.normcase(str(BASE_DIR.resolve()))]
    default_root = BASE_DIR / "local_sources_root"
    if default_root.is_dir():
        roots.append(os.path.normcase(str(default_root.resolve())))
    seen, out = set(), []
    for r in roots:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out


def _file_items_load(spec: Dict[str, Any]) -> Tuple[Optional[list], str]:
    """Resolve+validate path, return the items array (or an error string)."""
    raw = str(spec.get("path") or "").strip()
    if not raw:
        return None, "generator 缺少 path"
    p = Path(raw)
    if not p.is_absolute():
        p = BASE_DIR / p
    try:
        resolved = os.path.normcase(str(p.resolve()))
    except Exception:
        return None, "文件路径无法解析"
    roots = _file_items_roots()
    if not any(resolved == r or resolved.startswith(r + os.sep) for r in roots):
        return None, "文件路径不在允许目录内（scheduler_file_items.allowed_roots）"
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        return None, f"读取文件失败：{type(exc).__name__}"
    key = str(spec.get("items_key") or "items").strip() or "items"
    items = data.get(key) if isinstance(data, dict) else (data if isinstance(data, list) else None)
    if not isinstance(items, list):
        return None, f"文件里没有 {key} 数组"
    return items, ""


def file_items_count(spec: Any) -> Tuple[int, str]:
    """How many items are available (used to auto-set max_runs)."""
    if not isinstance(spec, dict):
        return 0, "generator 不是对象"
    items, err = _file_items_load(spec)
    return (len(items), "") if items is not None else (0, err)


def _gen_file_items(spec: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """Send exactly one item per fire, in file order (cursor injected by daemon).

    The scheduler's persisted run count is the cursor: fire N sends items[N-1].
    Reading a local file and pushing it to a chat is a data-egress path, so the
    path must sit under an explicitly allowed root (see _file_items_roots).
    """
    items, err = _file_items_load(spec)
    if items is None:
        return None, err
    if not items:
        return None, "已发完 0 条（文件里没有条目）"
    try:
        cursor = int(spec.get("cursor") or 0)
    except (TypeError, ValueError):
        cursor = 0
    if cursor < 0 or cursor >= len(items):
        return None, f"已发完 {len(items)} 条"
    item = items[cursor]
    field = str(spec.get("field") or "").strip()
    if isinstance(item, dict):
        keys = (field,) if field else _FILE_ITEMS_TEXT_KEYS
        text = next((str(item[k]) for k in keys
                     if k and item.get(k) not in (None, "")), "")
        if not text:
            text = json.dumps(item, ensure_ascii=False)
    else:
        text = str(item)
    if str(spec.get("progress") or "").lower() in ("1", "true", "yes"):
        text = f"{text}\n\n> 进度 {cursor + 1}/{len(items)}"
    return _strip(text), ""


def _dispatch(job: Dict[str, Any], spec: Dict[str, Any]) -> Tuple[Optional[str], str]:
    typ = str(spec.get("type") or "text").strip().lower()
    if typ == "text":
        return str(job.get("message") or "").strip(), ""
    if typ == "llm":
        return _gen_llm(spec)
    if typ == "followup":
        return _gen_followup(spec)
    if typ == "file_items":
        return _gen_file_items(spec)
    if typ == "websearch":
        return _gen_websearch(spec)
    if typ in ("image", "text2image"):
        if typ == "text2image":
            spec = dict(spec)
            spec["source"] = "generate"
        return _gen_image(spec)
    return None, f"未知 generator 类型：{typ}"


def generate(job: Dict[str, Any], timeout: float = DEFAULT_TIMEOUT) -> Tuple[Optional[str], str]:
    """Return (text_or_None, error). Never raises; bounded by `timeout` seconds."""
    spec = job.get("generator")
    if not isinstance(spec, dict) or not spec:
        return str(job.get("message") or "").strip(), ""
    box: Dict[str, Any] = {}

    def work():
        try:
            box["text"], box["err"] = _dispatch(job, spec)
        except Exception as exc:
            box["text"] = None
            box["err"] = f"生成异常：{type(exc).__name__}: {str(exc)[:120]}"

    t = threading.Thread(target=work, daemon=True, name="sched-gen")
    t.start()
    t.join(max(1.0, float(timeout or DEFAULT_TIMEOUT)))
    if t.is_alive():
        return None, f"生成超时（>{timeout}s）"
    return box.get("text"), str(box.get("err") or "")


def normalize(spec: Any) -> Dict[str, Any]:
    """Keep only known keys so dedupe and state stay stable."""
    if not isinstance(spec, dict):
        return {}
    typ = str(spec.get("type") or "").strip().lower()
    if typ not in TYPES:
        return {}
    out: Dict[str, Any] = {"type": typ}
    for k in ("prompt", "system", "keyword", "answer_mode", "extra_rules",
              "caption", "source", "fallback", "follow_job",
              "path", "items_key", "field", "progress"):
        if spec.get(k) not in (None, ""):
            out[k] = spec[k]
    for k in ("max_tokens", "temperature", "count"):
        if spec.get(k) not in (None, ""):
            out[k] = spec[k]
    return out


def describe(spec: Any) -> str:
    spec = normalize(spec)
    if not spec or spec.get("type") in ("", "text"):
        return "静态文本"
    if spec.get("type") == "file_items":
        return f"file_items:{Path(str(spec.get('path') or '')).name[:30]}"
    return f"{spec['type']}:{str(spec.get('prompt') or spec.get('keyword') or '')[:30]}"


def dedupe_key(spec: Any) -> str:
    return json.dumps(normalize(spec), sort_keys=True, ensure_ascii=False)
