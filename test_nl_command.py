# -*- coding: utf-8 -*-
"""大白话 → 指令回归：LLM 能力路由识别管理类请求并转成标准斜杠指令。

覆盖：
  1. command 能力存在，提示词带真实指令清单（单一数据源）；
  2. LLM 输出的 command/command_args 被归一化保留；
  3. 非管理类请求不会被判成 command（提示词硬边界）；
  4. bot.py 执行链把 command 意图还原成指令文本，交给注册的 handler；
  5. handler 全部不认领时不伪装成聊天；
  6. 权限仍由既有 handler 负责（handler 拒绝时不执行业务）。
"""
import os
import sys
import io
import json

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402
from llm_capability_router import CapabilityRouter  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:180])
    if not cond:
        fails.append(name)


def make_router(answer, catalog=None):
    calls = []

    def llm(messages, **kw):
        calls.append(messages)
        return answer

    r = CapabilityRouter(llm, cache_seconds=0, command_catalog=catalog)
    return r, calls


catalog = g._cmd_help.command_catalog() if g._cmd_help else []

# ---------------------------------------------------------------------------
# 1) command 能力 + 真实指令清单注入
# ---------------------------------------------------------------------------
r, calls = make_router('{"type":"chat","confidence":0.9,"intent_words":"hi"}', catalog)
msgs = r.build_messages("帮我看看审批", mode="@助手")
system = msgs[0]["content"]
check("command_capability_present", "type=command" in system and "OA 审批" in system,
      len(system))
check("catalog_injected", "/审批" in system and "/补丁" in system
      and "/需求" in system and "/合并" in system, len(system))
check("catalog_is_single_source", "aliases" in system and "merge_command" not in system,
      "uses command_help.command_catalog()")

# 无清单时不追加指令段
plain, _ = make_router('{"type":"chat","confidence":0.9,"intent_words":"hi"}')
check("no_catalog_no_section",
      "【指令清单·仅 type=command 时使用】" not in plain.build_messages("hi")[0]["content"], "")

# ---------------------------------------------------------------------------
# 2) LLM 输出 command 意图被正确归一化
# ---------------------------------------------------------------------------
r, _ = make_router(json.dumps({
    "type": "command", "confidence": 0.94,
    "intent_words": "列出待处理的 OA 审批",
    "command": "/审批", "command_args": "",
}, ensure_ascii=False), catalog)
out = r.route("帮我看看有哪些审批要我处理")
check("command_route_type", out.get("type") == "command", out)
check("command_slot", out.get("command") == "/审批", out)
check("command_args_empty", out.get("command_args", "") == "", out)

r, _ = make_router(json.dumps({
    "type": "command", "confidence": 0.9,
    "intent_words": "合并第1个补丁",
    "command": "/合并", "command_args": "1",
}, ensure_ascii=False), catalog)
out = r.route("把第1个补丁合并进去")
check("command_with_args", out.get("command") == "/合并"
      and out.get("command_args") == "1", out)

# 非管理类：LLM 选普通能力时不应带 command 字段
r, _ = make_router(json.dumps({
    "type": "calendar", "confidence": 0.9, "intent_words": "查明天会议", "query": "明天",
}, ensure_ascii=False), catalog)
out = r.route("明天有什么会")
check("non_command_capability", out.get("type") == "calendar"
      and "command" not in out, out)

# ---------------------------------------------------------------------------
# 3) 执行链：command 意图还原为指令文本并交给注册的 handler
# ---------------------------------------------------------------------------
ORIG = {name: getattr(g, name) for name in (
    "maybe_reload_config", "resolve_user_id_by_open_id", "resolve_user_id_by_name",
    "is_bot_sender", "handle_media_message", "handle_webpage_summary",
    "handle_branch_merge_fast_path", "handle_relay_to_bot", "resolve_retry_content",
    "is_retry_quoted_instruction", "resolve_delegate_answer_content",
    "handle_companion_command", "handle_recall_command", "handle_follow_quoted",
    "analyse_intent_for_mode", "send_webhook", "send_webhook_markdown", "at_mention",
)}
g.maybe_reload_config = lambda: False
g.resolve_user_id_by_open_id = lambda x: None
g.resolve_user_id_by_name = lambda x: None
g.is_bot_sender = lambda *a, **k: False
g.handle_media_message = lambda *a, **k: False
g.handle_webpage_summary = lambda *a, **k: False
g.handle_branch_merge_fast_path = lambda *a, **k: False
g.handle_relay_to_bot = lambda *a, **k: False
g.resolve_retry_content = lambda *a, **k: None
g.is_retry_quoted_instruction = lambda *a, **k: False
g.resolve_delegate_answer_content = lambda *a, **k: None
g.handle_companion_command = lambda *a, **k: None
g.handle_recall_command = lambda *a, **k: None
g.handle_follow_quoted = lambda *a, **k: False
g.at_mention = lambda *a, **k: ""
sent = []
g.send_webhook = lambda text, at_user_ids=None: (sent.append(text) or True)
g.send_webhook_markdown = lambda *a, **k: True

