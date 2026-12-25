"""Central help for every slash command supported by the bot.

The bot exposes commands from several modules (OA approval, calendar, patch
review, dev requests, forwarding, leave, unread fetch, chat toggles and the
Jenkins build command).  This module is the single source of truth for their
usage text and answers ``/指令 帮助`` / ``/帮助 指令`` / ``/帮助`` without
letting the literal word "帮助" fall through to a command handler (e.g. being
submitted as a dev request).

Command names are read from config.json at import time so renaming a command
there also updates its help.  Standard library only.
"""

import json
import os
import re
from typing import Any, Dict, List, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
try:
    with open(os.path.join(BASE_DIR, "config.json"), encoding="utf-8") as _f:
        CFG = json.load(_f)
except Exception:
    CFG = {}


def _cfg(section: str, key: str, default: str) -> str:
    val = (CFG.get(section) or {}).get(key, default)
    return str(val or default)


# --- resolved command names -------------------------------------------------
APPROVAL = _cfg("oa_approval", "list_command", "/审批")
CALENDAR = _cfg("org_calendar", "list_command", "/日程")
PATCH_LIST = _cfg("feedback_patch_ctl", "list_command", "/补丁")
PATCH_DETAIL = _cfg("feedback_patch_ctl", "detail_command", "/补丁详情")
PATCH_MERGE = _cfg("feedback_patch_ctl", "merge_command", "/合并")
PATCH_PUSH = _cfg("feedback_patch_ctl", "push_command", "/补丁推送")
PATCH_ROLLBACK = _cfg("feedback_patch_ctl", "rollback_command", "/补丁回滚")
LEAVE = _cfg("oa_leave", "command", "/请假")
DR_ENABLE = _cfg("direct_reply", "enable_command", "/开启私聊自动回复")
DR_DISABLE = _cfg("direct_reply", "disable_command", "/关闭私聊自动回复")
DR_LIST = _cfg("direct_reply", "list_persons_command", "/私聊自动回复名单")
DR_ENABLE_PERSON = _cfg("direct_reply", "enable_person_pattern", "/开启{name}私聊自动回复")
DR_DISABLE_PERSON = _cfg("direct_reply", "disable_person_pattern", "/关闭{name}私聊自动回复")
DR_CLEAR_PERSON = _cfg("direct_reply", "clear_person_pattern", "/取消{name}私聊自动回复")
GC_ENABLE = _cfg("group_chat", "enable_command", "/开启滴滴代聊")
GC_DISABLE = _cfg("group_chat", "disable_command", "/关闭滴滴代聊")
CP_ENABLE = _cfg("companion", "enable_command", "/开启陪聊服务")
CP_DISABLE = _cfg("companion", "disable_command", "/关闭陪聊服务")

REQ = "/需求"
REQ_STATUS = "/需求状态"
REQ_LIST = "/需求列表"
FWD_SEND = "/发送"
FWD_PERSON = "/转发给"
FWD_GROUP = "/转发到"

HELP_CMDS = ("/帮助", "/help", "/指令", "/指令列表", "/?", "/？")
HELP_WORDS = ("帮助", "help", "--help", "-h", "?")


def _pattern_from_template(template: str) -> re.Pattern:
    """'/开启{name}私聊自动回复' -> compiled regex matching the concrete form."""
    parts = re.split(r"\{name\}", template)
    body = r"(.+?)".join(re.escape(p) for p in parts)
    return re.compile(r"^" + body + r"$")


