# -*- coding: utf-8 -*-
"""Offline tests for the central command-help module."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import command_help as h  # noqa: E402

fails = []


def check(name, got, expected):
    ok = got == expected
    print(("PASS " if ok else "FAIL ") + name + " -> " + str(got))
    if not ok:
        fails.append(name)


# Every registered command resolves via "/<cmd> 帮助".
for token, title in [
    (h.APPROVAL, "OA 审批"),
    (h.CALENDAR, "组织日程"),
    (h.PATCH_LIST, "补丁候选"),
    (h.PATCH_DETAIL, "补丁详情"),
    (h.PATCH_MERGE, "合并补丁"),
    (h.PATCH_PUSH, "推送"),
    (h.PATCH_ROLLBACK, "回滚"),
    (h.REQ, "开发需求"),
    (h.REQ_STATUS, "需求的状态"),
    (h.REQ_LIST, "排队中的开发需求"),
    (h.FWD_SEND, "转发聊天消息"),
    (h.LEAVE, "OA 请假"),
    (h.DR_ENABLE, "开启私聊自动回复"),
    (h.DR_DISABLE, "关闭私聊自动回复"),
    (h.DR_LIST, "私聊自动回复名单"),
    (h.GC_ENABLE, "群聊代聊"),
    (h.GC_DISABLE, "群聊代聊"),
    (h.CP_ENABLE, "群聊陪聊"),
    (h.CP_DISABLE, "群聊陪聊"),
    ("/构建", "Jenkins 构建"),
]:
    text = h.match_help(token + " 帮助") or ""
    check(f"help {token}", title in text, True)

# help/--help/-h synonyms and English alias
check("help word", bool(h.match_help("/补丁 help")), True)
check("help --help", bool(h.match_help("/审批 --help")), True)
check("help -h", bool(h.match_help("/日程 -h")), True)
check("help alias /help", bool(h.match_help("/help")), True)
check("help alias /指令", bool(h.match_help("/指令")), True)

# Pattern commands with a concrete name
check("pattern unread private", "私聊的未读" in (h.match_help("/获取张三私聊未读消息 帮助") or ""), True)
check("pattern unread group", "群聊的未读" in (h.match_help("/获取示例小分队群聊未读消息 帮助") or ""), True)
check("pattern person enable", "单独开启" in (h.match_help("/开启张三私聊自动回复 帮助") or ""), True)

# /帮助 <token> form and fuzzy name
check("/帮助 token", "OA 审批" in (h.match_help("/帮助 审批") or ""), True)
check("/帮助 fuzzy 转发", "转发聊天消息" in (h.match_help("/帮助 转发") or ""), True)

# Full list mentions a representative set
full = h.match_help("/帮助") or ""
for kw in ["/审批", "/补丁", "/需求", "/请假", "/日程", "Jenkins 构建"]:
    check(f"full list has {kw}", kw in full, True)

# Non-help messages must pass through untouched
for msg in ["/需求 给Jenkins加耗时统计", "/审批", "同意 1", "你好", "/转发给 张三 请处理"]:
    check(f"passthrough {msg[:12]}", h.match_help(msg), None)

print("RESULT:", "ALL PASS" if not fails else f"{len(fails)} FAIL")
sys.exit(1 if fails else 0)
