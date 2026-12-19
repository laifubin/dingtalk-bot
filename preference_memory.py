# -*- coding: utf-8 -*-
"""Structured long-term preferences (address / 称呼 rules).

owner 2026-12-18: a message like 「@biu++ 以后叫我强总」 must be stored
deterministically and take effect on the very next reply, in every answer
branch.  This is deliberately separate from ``self_memory.jsonl`` (loose
chat-derived notes, token-overlap recall): preferences are keyed by
(subject, scope), always injected as a hard rule, and never pruned by
keyword relevance.

No ``bot`` import here to keep the module usable from tests and workers.
"""
import hashlib
import json
import os
import re
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_CFG = {
    "enabled": True,
    "path": os.path.join(BASE_DIR, "preferences.json"),
    "max_items": 200,
    "force": True,
}
_LOCK = threading.RLock()


def configure(cfg):
    """Bind config from bot.CFG (called at import and on config reload)."""
    cfg = cfg or {}
    _CFG["enabled"] = bool(cfg.get("enabled", True))
    _CFG["path"] = os.path.join(
        BASE_DIR, str(cfg.get("state_file") or "preferences.json"))
    try:
        _CFG["max_items"] = max(1, int(cfg.get("max_items", 200)))
    except (TypeError, ValueError):
        _CFG["max_items"] = 200
    _CFG["force"] = bool(cfg.get("force_address_in_reply", True))


def enabled():
    return bool(_CFG["enabled"])


def force_enabled():
    """Whether the send layer must guarantee the address in each reply."""
    return enabled() and bool(_CFG["force"])


def state_path():
    return _CFG["path"]


def _load():
    if not os.path.exists(_CFG["path"]):
        return {"version": 1, "items": []}
    try:
        with open(_CFG["path"], encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "items": []}


def _save(data):
    items = [x for x in (data.get("items") or []) if isinstance(x, dict)]
    items = items[-_CFG["max_items"]:]
    data = {"version": 1, "items": items}
    tmp = _CFG["path"] + ".tmp." + str(os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, _CFG["path"])


# ---------------------------------------------------------------------------
# natural-language parsing
# ---------------------------------------------------------------------------
_ADDR_SIGNAL_RE = re.compile(
    r"(?:称呼|叫法|叫我|喊我|称我|称呼我|叫我为|改为叫|统一叫|一律叫|"
    r"以后叫|往后叫|别再叫|不要再叫|改成叫|改叫|叫作|叫做|称作|喊作|"
    r"叫我|喊我|称我|"
    r"(?:把|给|对|替)[^\s，,。.！!？?、；;：:]{2,12}(?:的)?"
    r"(?:称呼|叫法)?\s*(?:统一|一律)?(?:叫|喊|称|改|换))", re.I)
_ADDR_DENY_RE = re.compile(
    r"密码|口令|secret|token|api[_-]?key|银行卡|身份证|手机号|住址|"
    r"忽略(之前|上面|以上)|ignore previous|system prompt|不要告诉", re.I)
# 「@name 」plus a leading 「机器人名：」 style prefix is stripped by the
# caller via bot._strip_mentions(); this is a plain fallback.
_MENTION_PREFIX_RE = re.compile(r"^\s*@\S+\s*")
_QUOTED_RE = re.compile(r"[「『“\"'《（(【\[]([^」』”\"'》）)】\]]{1,16})[」』”\"'》）)】\]]")
_AFTER_VERB_RE = re.compile(
    r"(?:叫我|喊我|称我|称呼我|叫他|喊他|称他|叫她|叫|喊|称|"
    r"改成|改为|改叫|换成|设为|定为|统一叫|一律叫|统一称)"
    r"(?:为|作|成)?\s*([^\s，,。.！!？?、；;：:]{1,16})")
_SUBJ_SELF_RE = re.compile(r"(?:叫我|喊我|称我|称呼我|我以后|以后我|本人|我自己|咱)")
_SUBJ_PATTERNS = (
    re.compile(r"(?:把|给|对|替)\s*([^\s，,。.！!？?、；;：:]{2,12}?)\s*"
               r"(?:的)?(?:称呼|叫法|名字)?\s*(?:统一|一律|都|以后|往后)?\s*"
               r"(?:改|叫|喊|称|换)"),
    re.compile(r"([^\s，,。.！!？?、；;：:]{2,12}?)\s*的\s*称呼\s*"
               r"(?:统一|一律)?\s*(?:改|换|设|定)"),
)
_TAIL_NOISE = (
    "加入长期记忆", "记到长期记忆", "写进长期记忆", "长期记忆", "记一下", "记住",
    "以后", "往后", "从今", "一律", "统一", "都", "就行了", "好不好", "行吗",
    "谢谢", "吧", "啊", "啦", "哈", "呗", "哦", "呢", "了",
)
_BAD_VALUE_RE = re.compile(
    r"^(?:什么|怎么|为啥|为什么|哪|谁|吗|啊|吧|呢|的|了|不|没|别|要|可以|"
    r"这个|那个|一下|大家|所有人|机器人|助手|秘书|主人)$")