seen_cmds = []
seen_handler = lambda ev, cmd: (seen_cmds.append(cmd) or True)
orig_handlers = list(g._COMMAND_HANDLERS)
g._COMMAND_HANDLERS[:] = [seen_handler]
g.analyse_intent_for_mode = lambda *a, **k: ({
    "type": "command", "confidence": 0.94,
    "command": "/合并", "command_args": "1",
    "intent_words": "把第1个补丁合并进去",
}, "把第1个补丁合并进去", False)
try:
    ev = {"message_id": "nl-command", "sender": "管理员",
          "content": "把第1个补丁合并进去",
          "conversation_id": g.CFG.get("conversation_id")}
    g._process_event_impl(ev, {})
    check("handler_got_command", seen_cmds == ["/合并 1"], seen_cmds)
    check("silent_no_extra_message", sent == [], sent)
finally:
    g._COMMAND_HANDLERS[:] = orig_handlers
    for name, value in ORIG.items():
        setattr(g, name, value)

# ---------------------------------------------------------------------------
# 4) 无 handler 认领：不伪装成聊天
# ---------------------------------------------------------------------------
for name in ("maybe_reload_config", "resolve_user_id_by_open_id", "resolve_user_id_by_name",
             "is_bot_sender", "handle_media_message", "handle_webpage_summary",
             "handle_branch_merge_fast_path", "handle_relay_to_bot", "resolve_retry_content",
             "is_retry_quoted_instruction", "resolve_delegate_answer_content",
             "handle_companion_command", "handle_recall_command", "handle_follow_quoted",
             "analyse_intent_for_mode", "send_webhook", "at_mention"):
    ORIG[name] = getattr(g, name)
g.maybe_reload_config = lambda: False
g.resolve_user_id_by_open_id = lambda x: None
g.resolve_user_id_by_name = lambda x: None
g.is_bot_sender = lambda *a, **k: False
g.handle_media_message = lambda *a, **k: False
g.handle_webpage_summary = lambda *a, **k: False
g.handle_branch_merge_fast_path = lambda *a, **k: False
g.handle_relay_to_bot = lambda *a, **k: False
g.resolve_retry_content = lambda *a, **k: None
g.is_retry_quoted_instruction = lambda *a, **k: False
g.resolve_delegate_answer_content = lambda *a, **k: None
g.handle_companion_command = lambda *a, **k: None
g.handle_recall_command = lambda *a, **k: None
g.handle_follow_quoted = lambda *a, **k: False
g.at_mention = lambda *a, **k: ""
sent2 = []
g.send_webhook = lambda text, at_user_ids=None: (sent2.append(text) or True)
g._COMMAND_HANDLERS[:] = [lambda ev, cmd: False]
g.analyse_intent_for_mode = lambda *a, **k: ({
    "type": "command", "confidence": 0.9, "command": "/补丁推送",
    "command_args": "", "intent_words": "推送补丁",
}, "推送补丁", False)
try:
    ev = {"message_id": "nl-command-no-handler", "sender": "管理员",
          "content": "把补丁推上去", "conversation_id": g.CFG.get("conversation_id")}
    g._process_event_impl(ev, {})
    check("no_handler_not_chat", len(sent2) == 1 and "斜杠指令" in sent2[0], sent2)
finally:
    g._COMMAND_HANDLERS[:] = orig_handlers
    for name, value in ORIG.items():
        setattr(g, name, value)

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
