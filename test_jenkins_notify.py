# -*- coding: utf-8 -*-
"""Offline tests for Jenkins build notification routing across groups."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot  # noqa: E402

fails = []


def check(name, got, expected):
    ok = got == expected
    print(("PASS " if ok else "FAIL ") + name + " -> " + str(got))
    if not ok:
        fails.append(name)


# Stubs: make the follow loop settle immediately with a SUCCESS build.
bot.jenkins_build_detail = lambda job, n: {
    "result": "SUCCESS", "building": False,
    "duration": 12000, "url": "http://jenkins/build/1"}
bot._jenkins_notified = lambda: []
bot._jenkins_mark_notified = lambda key: None
bot._jenkins_pending = lambda: []
bot._jenkins_save_pending = lambda pending: None
bot.JENKINS["follow_interval_seconds"] = 1
bot.JENKINS["follow_timeout_seconds"] = 60


def run(message, names, group, source="biubiubiu"):
    calls = []

    def fake_send(msg, at_user_ids=None):
        calls.append(("webhook:" + bot._active_bot_name(), msg[:12]))

    bot.send_webhook = fake_send
    bot.jenkins_dm_finish = lambda ns, msg: calls.append(("dm", list(ns), msg[:12]))
    bot.jenkins_group_finish = lambda g, msg, ns=None: calls.append(
        ("group", g, msg[:12], list(ns) if ns else []))
    bot.jenkins_follow_build("dev", 1, ["uid"], names, group, message, source)
    return calls


# 1) Plain build in group A -> ONLY group A's webhook, never group B.
c = run("", [], "", "biubiubiu")
check("plain: one notice", len(c), 1)
check("plain: source group", c[0][0], "webhook:biubiubiu")

# 2) Group A issues a cross-group custom notice -> A default + B custom @names.
c = run("请关注", ["张三"], "AI 应用开发交流", "biubiubiu")
check("cross: source default", any(x[0] == "webhook:biubiubiu" for x in c), True)
check("cross: no other group webhook", any(x[0] == "webhook:biu++" for x in c), False)
check("cross: target group custom", any(
    x[0] == "group" and x[1] == "AI 应用开发交流"
    and "请关注" in x[2] and x[3] == ["张三"] for x in c), True)
check("cross: no private DM", any(x[0] == "dm" for x in c), False)

# 3) Person-only custom -> source default + private DM with custom text.
c = run("请关注", ["张三"], "", "biubiubiu")
check("person: source default", any(x[0] == "webhook:biubiubiu" for x in c), True)
check("person: DM custom", any(
    x[0] == "dm" and x[2] == "请关注" for x in c), True)

# 4) Cross-group without custom -> source default + target group default result.
c = run("", ["张三"], "AI 应用开发交流", "biubiubiu")
check("cross-default: source", any(x[0] == "webhook:biubiubiu" for x in c), True)
check("cross-default: target default result", any(
    x[0] == "group" and "Jenkins" in x[2] and x[3] == ["张三"] for x in c), True)

# 5) Source group is restored after sending (thread-local does not leak).
bot.set_active_bot("biu++")
prev = bot.set_active_bot("biubiubiu")
run("", [], "", "biu++")
check("source restored", bot._active_bot_name(), "biubiubiu")
bot.reset_active_bot(prev)

# 6) Persisted pending carries source_bot for restart recovery.
saved = {}
bot._jenkins_pending = lambda: []
bot._jenkins_save_pending = lambda pending: saved.setdefault("pending", pending)
bot.jenkins_follow_build = lambda *a, **k: None  # do not spawn a real thread
prev = bot.set_active_bot("biubiubiu")
try:
    bot.jenkins_start_follow("dev", 9, [], [], "", "")
finally:
    bot.reset_active_bot(prev)
check("pending has source_bot", saved["pending"][0].get("source_bot"), "biubiubiu")

# 7) Cross-group @ uses openDingTalkId + <@id> in body (dws --as user rule).
# run() replaced bot.jenkins_group_finish with a stub; reload the real one.
import importlib
importlib.reload(bot)
bot.jenkins_build_detail = lambda job, n: {
    "result": "SUCCESS", "building": False,
    "duration": 12000, "url": "http://jenkins/build/1"}
bot._jenkins_notified = lambda: []
bot._jenkins_mark_notified = lambda key: None
bot._jenkins_pending = lambda: []
bot._jenkins_save_pending = lambda pending: None
import forward_msg as fwd
fwd.resolve_dest_conversation = lambda kind, target: "cid-test"
bot.resolve_open_dingtalk_id = lambda name: "oid-" + name
sent = {}
def fake_run(args, stdin_text=None, timeout=None):
    sent["args"] = list(args)
    sent["body"] = stdin_text
    return {"ok": True}
bot.run_dws_json = fake_run
bot.jenkins_group_finish("创通前端小分队", "发到开发", ["邹京龙"])
check("group uses at-open-ids", "--at-open-dingtalk-ids" in sent["args"], True)
check("group not at-user-ids", "--at-user-ids" in sent["args"], False)
check("group oid in args", "oid-邹京龙" in sent["args"], True)
check("group oid in body", "<@oid-邹京龙>" in sent["body"], True)
check("group keeps custom text", "发到开发" in sent["body"], True)

print("RESULT:", "ALL PASS" if not fails else f"{len(fails)} FAIL")
sys.exit(1 if fails else 0)
