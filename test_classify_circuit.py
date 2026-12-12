# -*- coding: utf-8 -*-
"""意图分类后端熔断回归：Dify 连续失败后跳过，直接走本地 LLM。

实测依据 2026-12-12：config.classify_backend=dify，但 Dify 分类接口持续
HTTP 400，每条兜底消息白等 ~12s 才回退本地。本测试验证连续失败达阈值后
短窗内直接走本地，省掉 12s 白等。
"""
import os
import sys
import io
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

fails = []
def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:160])
    if not cond:
        fails.append(name)

orig_dify = g.dify_chat
orig_llm = g.intent_llm
orig_enabled = g._dify_enabled
orig_fails = g._DIFY_CLASSIFY_FAILS
orig_open = g._DIFY_CLASSIFY_OPEN_UNTIL
orig_threshold = g.DIFY_CFG.get("classify_fail_threshold")
orig_cooldown = g.DIFY_CFG.get("classify_fail_cooldown")

g._dify_enabled = lambda: True
g.DIFY_CFG["classify_backend"] = "dify"
g.DIFY_CFG["classify_fail_threshold"] = 2
g.DIFY_CFG["classify_fail_cooldown"] = 600
g._DIFY_CLASSIFY_FAILS = 0
g._DIFY_CLASSIFY_OPEN_UNTIL = 0.0

dify_calls = []
llm_calls = []
def fake_dify(*a, **k):
    dify_calls.append(1)
    raise RuntimeError("HTTP 400 Bad Request")
def fake_llm(messages, **kw):
    llm_calls.append(1)
    return '{"type":"chat","confidence":0.8,"intent_words":"测试"}'
g.dify_chat = fake_dify
g.intent_llm = fake_llm

try:
    for i in range(4):
        g._intent_llm_for_classify("system", f"content{i}")
    check("dify_called_only_before_trip", len(dify_calls) == 2,
          f"dify calls={len(dify_calls)} (want 2 = threshold)")
    check("local_called_every_time", len(llm_calls) == 4,
          f"local calls={len(llm_calls)} (want 4)")
    check("circuit_open", g._dify_classify_tripped(),
          f"open_until={g._DIFY_CLASSIFY_OPEN_UNTIL:.0f}")

    # 熔断期间不再调 Dify
    n = len(dify_calls)
    g._intent_llm_for_classify("system", "during-circuit")
    check("no_dify_during_circuit", len(dify_calls) == n,
          f"extra dify calls={len(dify_calls)-n}")

    # cooldown 到期后重置状态，重新尝试
    g._DIFY_CLASSIFY_OPEN_UNTIL = time.time() - 1
    g._DIFY_CLASSIFY_FAILS = 0
    g._intent_llm_for_classify("system", "after-cooldown")
    check("retry_after_cooldown", len(dify_calls) == n + 1,
          f"dify calls={len(dify_calls)}")

    # 成功后清零失败计数
    g._DIFY_CLASSIFY_FAILS = 1
    g._DIFY_CLASSIFY_OPEN_UNTIL = 0.0
    g.dify_chat = lambda *a, **k: '{"type":"chat"}'
    g._intent_llm_for_classify("system", "success")
    check("reset_on_success", g._DIFY_CLASSIFY_FAILS == 0,
          f"fails={g._DIFY_CLASSIFY_FAILS}")
finally:
    g.dify_chat = orig_dify
    g.intent_llm = orig_llm
    g._dify_enabled = orig_enabled
    g._DIFY_CLASSIFY_FAILS = orig_fails
    g._DIFY_CLASSIFY_OPEN_UNTIL = orig_open
    g.DIFY_CFG["classify_fail_threshold"] = orig_threshold
    g.DIFY_CFG["classify_fail_cooldown"] = orig_cooldown

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