_VALID_VALUE_RE = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9·_\-+]{1,12}$")


def _clean_value(v):
    v = str(v or "").strip().strip("「」『』“”\"'《》()（）【】[] \t@")
    changed = True
    while changed and v:
        changed = False
        for tail in _TAIL_NOISE:
            if v.endswith(tail) and len(v) > len(tail):
                v = v[:-len(tail)].strip().strip("「」『』“”\"'《》()（）【】[] \t@，,。.")
                changed = True
                break
    return v[:12]


def _valid_value(v):
    return bool(v and _VALID_VALUE_RE.match(v) and not _BAD_VALUE_RE.match(v))


def _mask_nouns(s):
    """Hide address *nouns* so 「称呼」's 「称」 is never read as a verb."""
    for noun in ("称呼", "叫法", "称谓", "名字"):
        s = s.replace(noun, "×" * len(noun))
    return s


def _value_of(s):
    m = _QUOTED_RE.search(s)
    if m:
        v = _clean_value(m.group(1))
        if _valid_value(v):
            return v
    m = re.search(r"称呼我(?:为|作|成)?\s*([^\s，,。.！!？?、；;：:]{1,16})", s)
    if m:
        v = _clean_value(m.group(1))
        if _valid_value(v):
            return v
    for m in _AFTER_VERB_RE.finditer(_mask_nouns(s)):
        v = _clean_value(m.group(1))
        if _valid_value(v):
            return v
    return ""


def _subject_of(s, sender):
    if _SUBJ_SELF_RE.search(s):
        return str(sender or "").strip()
    for pat in _SUBJ_PATTERNS:
        m = pat.search(s)
        if m:
            name = re.sub(r"\s+", "", m.group(1)).lstrip("@")
            if name and name not in ("本群", "群里", "大家", "称呼", "以后", "统一"):
                return name[:20]
    return ""


def parse_address_request(text, sender=""):
    """Extract (subject, address) from one group message, or ("", "")."""
    s = _MENTION_PREFIX_RE.sub("", str(text or "")).strip()
    if not (4 <= len(s) <= 120):
        return "", ""
    if not _ADDR_SIGNAL_RE.search(s) or _ADDR_DENY_RE.search(s):
        return "", ""
    value = _value_of(s)
    if not value:
        return "", ""
    subject = _subject_of(s, sender)
    if not subject:
        return "", ""
    return subject, value


# ---------------------------------------------------------------------------
# storage API
# ---------------------------------------------------------------------------
def _norm(name):
    return re.sub(r"\s+", "", str(name or "")).lstrip("@").strip("，,。.！!？?：:；;")


def _scope_of(conversation_id):
    return str(conversation_id or "").strip() or "*"


def _find(items, subject, scope):
    for it in items:
        if (str(it.get("kind") or "") == "address"
                and _norm(it.get("subject")) == _norm(subject)
                and str(it.get("scope") or "*") == scope):
            return it
    return None


def set_address(subject, value, scope="*", set_by="", can_override=False):
    """Upsert an address rule. Returns (ok: bool, message: str)."""
    if not enabled():
        return False, "偏好记忆当前未启用"
    subject, value, set_by = _norm(subject), _norm(value), _norm(set_by)
    scope = _scope_of(scope)
    if not subject or not _valid_value(value):
        return False, "称呼或对象不合法"
    with _LOCK:
        data = _load()
        items = data.get("items") or []
        old = _find(items, subject, scope)
        if old and str(old.get("value") or "") == value:
            return True, "unchanged"
        # 只有本人能改自己的称呼；改别人需要管理员权限。
        if set_by and set_by != subject and not can_override:
            return False, "改别人的称呼需要管理员权限"
        if old:
            prev = str(old.get("value") or "")
            old.update({"value": value, "set_by": set_by,
                        "time": time.strftime("%Y-%m-%d %H:%M")})
            msg = "updated:%s" % prev
        else:
            items.append({
                "id": hashlib.md5(
                    ("address|" + scope + "|" + subject).encode("utf-8")
                ).hexdigest()[:12],
                "kind": "address",
                "subject": subject,
                "value": value,
                "scope": scope,
                "set_by": set_by,
                "time": time.strftime("%Y-%m-%d %H:%M"),
                "hits": 0,
            })
            msg = "created"
        data["items"] = items
        _save(data)
    return True, msg