# --- command registry -------------------------------------------------------
# Each entry: cmd (primary), aliases, pattern (optional compiled regex),
# title, usage, examples, note (audience / extra hints).
_SPECS: List[Dict[str, Any]] = [
    {
        "cmd": "/构建", "aliases": ["/jenkins", "/dev构建"],
        "title": "触发 Jenkins 构建（dev / test）",
        "usage": "@机器人 dev 构建 [人员] [自定义信息]\n@机器人 test 构建 [人员] [自定义信息]",
        "examples": [
            "@机器人 dev 构建",
            "@机器人 dev 构建 张三",
            "@机器人 dev 构建 张三 请关注采购订单",
            "@机器人 test 构建 张三、李四 详细看下",
            "@机器人 dev 构建 创通前端小分队@张三 请关注",
        ],
        "note": "默认结果只发回发起指令的本群，不会发到其他群。人员可写多个（顿号/逗号/@分隔）。"
                "人员后带信息→私发该信息给对应人员；『群名@人员 信息』→本群发默认通知，"
                "并在目标群@这些人并发该信息；只写人员→私发默认结果。仅管理员可指定接收人或自定义信息。",
    },
    {
        "cmd": APPROVAL, "aliases": ["/审批列表"],
        "title": "OA 审批：查看待办与审批操作",
        "usage": f"{APPROVAL}\n同意 <编号>\n驳回 <编号> <原因>",
        "examples": [APPROVAL, "同意 1", "驳回 2 信息不完整", f"{APPROVAL} 刷新"],
        "note": "仅管理员。查看待审批列表后，用「同意/驳回 + 列表编号」操作；"
                "「同意/驳回」只在有待办草稿时生效。",
    },
    {
        "cmd": CALENDAR, "aliases": [],
        "title": "查询组织日程（只读）",
        "usage": f"{CALENDAR} [时间范围]",
        "examples": [f"{CALENDAR}", f"{CALENDAR} 今天", f"{CALENDAR} 明天", f"{CALENDAR} 本周", f"{CALENDAR} 下周"],
        "note": "群聊/私聊均可用，只读不写入。支持今天/明天/后天/本周/下周/具体日期等。",
    },
    {
        "cmd": PATCH_LIST, "aliases": [],
        "title": "列出反馈补丁候选",
        "usage": PATCH_LIST,
        "examples": [PATCH_LIST],
        "note": "仅管理员。列出负反馈自动修复产生的候选补丁及编号，编号用于 /补丁详情 与 /合并。",
    },
    {
        "cmd": PATCH_DETAIL, "aliases": [],
        "title": "查看某个补丁候选详情",
        "usage": f"{PATCH_DETAIL} <编号>",
        "examples": [f"{PATCH_DETAIL} 1"],
        "note": "仅管理员。编号为 /补丁 列表中的序号。",
    },
    {
        "cmd": PATCH_MERGE, "aliases": [],
        "title": "合并补丁候选并热重载",
        "usage": f"{PATCH_MERGE} <编号>",
        "examples": [f"{PATCH_MERGE} 1"],
        "note": "仅管理员。合并后自动备份并触发热重载，失败会回滚。",
    },
    {
        "cmd": PATCH_PUSH, "aliases": [],
        "title": "推送已合并补丁到远端",
        "usage": PATCH_PUSH,
        "examples": [PATCH_PUSH],
        "note": "仅管理员，且需配置允许推送。把主分支改动推送到远端。",
    },
    {
        "cmd": PATCH_ROLLBACK, "aliases": [],
        "title": "回滚最近一次补丁合并",
        "usage": PATCH_ROLLBACK,
        "examples": [PATCH_ROLLBACK],
        "note": "仅管理员。按合并时生成的备份标签回滚。",
    },
    {
        "cmd": REQ, "aliases": [],
        "title": "提交开发需求到队列",
        "usage": f"{REQ} <需求描述>",
        "examples": [f"{REQ} 给 Jenkins 状态加上构建耗时统计"],
        "note": "仅管理员。提交后进入排队，由开发需求扫描器自动处理。",
    },
    {
        "cmd": REQ_STATUS, "aliases": [],
        "title": "查询某个开发需求的状态",
        "usage": f"{REQ_STATUS} <需求ID>",
        "examples": [f"{REQ_STATUS} 2026-12-10-001"],
        "note": "仅管理员。需求ID 见 /需求列表 或提交回执。",
    },
    {
        "cmd": REQ_LIST, "aliases": [],
        "title": "列出排队中的开发需求",
        "usage": REQ_LIST,
        "examples": [REQ_LIST],
        "note": "仅管理员。显示最近 10 个待处理需求及其 ID。",
    },
    {
        "cmd": FWD_SEND, "aliases": [FWD_PERSON, FWD_GROUP, "/转发", "/转发消息"],
        "title": "转发聊天消息给个人或群聊",
        "usage": f"{FWD_PERSON} <姓名> [内容]\n{FWD_GROUP} <群名> [内容]\n{FWD_SEND} <目标> [内容]（目标自动识别）",
        "examples": [
            f"{FWD_PERSON} 李勇强 请处理",
            f"{FWD_GROUP} 创通前端小分队 请关注",
            f"{FWD_SEND} 张三 上面10条",
        ],
        "note": "仅管理员。不写内容则转发引用的消息；『上面10条/左边5条/右边2条』"
                "按口语指定历史条数，用钉钉原生合并转发；手写多条用单独一行 === 分隔。",
    },
    {
        "cmd": LEAVE, "aliases": [],
        "title": "创建 OA 请假（草稿 + 确认两步）",
        "usage": f"{LEAVE} <类型> <时间范围> [代理人<姓名>] [事由<文本>] [图<文件路径>]",
        "examples": [
            f"{LEAVE} 事假 明天下午",
            f"{LEAVE} 年假 2026-12-12 代理人张三 事由家里有事",
        ],
        "note": "仅管理员私聊。先生成草稿，回复「确认」提交、「取消」放弃。"
                "日期支持今天/明天/后天/下周三/12月10日/2026-12-10 及上午/下午时段。",
    },
    {
        "cmd": "/获取{name}私聊未读消息", "aliases": [],
        "pattern": re.compile(r"^/获取(.+?)私聊未读消息$"),
        "title": "查询某人私聊的未读消息（只读）",
        "usage": "/获取<姓名>私聊未读消息",
        "examples": ["/获取张三私聊未读消息"],
        "note": "仅管理员私聊。只读查询，结果私发给管理员自己。",
    },
    {
        "cmd": "/获取{name}群聊未读消息", "aliases": [],
        "pattern": re.compile(r"^/获取(.+?)群聊未读消息$"),
        "title": "查询某群聊的未读消息（只读）",
        "usage": "/获取<群名>群聊未读消息",
        "examples": ["/获取示例小分队群聊未读消息"],
        "note": "仅管理员私聊。只读查询，结果私发给管理员自己。",
    },
    {
        "cmd": DR_ENABLE, "aliases": [],
        "title": "开启私聊自动回复（全局）",
        "usage": DR_ENABLE,
        "examples": [DR_ENABLE],
        "note": "仅管理员私聊。开启后本人私聊由机器人自动回复。",
    },
    {
        "cmd": DR_DISABLE, "aliases": [],
        "title": "关闭私聊自动回复（全局）",
        "usage": DR_DISABLE,
        "examples": [DR_DISABLE],
        "note": "仅管理员私聊。",
    },
    {
        "cmd": DR_LIST, "aliases": [],
        "title": "查看私聊自动回复名单",
        "usage": DR_LIST,
        "examples": [DR_LIST],
        "note": "仅管理员私聊。显示全局开关和逐人单独设置。",
    },
    {
        "cmd": DR_ENABLE_PERSON, "aliases": [],
        "pattern": _pattern_from_template(DR_ENABLE_PERSON),
        "title": "单独开启某人的私聊自动回复",
        "usage": DR_ENABLE_PERSON,
        "examples": [DR_ENABLE_PERSON.replace("{name}", "张三")],
        "note": "仅管理员私聊。可对单个人覆盖全局开关。",
    },
    {
        "cmd": DR_DISABLE_PERSON, "aliases": [],
        "pattern": _pattern_from_template(DR_DISABLE_PERSON),
        "title": "单独关闭某人的私聊自动回复",
        "usage": DR_DISABLE_PERSON,
        "examples": [DR_DISABLE_PERSON.replace("{name}", "张三")],
        "note": "仅管理员私聊。",
    },
    {
        "cmd": DR_CLEAR_PERSON, "aliases": [],
        "pattern": _pattern_from_template(DR_CLEAR_PERSON),
        "title": "取消某人的单独设置",
        "usage": DR_CLEAR_PERSON,
        "examples": [DR_CLEAR_PERSON.replace("{name}", "张三")],
        "note": "仅管理员私聊。取消后该人恢复跟随全局开关。",
    },
    {
        "cmd": GC_ENABLE, "aliases": [],
        "title": "开启群聊代聊服务",
        "usage": GC_ENABLE,
        "examples": [GC_ENABLE],
        "note": "仅管理员。开启后机器人接管群聊对话。",
    },
    {
        "cmd": GC_DISABLE, "aliases": [],
        "title": "关闭群聊代聊服务",
        "usage": GC_DISABLE,
        "examples": [GC_DISABLE],
        "note": "仅管理员。",
    },
    {
        "cmd": CP_ENABLE, "aliases": [],
        "title": "开启群聊陪聊服务",
        "usage": CP_ENABLE,
        "examples": [CP_ENABLE],
        "note": "开启后机器人在群内陪聊（未开启代聊时生效）。",
    },
    {
        "cmd": CP_DISABLE, "aliases": [],
        "title": "关闭群聊陪聊服务",
        "usage": CP_DISABLE,
        "examples": [CP_DISABLE],
        "note": "关闭群内陪聊。",
    },
    {
        "cmd": "/游戏", "aliases": ["/开局"],
        "title": "群聊多人小游戏：成语接龙 / 猜数字 / 脑筋急转弯抢答",
        "usage": "/游戏 成语接龙 [首个成语]\n/游戏 猜数字\n"
                 "/游戏 脑筋急转弯\n/游戏 状态｜/游戏 帮助｜/游戏 结束",
        "examples": [
            "/游戏 成语接龙 一心一意",
            "/游戏 猜数字",
            "/游戏 脑筋急转弯",
            "/游戏 帮助",
            "/游戏 状态",
            "/游戏 结束",
        ],
        "note": "全员可用，不要求 @ 机器人；开局会发完整规则。机器人出题并全权当裁判"
                "（判定/宣布胜负/计分），猜数字答案由机器人随机生成且绝不公开，"
                "脑筋急转弯标准答案只在答对后揭晓，题库随机抽题、近期出过的题会避开，"
                "连续多局不重题。成语接龙按内置成语词典（带拼音）校验，只有真成语才算接上，"
                "同字或同音字（拼音相同、不计声调）都算接上；"
                "不是成语的四字词与说过的词都只提示换一个、不算犯规。"
                "@ 其它机器人或群友不算游戏输入。同一群已有游戏时禁止重复开局，"
                "需 /游戏 结束 收摊后再开。状态按群隔离，10 分钟无有效输入自动收摊；"
                "游戏期间只把符合玩法的输入交给游戏引擎，其它提问照常回答、不屏蔽业务功能。"
                "机器人不代发红包、不代做认错。",
    },
    {
        "cmd": "/记忆", "aliases": [],
        "title": "长期记忆：自定义写入/查看（统一使用自定义记忆）",
        "usage": "/记忆 <任意文本>（仅管理员写入）｜/记忆 查看｜/记忆 帮助",
        "examples": [
            "/记忆 查看",
            "/记忆 帮助",
            "/记忆 当前地点是深圳市龙华区，没有指定地点时默认为当前位置",
        ],
        "note": "管理员用 /记忆 <任意文本> 直接写入本群长期约定，本轮起生效，"
                "聊天与联网检索都会按需读取；/记忆 查看 列出已写入的自定义记忆和群聊自动沉淀，"
                "/记忆 帮助 只看用法。写入仅限管理员，读取按本群隔离。",
    },
    {
        "cmd": "/电脑", "aliases": ["/操作电脑", "/cua"],
        "title": "管理员私聊操作本机：打开应用/看屏幕/列读文件/多步 GUI",
        "usage": "/电脑 <指令>｜/电脑 帮助（仅管理员本人私聊）",
        "examples": [
            "/电脑 打开记事本并看屏幕",
            "/电脑 看屏幕",
            "/电脑 列桌面目录",
        ],
        "note": "私聊入口仅管理员本人可用，也可直接发「打开记事本」「看屏幕」等大白话；"
                "结果直接回到私聊。群聊里 @机器人 同样支持电脑操控，操作类仅管理员白名单。",
    },
    {
        "cmd": "/定时", "aliases": [],
        "title": "定时任务：周期/一次性(立即/N分钟后)/限次(只执行N次)发消息到群/人",
        "usage": "/定时 每天9点 提醒群里发日报\n/定时 立即执行一次 xxx｜/定时 5分钟后 xxx\n/定时 每隔2分钟 xxx，只执行2次\n/定时 列表｜/定时 删除 <ID>｜/定时 下次 <ID>｜/定时 帮助",
        "examples": [
            "/定时 每天9点 提醒发日报（周期）",
            "/定时 工作日18:30 提醒提交日报",
            "/定时 立即执行一次 提醒大家开会",
            "/定时 5分钟后 提醒大家开会",
            "/定时 立即发一道十万个为什么，延迟2分钟告诉我们答案",
            "/定时 每天9点 整理今天的科技新闻简报并推送",
            "/定时 每隔2分钟私聊陈潘向他问好，只执行2次",
            "/定时 每隔2分钟 读取本地文件 <路径>，按 items 顺序发给我",
            "/定时 列表",
            "/定时 删除 job_123",
        ],
        "note": "仅管理员可操作。用自然语言说时间与内容，机器人抽出 cron 并校验；"
                "时间含糊或未指定目标不会创建。群聊默认发到当前群，私聊需写明目标群/人。"
                "相同任务自动去重不重复创建。错过的触发点超过宽限时间会跳过、不补发。"
                "说「每天9点查天气/整理新闻/总结...」时 LLM 会把需求优化成生成提示词，"
                "到点联网检索或调 LLM 生成内容再推送。一次说多条任务/带「延迟N分钟」可批量创建，"
                "后一条可用 followup 引用前一条刚生成的内容（如先出题再给答案）。"
                "说「只执行N次/最多N次」会给周期任务加 max_runs 上限，跑满自动关闭，"
                "计数跨重启保留，「列表/下次」可看剩余次数。"
                "说「读取本地文件 X，按 items 顺序发给我」会用 file_items 生成器："
                "每次触发推送文件中的一条，条目数自动成为 max_runs，发完自动关闭；"
                "「发给我」在私聊里自动指向本人。可读目录由 "
                "scheduler_file_items.allowed_roots 白名单控制，项目内 "
                "local_sources_root 目录默认可读取。"
                "改 scheduler_jobs.json 也可直接管理任务，自动热加载。",
    },
]


