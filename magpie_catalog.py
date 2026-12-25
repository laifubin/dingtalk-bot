"""Live Magpie /v1/models catalog helper.

Magpie routing groups change frequently.  Both the main bot LLM chain and the
request scanner use this helper to expand ``magpie:*`` entries from the live
gateway catalog instead of relying on hardcoded model IDs in config.json.

Only text-in / text-out models are returned: audio or image variants require
extra request fields (e.g. ``modalities``) and always 400 on plain chat calls.
"""

import json
import threading
import time
import urllib.request

_CACHE = {"ts": 0.0, "ids": []}
_LOCK = threading.Lock()


def raw_catalog(llm_cfg, ttl=60, refresh=False):
    """Return the live model list from /v1/models, falling back to cache."""
    providers = llm_cfg.get("providers") or {}
    provider = providers.get("magpie") if isinstance(providers, dict) else None
    if not isinstance(provider, dict):
        return []
    base = str(provider.get("url") or "").strip()
    if not base:
        return []
    now = time.time()
    with _LOCK:
        cached = list(_CACHE["ids"])
        fresh = bool(cached) and (now - _CACHE["ts"] < ttl)
    if fresh and not refresh:
        return cached
    root = base.rstrip("/")
    if root.endswith("/chat/completions"):
        root = root[:-len("/chat/completions")]
    url = root.rstrip("/") + "/models"
    key = str(provider.get("api_key") or llm_cfg.get("api_key") or "")
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        out, seen = [], set()
        for item in (data.get("data") or []):
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "").strip()
            if not mid or mid in seen:
                continue
            modalities = item.get("modalities") or {}
            inputs = modalities.get("input") if isinstance(modalities, dict) else None
            outputs = modalities.get("output") if isinstance(modalities, dict) else None
            if isinstance(inputs, list) and inputs and "text" not in inputs:
                continue
            if isinstance(outputs, list) and outputs and any(o != "text" for o in outputs):
                continue
            seen.add(mid)
            out.append(mid)
        with _LOCK:
            _CACHE["ts"] = now
            _CACHE["ids"] = out
        return list(out)
    except Exception:
        return cached


def candidates(llm_cfg, limit=8, ttl=60, refresh=False):
    """Return ``magpie:<id>`` candidates in live gateway order."""
    return ["magpie:" + mid for mid in raw_catalog(llm_cfg, ttl=ttl, refresh=refresh)[:max(1, int(limit))]]


def expand_chain(chain, llm_cfg, limit=8, ttl=60):
    """Expand ``magpie:*`` entries in place, preserving caller chain order.

    ``prefer_chain`` (e.g. DeepSeek with server-side web tools) must stay
    ahead of Magpie; hoisting the live catalog to the front would silently
    reroute tool-calling calls to a Magpie model that never receives ``tools``.
    Returns ``(new_chain, probe_models)`` where ``probe_models`` holds the
    dynamically added entries that should use a shorter probe timeout.
    """
    chain = [str(m).strip() for m in (chain or []) if str(m).strip()]
    if not any(m.startswith("magpie:") for m in chain):
        return chain, set()
    catalog = candidates(llm_cfg, limit=limit, ttl=ttl)
    if not catalog:
        return chain, set()
    live = set(catalog)
    out, seen, inserted = [], set(), False
    for m in chain:
        if not m.startswith("magpie:"):
            if m not in seen:
                out.append(m)
                seen.add(m)
            continue
        if not inserted:
            inserted = True
            for cm in catalog:
                if cm not in seen:
                    out.append(cm)
                    seen.add(cm)
        elif m in live and m not in seen:
            out.append(m)
            seen.add(m)
    return out, {m for m in out if m.startswith("magpie:")}