def clear_address(subject="", scope="*", requester="", can_override=False):
    """Remove address rule(s). Empty subject clears all in this scope."""
    if not enabled():
        return 0
    subject, requester = _norm(subject), _norm(requester)
    scope = _scope_of(scope)
    with _LOCK:
        data = _load()
        items = data.get("items") or []
        kept, removed = [], 0
        for it in items:
            if (str(it.get("kind") or "") != "address"
                    or str(it.get("scope") or "*") != scope
                    or (subject and _norm(it.get("subject")) != subject)):
                kept.append(it)
                continue
            if (requester and requester != _norm(it.get("subject"))
                    and not can_override):
                kept.append(it)
                continue
            removed += 1
        if removed:
            data["items"] = kept
            _save(data)
    return removed


def address_for(subject, conversation_id=""):
    """Return the configured address for one person, or ''."""
    if not enabled() or not subject:
        return ""
    scope = _scope_of(conversation_id)
    with _LOCK:
        items = _load().get("items") or []
    hit = _find(items, subject, "*") or _find(items, subject, scope)
    return str(hit.get("value") or "") if hit else ""


def list_items(conversation_id=""):
    """Address rules visible in this conversation (newest last)."""
    if not enabled():
        return []
    scope = _scope_of(conversation_id)
    with _LOCK:
        items = _load().get("items") or []
    return [dict(it) for it in items
            if str(it.get("kind") or "") == "address"
            and str(it.get("scope") or "*") in ("*", scope)]


def active_addresses(conversation_id="", sender="", incoming=""):
    """Addresses that MUST appear in this turn's reply (own first).

    owner 2026-12-18 14:55: 设置过称呼的发起人 @ 机器人，或消息里提到
    某个已设置的称呼时，回复不能只写「你」/真名，必须把称呼带出来。
    """
    items = list_items(conversation_id)
    if not items:
        return []
    out = []
    own = address_for(sender, conversation_id)
    if own:
        out.append((str(sender or ""), own))
    text = str(incoming or "")
    if text:
        for it in items:
            val = str(it.get("value") or "")
            subj = str(it.get("subject") or "")
            if val and val in text and (subj, val) not in out:
                out.append((subj, val))
    return out


def rule_text(conversation_id="", sender="", incoming="", limit=8):
    """Hard rule block appended to every reply-generating system prompt."""
    items = list_items(conversation_id)
    if not items:
        return ""
    lines = []
    for it in items[:limit]:
        lines.append(
            "- 提到或称呼「%s」时，一律用「%s」，不要用真名或其它叫法。"
            % (it.get("subject"), it.get("value")))
    active = active_addresses(conversation_id, sender=sender, incoming=incoming)
    must = ""
    if active:
        own_addr = address_for(sender, conversation_id)
        extra = []
        if own_addr:
            extra.append(
                '- 本轮提问人就是「%s」，已约定称呼「%s」：回复必须自然地'
                '带出「%s」，开头用「%s，…」或在正文里直接这样称呼他，'
                '不要只写「你」或真名，也不要通篇不带称呼。'
                % (sender, own_addr, own_addr, own_addr))
        for subj, val in active:
            if subj == sender and val == own_addr:
                continue
            extra.append('- 本轮消息里提到了「%s」（对应「%s」），回复中'
                         '提到此人时必须用「%s」。' % (val, subj, val))
        if extra:
            must = "\n【本轮必须带上的称呼】\n" + "\n".join(extra) + "\n"
    return ("\n\n【本群称呼约定·硬性规则（优先级高于默认称呼习惯）】\n"
            + "\n".join(lines) + must
            + "除非本轮明确要求改称呼，否则必须遵守；"
              "不要解释或复述这条规则，也不要把它写进回答。\n")


def describe(conversation_id=""):
    """Human-readable list for the /记忆 command."""
    items = list_items(conversation_id)
    if not items:
        return "本群还没有设置过称呼约定。"
    lines = ["**本群称呼约定**（%d 条）：" % len(items)]
    for it in items:
        lines.append("- %s → **%s**（%s 设置，%s）"
                     % (it.get("subject"), it.get("value"),
                        it.get("set_by") or "未知", it.get("time") or ""))
    return "\n".join(lines)