def _match_cmd(token: str, spec: Dict[str, Any]) -> bool:
    token = str(token or "").strip()
    if not token:
        return False
    if token == spec["cmd"] or token in (spec.get("aliases") or []):
        return True
    pat = spec.get("pattern")
    return bool(pat and pat.match(token))


def _find_spec(token: str) -> Optional[Dict[str, Any]]:
    token = str(token or "").strip()
    if not token:
        return None
    # Prefer exact matches and longer command names ("/补丁详情" before "/补丁").
    ordered = sorted(_SPECS, key=lambda s: len(str(s["cmd"])), reverse=True)
    for spec in ordered:
        if _match_cmd(token, spec):
            return spec
    # Allow token without leading slash, e.g. "/帮助 审批".
    if not token.startswith("/"):
        return _find_spec("/" + token)
    return None


def render_one(spec: Dict[str, Any]) -> str:
    lines = [f"【{spec['title']}】", f"用法：{spec['usage']}"]
    examples = spec.get("examples") or []
    if examples:
        lines.append("示例：")
        lines.extend("  · " + str(e) for e in examples)
    if spec.get("note"):
        lines.append("说明：" + spec["note"])
    lines.append("（输入 /帮助 查看全部指令）")
    return "\n".join(lines)


def render_all() -> str:
    lines = ["【可用指令】输入「/指令 帮助」查看某条详细说明"]
    for spec in _SPECS:
        usage = str(spec["usage"]).split("\n")[0]
        lines.append(f"· {usage} —— {spec['title']}")
    lines.append("")
    lines.append("示例：/审批 帮助、/构建 帮助、/帮助 转发")
    return "\n".join(lines)


