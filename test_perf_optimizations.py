# -*- coding: utf-8 -*-
"""性能优化回归：触发词补全 + 跨 scope 并行 + dws 缓存熔断。

对应 2026-12-11 15:47 群里「给小bug取个花名」耗时 136s 的排查结论：
  1) 取名触发词没覆盖「花名/外号/绰号/昵称」→ 走 LLM 兜底 20s
  2) 3 个 scope 串行查询，失败各重试 3 次 → 75s
  3) 同一失败查询在多个环节重复重试
"""
import os
import sys
import io
import time
import threading

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

fails = []
def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:160])
    if not cond:
        fails.append(name)

# ---------------------------------------------------------------------------
# 1) 取名触发词补全（花名/外号/绰号/昵称 + 无「机器人」字样）
# ---------------------------------------------------------------------------
naming_cases = [
    ("@biu++ 给小bug取个花名，没人叫他还不停的刷存在感", "小bug"),
    ("@biu++根据陈潘的画风给他的机器人取一个名字", "陈潘"),
    ("根据李勇强的画风给他起个外号", "李勇强"),
    ("按张三的说话风格想个绰号", "张三"),
]
for text, person in naming_cases:
    it = g.local_bot_naming_intent(text)
    check("naming_" + person, bool(it) and it.get("person") == person,
          (it or {}).get("person"))

reg = g.build_intent_registry()
for text, _ in naming_cases[:2]:
    a = reg.analyse(text)
    check("engine_hits_naming", a.intent and a.intent.get("type") == "bot_naming",
          (a.intent or {}).get("type"))

# 画像不能被取名触发词抢走
prof = g.local_bot_naming_intent("总结一下陈潘的聊天画风")
check("profile_not_hijacked", prof is None, prof)

# ---------------------------------------------------------------------------
# 2) 跨 scope 并行：验证 collect_style_samples 会并发触发多个 query
# ---------------------------------------------------------------------------
orig_qm = g.query_messages
orig_cfg = g.CFG["query"].get("style_cross_scopes")
orig_parallel = g.CFG["query"].get("style_parallel_cross")
orig_min = g.CFG["query"].get("style_min_samples")
try:
    g.CFG["query"]["style_cross_scopes"] = ["other_groups", "p2p"]
    g.CFG["query"]["style_parallel_cross"] = True
    g.CFG["query"]["style_min_samples"] = 999   # 强制触发跨源查询
    active = []
    lock = threading.Lock()
    barrier = threading.Event()

    def fake_query(intent, max_items=None, timeout=None):
        scope = intent.get("scope")
        with lock:
            active.append(scope)
        # 两个 scope 互相等待：只有并行时才能同时进入（串行会死锁超时）
        barrier.wait(timeout=2)
        return ([{"messageId": "m" + scope, "sender": "张三", "time": "2026-12-11 10:00:00",
                  "text": "并行测试 " + scope}], 1)

    g.query_messages = fake_query
    result = []
    t = threading.Thread(target=lambda: result.append(
        g.collect_style_samples("张三", 30)), daemon=True)
    t.start()
    t.join(timeout=5)
    check("parallel_cross_scopes", not t.is_alive(),
          "thread hung => scopes were serial")
    barrier.set()
    check("both_scopes_queried", set(active) >= {"other_groups", "p2p"}, active)
finally:
    g.query_messages = orig_qm
    g.CFG["query"]["style_cross_scopes"] = orig_cfg
    g.CFG["query"]["style_parallel_cross"] = orig_parallel
    g.CFG["query"]["style_min_samples"] = orig_min

# ---------------------------------------------------------------------------
# 3) dws 缓存 + 失败熔断
# ---------------------------------------------------------------------------
g._DWS_CACHE.clear()
q = g.CFG["query"]
old_ok, old_fail = q.get("dws_query_cache_seconds"), q.get("dws_fail_cache_seconds")
q["dws_query_cache_seconds"], q["dws_fail_cache_seconds"] = 45, 20

# 3a) 只读白名单精确：查询缓存、写操作不缓存
check("cache_read_cmd", bool(g._DWS_CACHE_READ_RE.match("chat +search-msg --query 的")))
check("no_cache_send_cmd", not g._DWS_CACHE_READ_RE.match("chat +send --text hi"))
check("no_cache_forward", not g._DWS_CACHE_READ_RE.match("chat +forward"))

# 3b) 成功缓存命中，不再调用 subprocess
calls = []
class FakeProc:
    returncode = 0
    stdout = '{"messages": [], "count": 0}'
    stderr = ""
def fake_run(cmd, **kw):
    calls.append(cmd)
    return FakeProc()
orig_run = g.subprocess.run
g.subprocess.run = fake_run
try:
    args = ["chat", "+search-msg", "--query", "缓存测试", "--days", "1"]
    first = g.run_dws_json(args)
    second = g.run_dws_json(args)
    check("cache_success_reuse", len(calls) == 1 and first == second,
          f"subprocess calls={len(calls)}")
finally:
    g.subprocess.run = orig_run

# 3c) 失败熔断：第一次失败后，第二次直接抛缓存错误且不重试
g._DWS_CACHE.clear()
class FailProc:
    returncode = 3
    stdout = ""
    stderr = '{"error":{"code":3,"category":"validation"}}'
def fake_fail(cmd, **kw):
    calls.append(cmd)
    return FailProc()
g.subprocess.run = fake_fail
try:
    args2 = ["chat", "+search-msg", "--query", "熔断测试", "--days", "1"]
    n0 = len(calls)
    err1 = ""
    try:
        g.run_dws_json(args2, retries=2)
    except RuntimeError as e:
        err1 = str(e)
    attempts_first = len(calls) - n0
    n1 = len(calls)
    err2 = ""
    t0 = time.time()
    try:
        g.run_dws_json(args2, retries=2)
    except RuntimeError as e:
        err2 = str(e)
    elapsed = time.time() - t0
    check("fail_cached_reuse", len(calls) == n1 and bool(err2),
          f"extra subprocess calls={len(calls)-n1}, err2={err2[:40]}")
    check("fail_fast", elapsed < 0.5, f"elapsed={elapsed:.3f}s")
finally:
    g.subprocess.run = orig_run
    q["dws_query_cache_seconds"], q["dws_fail_cache_seconds"] = old_ok, old_fail
    g._DWS_CACHE.clear()

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
