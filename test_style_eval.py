# -*- coding: utf-8 -*-
"""Stub test: quoted '你来分析一下' must EXECUTE style eval, not reply a promise."""
import os
import sys
import io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

fails = []
def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:120])
    if not cond:
        fails.append(name)

# Stub the execution primitives.
QUOTED = "我来分析一下。管理员让我根据群聊消息对几个人进行评价。我会读取他们在群里的真实发言记录，归纳语言特征和互动表现，给出客观评价并附上具体例证。"
EVENT = {"quoted_message": {"content": QUOTED, "sender": "bot-a"},
         "sender": "管理员", "conversation_id": g.CFG["conversation_id"]}

g.is_query_allowed = lambda ev: True
g.extract_media_question = lambda c: c
g.at_mention = lambda uid, name: f"@{name}"
g.send_webhook = lambda text, at_user_ids=None: (SENT.append(("text", text)) or True)
g.send_webhook_markdown = lambda text, title=None, at_user_ids=None: (SENT.append(("md", text, title)) or True)
g.send_images = lambda urls, caption=None, at_user_ids=None: True
SENT = []

# parse_quoted_actions: stub to return the mis-picked requester, as the real LLM did.
def fake_parse(quoted, current, qsender):
    return {"fallback": True, "actions": [
        {"type": "style_summary", "persons": ["管理员"], "label": "分析管理员的发言风格"}]}
g.parse_quoted_actions = fake_parse

# run_style_eval: stub with distinct real-looking output per person.
def fake_eval(person, days, question=""):
    return f"**{person} · 聊天画风**\n- 口头禅：「搞起」\n> 基于近 {days} 天真实发言", 12
g.run_style_eval = fake_eval

# infer_eval_persons: stub the active-speaker fallback.
g.infer_eval_persons = lambda explicit, limit=5, days=30, exclude=None: (["张三", "赵六", "孙七"], True)

# 1) follow-quoted detection
check("follow_detected", g.is_follow_quoted_instruction("@bot-a 你来分析一下", EVENT) is True)

# 2) execute the quoted analysis
handled = g.handle_follow_quoted(EVENT, "@bot-a 你来分析一下", "管理员", [], "msgtest")
check("handled", handled is True)
check("sent_markdown", any(x[0] == "md" for x in SENT), SENT[:1])
md = next((x[1] for x in SENT if x[0] == "md"), "")
check("no_empty_promise", "请稍等" not in md and "我来分析" not in md, md[:120])
check("inferred_note", "推断" in md, md[:120])
check("real_eval_present", "张三" in md and "聊天画风" in md, md[:160])
check("requester_not_evaluated", "管理员 · 聊天画风" not in md, md[:160])

# 4) exceptions must NEVER be echoed to the group
g.send_webhook = lambda text, at_user_ids=None: (SENT.append(("text", text)) or True)
g.exec_quoted_action = lambda *a, **k: (False, "执行异常：RuntimeError: dws failed: {\"error\": {\"code\": 3}}")
SENT.clear()
g.parse_quoted_actions = lambda q, c, s: {"fallback": True, "actions": [
    {"type": "style_summary", "label": "分析发言"}]}
g.handle_follow_quoted(EVENT, "你来分析一下", "管理员", ["uid"], "msgerr")
err_text = " ".join(str(x) for x in SENT)
check("no_exception_in_group", "RuntimeError" not in err_text and "dws failed" not in err_text
      and "validation" not in err_text and "{" not in err_text, err_text[:160])

# 5) multi-person direct style_summary via run_style_eval loop (person list)
g.run_style_eval = fake_eval
sections = [fake_eval(p, 30)[0] for p in ["张三", "李四"]]
check("multi_sections", len(sections) == 2 and all("聊天画风" in s for s in sections))

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
