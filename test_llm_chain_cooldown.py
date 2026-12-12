# -*- coding: utf-8 -*-
"""回答/意图模型链失败冷却回归：默认第一次失败即冷却。

验证：
  - fail_cooldown_threshold=1 时，模型失败一次就进入 failed_until；
  - 冷却期内跳过该模型；
  - 成功模型会清零失败计数；
  - fail_cooldown_threshold=2 时第一次不冷却、第二次才冷却。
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
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:180])
    if not cond:
        fails.append(name)


orig_once = g._llm_once
orig_llm = dict(g.CFG["llm"])
llm = g.CFG["llm"]

llm["model_chain"] = ["model-a", "model-b"]
llm["model_cooldown_seconds"] = 60
llm["transient_cooldown_seconds"] = 60
llm["rate_limit_cooldown_seconds"] = 60
llm["fail_cooldown_threshold"] = 1
llm["_failed_until"] = {}
llm["_failed_counts"] = {}
llm.pop("_last_ok", None)
calls = []


def fake_once(model, messages, max_tokens, temperature):
    calls.append(model)
    if model == "model-a":
        raise RuntimeError("boom")
    return "ok"


g._llm_once = fake_once
messages = [{"role": "user", "content": "test"}]

try:
    answer = g.llm_request(messages, max_tokens=10, temperature=0)
    check("fallback_to_next_model", answer == "ok" and calls == ["model-a", "model-b"],
          f"answer={answer} calls={calls}")
    check("cooldown_after_one_failure",
          llm["_failed_until"].get("model-a", 0) > time.time(),
          f"until={llm['_failed_until'].get('model-a', 0):.0f}")
    check("success_clears_count", "model-b" not in llm["_failed_counts"],
          f"counts={llm['_failed_counts']}")

    calls.clear()
    g.llm_request(messages, max_tokens=10, temperature=0)
    check("cooldown_skips_failed_model", calls == ["model-b"], f"calls={calls}")

    # 阈值改成 2：第一次失败不冷却，第二次才冷却
    llm["fail_cooldown_threshold"] = 2
    llm["_failed_until"] = {}
    llm["_failed_counts"] = {}
    calls.clear()
    g.llm_request(messages, max_tokens=10, temperature=0)
    check("threshold2_first_no_cooldown",
          "model-a" not in llm["_failed_until"], f"until={llm['_failed_until']}")
    check("threshold2_first_still_falls_back",
          calls == ["model-a", "model-b"], f"calls={calls}")

    calls.clear()
    g.llm_request(messages, max_tokens=10, temperature=0)
    check("threshold2_second_cooldown",
          llm["_failed_until"].get("model-a", 0) > time.time(),
          f"until={llm['_failed_until'].get('model-a', 0):.0f}")
    check("threshold2_second_still_falls_back",
          calls == ["model-a", "model-b"], f"calls={calls}")

    calls.clear()
    g.llm_request(messages, max_tokens=10, temperature=0)
    check("threshold2_third_skips_model", calls == ["model-b"], f"calls={calls}")
finally:
    g._llm_once = orig_once
    g.CFG["llm"].clear()
    g.CFG["llm"].update(orig_llm)

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