def match_help(content: str) -> Optional[str]:
    """Return help text when the message is a help request, else None.

    Recognised forms:
        /帮助                 -> full command list
        /帮助 <指令>          -> one command's detail
        /指令 帮助            -> one command's detail (also help/--help/-h)
    """
    raw = str(content or "").strip()
    if not raw:
        return None
    # Tolerate a leading @mention as the dispatcher strips it in group chat.
    raw = re.sub(r"^@\S+\s+", "", raw).strip()
    if not raw.startswith("/"):
        return None
    parts = raw.split(None, 1)
    first = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""

    # /帮助 [指令]
    if first in HELP_CMDS:
        if not rest:
            return render_all()
        return render_one(_find_spec(rest)) if _find_spec(rest) else (
            f"未找到「{rest}」的帮助。\n" + render_all())

    # /指令 帮助 | /<pattern-cmd> 帮助
    if rest and rest.lower() in HELP_WORDS:
        spec = _find_spec(first)
        if spec:
            return render_one(spec)
        return f"未找到「{first}」的帮助。\n" + render_all()
    return None


def is_help_request(content: str) -> bool:
    return match_help(content) is not None


def command_catalog() -> List[Dict[str, Any]]:
    """Public, serialisable catalogue for the LLM command router.

    Returns one compact entry per supported command (including aliases and
    the same usage/examples already used for ``/帮助``), so the natural-language
    → command conversion reads the SAME source of truth as the help text.
    """
    out = []
    for spec in _SPECS:
        out.append({
            "command": str(spec.get("cmd") or ""),
            "aliases": [str(a) for a in (spec.get("aliases") or [])],
            "title": str(spec.get("title") or ""),
            "usage": str(spec.get("usage") or ""),
            "examples": [str(e) for e in (spec.get("examples") or [])],
            "note": str(spec.get("note") or ""),
        })
    return out
