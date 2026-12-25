#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LLM 能力路由器。

目标：功能分支不再靠关键词/正则命中选择，而是由 LLM 通读请求后，根据每个
能力的自然语言描述、适用/不适用边界和示例，自主选出唯一一个能力并抽槽位。

这里刻意不放 trigger/veto/require 正则。正则只保留在 `intent_engine.py` 的
旧链路里作为 LLM 失败时的应急兜底，不再决定正常请求走哪条功能分支。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Callable, Dict, List, Optional

__all__ = ["CapabilityRouter", "RouteError", "CAPABILITY_SPECS",
           "TYPE_ALIASES", "ORCHESTRATION_FIELDS"]


# 能力清单是路由器的唯一配置。新增功能只需要在这里加一段自然语言声明，
# 不需要再写关键词表、正则、优先级或改 analyse_intent_for_mode 的 OR 链。
# owner 2026-12-17 23:12：「分析一下群里哪个机器人的能力最强？」曾被引申成
# inference 的「需要群聊证据的判断」，去翻 400 条群消息回一句「推测…」。
# 主体是机器人 + 能力/强弱比较时，确定性降级为 chat（能力认知题）。
_BOT_CAPABILITY_COMPARE_RE = re.compile(
    r"(?:机器人|助手|秘书|AI\s*助手|bot)"
    r".{0,14}(?:能力|本事|功能|强弱|高下|谁更|最强|最厉害|最牛|最靠谱|"
    r"更厉害|更牛|更强|比较|对比|排个|排名|擅长)"
    r"|"
    r"(?:能力|本事|功能|强弱|高下|谁更|最强|最厉害|最牛|最靠谱|"
    r"更厉害|更牛|更强|比较一下|对比一下|哪个.*最强|谁.*最厉害)"
    r".{0,14}(?:机器人|助手|秘书|bot)",
    re.I,
)


# 通用编排字段：描述「一条消息里多个动作怎么串起来」，不属于任何能力的
# slots，也不针对具体场景。路由输出、执行层消费；新增能力无需改这里。
#   step            步骤标识，供后续步骤用 use_result_from 引用
#   when            条件（对象 {path, op, value} 或字符串），基于前序步骤结果判定
#   use_result_from 引用哪个前序步骤的结果（默认取最近一步）
#   requires_confirm 该动作需要群内二次确认才可执行
ORCHESTRATION_FIELDS = ("step", "when", "use_result_from", "requires_confirm")
_ORCH_TEXT_MAX = 240


CAPABILITY_SPECS: List[Dict[str, Any]] = [
    {
        "type": "chat",
        "description": "普通聊天、观点咨询、身份/能力询问，或其他没有明确工具执行动作的请求。",
        "when_to_use": [
            "用户只是在聊天、寒暄、征求意见或问机器人本身的情况",
            "用户提出的是开放式问题，没有要求查询、生成文件或调用具体工具",
            "上下文不足，无法确认用户要执行任何具体能力",
            "用户比较/评价群里几个机器人（含本机器人）的能力强弱、谁最强、各自擅长什么，这是能力认知题，按维度讲清楚即可",
        ],
        "when_not_to_use": [
            "用户明确要求查询内部资料、群聊、人员或文档",
            "用户明确要求触发构建、生成图片、发图、@人等动作",
            "用户要求根据真实聊天线索推断某件事",
            "用户问的是需要查证才能回答的公开事实、法规条文或实时数据，不要因为句式像提问就选 chat",
            "用户问公开框架/库的技术文档、官方 API 用法或通用技术知识（如 Vue ref、Element Plus 组件、TS 特性区别）——这属于 websearch",
        ],
        "slots": {
            "multi_question": {"type": "boolean", "description": "一句话里含多个独立问题/诉求、需要逐条回答时填 true；只有一个诉求填 false"},
            "rag_days": {"type": "integer", "description": "检索本群历史消息作为回答依据的时间窗口天数；没提时间词或不需要检索填 0"},
        },
        "examples": [
            "你怎么看最近的价格战",
            "你是什么模型",
            "陪我随便聊聊",
            "分析一下群里哪个机器人的能力最强",
            "比较一下几个助手各自擅长什么",
        ],
        "counterexamples": [
            "查一下张三的部门",
            "帮我查明天有什么会",
        ],
    },
    {
        "type": "query",
        "description": "查询组织内部信息：群聊消息/发言记录，或内部文档/表格/制度文件。",
        "when_to_use": [
            "用户要查群里谁说过什么、某关键词的消息、某人的发言或对消息做汇总",
            "用户要找内部文件、文档、表格、制度、手册、模板",
            "问题带有明确内部指向，例如我们公司、部门、项目或内部系统",
            "用户要把内部数据和外部公开信息放在一起对比，此时应先选此能力获取内部部分",
        ],
        "when_not_to_use": [
            "只是问公开网络信息",
            "只是问某个人的职位、部门、主管等个人信息",
            "只是让机器人读某份已知文档的内容",
            "用户要基于公司内部信息（组织架构、人物架构、人员关系、部门层级等）生成图片或海报，"
            "而不是要找出某份具体文档——这不是找文件，应由能查组织数据的能力取数后交 text2image",
            "用户要查的是 ERP 前端项目（ctmy_erp_vue）里的组件、hook、方法、源码或使用文档"
            "（如 VTable、usePage、OverflowTip、ColConfig、『找一下erp项目文档』）——这属于 erp_doc",
        ],
        "slots": {
            "kind": {"type": "string", "enum": ["message", "file"], "description": "查消息填 message，查文件填 file"},
            "keyword": {"type": "string", "description": "核心搜索词"},
            "sender_query": {"type": "string", "description": "要查其发言的人，没有则留空"},
            "days": {"type": "integer", "description": "查询时间范围天数，没有则填 0"},
            "response_mode": {"type": "string", "enum": ["summary", "list"],
                "description": "要求把群聊消息归纳/概括/总结出要点填 summary；只是查原始发言、找某关键词消息、问谁说过什么填 list（如『查一下上周群里关于合同的讨论』是 list）"},
        },
        "examples": [
            "查一下上周群里关于合同的讨论",
            "找一下员工手册",
            "张三今天说了什么",
        ],
    },
    {
        "type": "send_doc",
        "description": "把指定的内部文档或资料发送/转发给提问人或群里。",
        "when_to_use": ["用户明确要求发我、发群里、转发某个内部文档的链接或文件"],
        "when_not_to_use": ["只是问文档里写了什么", "只是查找文档位置但没有发送动作"],
        "slots": {"keyword": {"type": "string", "description": "文档名称关键词"}},
        "examples": ["把项目排期文档发群里", "发我一份报销制度"],
    },
    {
        "type": "read_doc",
        "description": "阅读、总结或分析某份已知内部文档的内容。",
        "when_to_use": ["用户明确要求看、读、总结、解释某份文档的内容"],
        "when_not_to_use": ["用户只是要文档链接或文件本身", "用户要查 ERP 前端项目源码或组件文档"],
        "slots": {
            "keyword": {"type": "string", "description": "文档名称关键词"},
            "question": {"type": "string", "description": "用户想从文档里知道什么"},
        },
        "examples": ["看一下项目排期文档的工作安排", "这个文档讲了什么"],
    },
    {
        "type": "personal_info",
        "description": "查询某个人的资料、部门、职位、主管、工号、邮箱，或组织架构/部门负责人/按职位找人；也能按姓名特征批量筛出一批人（如『名字里带婷的同事』）。",
        "when_to_use": [
            "用户问某个人本身的信息或某部门/组织的信息",
            "用户问谁负责某项工作、某岗位的负责人是谁",
            "用户一次问多个人时也应选此能力并填 persons",
            "用户要按姓名特征找出一批人（名字里含某字/某词的所有人），填 name_patterns，不要把特征字当成一个人名填进 person/persons",
        ],
        "when_not_to_use": [
            "查某人的聊天发言记录",
            "让机器人 @ 某人",
            "查询公开的互联网人物资料",
        ],
        "slots": {
            "person": {"type": "string", "description": "第一个人名或部门名；问组织架构时填组织架构"},
            "persons": {"type": "array", "items": {"type": "string"}, "description": "所有人名或职位，逐个列出"},
            "question": {"type": "string", "description": "用户具体想问什么"},
            "name_patterns": {"type": "array", "items": {"type": "string"}, "description": "按姓名特征筛人时填：姓名里要包含的字或词（如『婷』『婷婷』『丽』），是特征片段不是完整人名。仅在用户要找出一批符合条件的人时填；查具体某人仍用 person/persons"},
            "name_scope": {"type": "string", "description": "name_patterns 的筛选范围：company=全公司（默认），my_dept=提问人所在部门，或填具体部门名（如『研发部』）"},
        },
        "examples": [
            "研发部的负责人是谁",
            "给我张三和李四的个人信息",
            "前端组长是谁",
            "我们公司名字里带婷的都有谁",
            "研发部姓李的同事有哪些",
            "查询百家姓中的第1个和第3个姓氏的人员，各查5个",
            "找出公司26个字母姓氏的人，每个首字母一个",
        ],
    },
    {
        "type": "inference",
        "description": "根据真实群聊线索推断【群成员（真人）】的私生活、偏好、行为主体或状态，而不是直接查询文档或搜索网络。",
        "when_to_use": [
            "用户问谁今天休息、谁出差、谁发了某个红包等行为主体",
            "用户问昨天吃了什么、最近喜欢喝什么等偏好细节",
            "用户问谁最话多、谁最能喝等需要群聊证据的判断",
        ],
        "when_not_to_use": [
            "用户明确要求查群聊原始记录",
            "用户问的是公开信息或个人资料",
            "用户说打探/打听某家店、某项公开服务或公开价格，即使措辞像打听，也属于公开信息搜索",
            "用户比较/评价的是群里机器人或助手的能力强弱、谁最强、各自擅长什么：那是能力认知题，走 chat，不需要翻群聊线索",
        ],
        "slots": {
            "question": {"type": "string", "description": "完整原始问题"},
            "keyword": {"type": "string", "description": "关键名词或状态词"},
        },
        "examples": [
            "大家中午吃什么",
            "谁今天休息",
            "昨天吃了什么鱼",
        ],
    },
    {
        "type": "style_summary",
        "description": "基于真实发言归纳某个人（或泛指群里活跃成员）的聊天画风、说话风格、语言习惯或人物画像。",
        "when_to_use": [
            "用户要求总结、评价、分析某人的风格、画风、性格或平时怎么说话",
            "用户泛指总结群里的画风/群里成员的说话风格（没指定具体人时 person 与 persons 都留空，由程序挑活跃成员）",
        ],
        "when_not_to_use": ["用户要求给机器人取名", "用户只是吐槽某件事", "用户只问个人信息"],
        "slots": {
            "person": {"type": "string", "description": "第一个被评价的人"},
            "persons": {"type": "array", "items": {"type": "string"}, "description": "所有被评价的人"},
            "days": {"type": "integer", "description": "参考最近多少天，没有填 0"},
        },
        "examples": [
            "总结一下张三的聊天画风",
            "评价一下李四平时怎么说话",
            "总结群里的画风",
            "分析下群里成员的说话风格",
        ],
    },
    {
        "type": "bot_naming",
        "description": "参考某个真人的说话风格，给机器人或助手取名字、花名、外号、绰号。",
        "when_to_use": ["用户明确要求给机器人取名/起名/想花名，且通常指定参考对象"],
        "when_not_to_use": ["用户只是归纳人的画风", "用户只是吐槽", "用户给真人取外号而不是给机器人"],
        "slots": {
            "person": {"type": "string", "description": "作为风格参考的人"},
            "days": {"type": "integer", "description": "参考最近多少天，没有填 0"},
        },
        "examples": [
            "按张三的说话风格给机器人取个名字",
            "给小bug的助手想个花名",
        ],
    },
    {
        "type": "roast",
        "description": "跟着用户一起吐槽、调侃某件事或某个人（含群里其它 AI 机器人/助手），是纯生成聊天，不查群聊证据。",
        "when_to_use": [
            "用户想吐槽、找槽点、接话调侃、就某件事损一下",
            "用户说顺着说两句、接两句、来点好笑的、把可笑之处展开讲讲，本质是想一起调侃",
            "用户点名某个人、某个机器人/助手要一起调侃，也要填 target",
        ],
        "when_not_to_use": ["用户要求基于真实发言做画像", "用户只是提出普通问题"],
        "slots": {
            "topic": {"type": "string", "description": "要吐槽的话题或事"},
            "target": {"type": "string", "description": "被吐槽的人或机器人/助手名（群里其它 AI 机器人同样可填），没有则留空"},
        },
        "examples": [
            "吐槽一下今天的需求变更",
            "说说这个 bug 的槽点",
            "把那个脱口秀里最好笑的段子接两句",
            "吐槽一下小bug",
            "说说美女小秘书的可笑之处",
        ],
    },
    {
        "type": "jenkins",
        "description": "查询或触发 Jenkins 构建、查看构建日志。",
        "when_to_use": ["用户要求查构建状态、触发/重新构建、看某次构建日志"],
        "when_not_to_use": ["用户只是随口提到构建两个字但没有操作意图"],
        "slots": {
            "action": {"type": "string", "enum": ["status", "trigger", "log"], "description": "status=查状态，trigger=触发，log=日志"},
            "job": {"type": "string", "description": "任务名或别名；没有明确指定则留空"},
            "number": {"type": "integer", "description": "构建号，没有填 0"},
            "notify_names": {"type": "array", "items": {"type": "string"}, "description": "构建完成后要通知的人名；群聊名放 notify_group，不要放这里"},
            "notify_group": {"type": "string", "description": "构建成功后要通知的群聊名；通知对象是人或没有通知要求时留空"},
            "notify_message": {"type": "string", "description": "构建成功后要发给通知对象的内容。给了原话就原样保留；只说要通知/提醒就按语义写出内容；没有通知要求时留空"},
        },
        "examples": [
            "查一下前端测试构建状态",
            "重新触发一次开发构建，完成后通知张三",
            "看一下 2875 的日志",
        ],
    },
    {
        "type": "monthly_report",
        "description": "根据 GitLab 提交记录生成月报、月度总结或工作总结。",
        "when_to_use": ["用户要求生成、查看某个时间段的工作总结或月报"],
        "when_not_to_use": ["用户要查群聊发言总结", "用户要读某份文档"],
        "slots": {
            "person": {"type": "string", "description": "人名；说我的或没提人时留空"},
            "year": {"type": "integer", "description": "年份，没有填 0"},
            "month": {"type": "integer", "description": "月份数字，没有填 0"},
        },
        "examples": ["帮我做一下11月的月报", "生成上个月的工作总结"],
    },
    {
        "type": "calendar",
        "description": "只读查询日程、会议安排；本机器人不创建或修改日程。",
        "when_to_use": ["用户询问某天/本周有哪些日程、会议或会议安排"],
        "when_not_to_use": ["用户要求创建、修改、取消日程", "用户只是普通聊天提到会议"],
        "slots": {"query": {"type": "string", "description": "用户原始日程问题"}},
        "examples": ["明天有什么会议", "本周有哪些安排"],
    },
    {
        "type": "erp_doc",
        "description": "只读查询 ERP 前端项目（ctmy_erp_vue）源码、组件、hook、方法用法与参数、组件能力，以及该项目的使用文档/文档清单。回答一律基于仓库内容做 LLM 分析总结，不返回路径清单。仅限该项目仓库内的内容，不覆盖 Vue、Element Plus 等第三方框架/库的官方技术文档与 API。",
        "when_to_use": [
            "用户问 ERP 前端仓库（ctmy_erp_vue）里的源码、组件、hook、方法、文档、参数或路径",
            "用户问该项目自研组件/hook/方法怎么用、支持什么能力、有哪些参数"
            "（如 VTable支持虚拟表格吗、usePage.open用法、OverflowTip文档）",
            "用户要看 ERP 项目的文档清单（如『找一下erp项目文档』）",
        ],
        "when_not_to_use": [
            "用户问后端、数据库、人、鱼或普通群聊内容",
            "用户要修改代码或执行写操作",
            "用户问的是 Vue、Element Plus、TypeScript 等第三方框架/库的公开技术文档、"
            "官方 API 用法或通用技术知识（如 vue技术文档ref的用法、Vue 官方文档 ref 怎么用、"
            "Element Plus el-table 文档、vue3 ref 和 reactive 的区别）——这属于 websearch",
        ],
        "slots": {
            "keyword": {"type": "string", "description": "前端技术词或文件路径"},
            "question": {"type": "string", "description": "用户想查什么"},
        },
        "examples": ["vtable 组件怎么用", "采购订单页面源码在哪",
                     "VTable支持虚拟表格吗", "usePage.open用法",
                     "OverflowTip文档", "找一下erp项目文档"],
    },
    {
        "type": "dify_knowledge",
        "description": "查询私有知识库或 Dify 知识库内容。",
        "when_to_use": ["用户明确说查知识库、我的文档、内部知识或资料库"],
        "when_not_to_use": ["用户要查群聊消息或共享文档", "用户问公开网络信息"],
        "slots": {"query": {"type": "string", "description": "要问知识库的问题"}},
        "examples": ["知识库里有没有请假流程", "查一下资料库里的报销规则"],
    },
    {
        "type": "bot_calls",
        "description": "统计或查询别人给机器人派了什么活、@ 机器人下过什么指令。",
        "when_to_use": ["用户问谁叫机器人做了什么、最近被安排了什么任务"],
        "when_not_to_use": ["用户同时 @ 多个机器人向它们提问", "用户问机器人自己的计划或想法"],
        "slots": {"days": {"type": "integer", "description": "查询天数，没有填 0"}},
        "examples": ["昨天有人叫你做什么", "最近大家让机器人干了什么"],
    },
    {
        "type": "dws_tool",
        "description": "兜底能力：查询钉钉组织内部系统（考勤打卡/排班/花名册/钉盘文件/在线表格/日志报表/待办/知识库等）的实时数据。当问题明确要求查钉钉内部系统，但不属于通讯录找人、日程会议、OA审批、请假、群聊消息/文档搜索等已有专项能力时，用本能力。本能力只能只读查询，不能发消息、审批或修改任何数据。",
        "when_to_use": [
            "用户命中钉钉能力规范词组：打卡记录、打卡流水、考勤、考勤统计、排班、班次、补卡规则、假期余额、花名册字段、钉盘文件、在线表格、日志报表、待办、知识库节点等，且要查的是钉钉内部系统的实时数据",
            "问题明确指向钉钉内部业务系统（考勤/排班/钉盘/表格/日志/待办/知识库），不是公网公开信息",
            "已有专项能力（personal_info 找人、calendar 日程、command 审批/请假、query 群聊/文档、erp_doc 前端项目）都不匹配，但问题确实要查钉钉组织数据",
        ],
        "when_not_to_use": [
            "问某个人本身的资料/部门/职位/主管/工号/花名 → personal_info（有专项，脱敏与权限门更完善）",
            "问日程/会议安排 → calendar（有专项）",
            "OA审批待办/同意/驳回、请假、补卡提交 → command（有专项，且是写操作）",
            "查群聊消息/谁说过什么/找内部文档 → query（有专项）",
            "查 ERP 前端项目源码/组件文档 → erp_doc",
            "任何需要创建/修改/删除/发送/审批的操作 —— 本能力严格只读",
            "公开网络信息（天气/菜单/新闻/通用知识/技术文档）→ websearch",
            "看运行机器人这台电脑的屏幕/桌面、列本机目录或读本机文件、在这台电脑上打开/操作应用 → computer_use（本机电脑操控，不是钉钉数据）",
        ],
        "slots": {
            "query": {"type": "string", "description": "用户原始问题，原样透传给命令生成步骤，不要压缩或改写"},
        },
        "examples": [
            "查看今天的打卡记录",
            "查一下我这个月的考勤统计",
            "我还有几天年假",
            "查一下研发部的排班",
        ],
    },
    {
        "type": "dws_action",
        "description": "通用钉钉动作：根据自然语言，从钉钉运行时提供的能力目录（dws schema）里智能选择并执行命令。既能只读查询，也能在群内二次确认后执行有副作用的动作；不针对任何具体业务场景，钉钉新增能力自动可用。",
        "when_to_use": [
            "用户要在钉钉里执行一个具体动作，但没有对应的专项能力（不是找人/日程列表/OA审批/群聊文档搜索/构建/电脑操作）",
            "复合请求里的后续动作（如『看一下我有没有接受，没接受的话帮我接受一下』），需按前一步结果再执行",
            "需要按钉钉能力目录现选命令的动作，不要把动作改写成固定指令名",
        ],
        "when_not_to_use": [
            "用户只是问某天有哪些日程/会议安排 → calendar（有专项）",
            "已有专项能力能完成的动作 → 对应专项能力",
            "普通聊天、创作、吐槽、算数、公开网络信息 → chat/roast/text2image/websearch",
            "用户只回复确认词（确认/算了/取消等，是对上一条待确认动作的应答）→ 不是新动作",
            "操控运行机器人这台电脑 → computer_use",
        ],
        "slots": {
            "query": {"type": "string", "description": "该动作的自然语言描述，原样保留用户要做什么，不要压缩或改写成命令"},
        },
        "examples": [
            "帮我把这个邀请接受了",
            "把这份材料加到知识库",
            "给我建一个明天下午的提醒待办",
            "把这个人加进那个群",
        ],
    },
    {
        "type": "computer_use",
        "description": "操控/查看运行机器人的这台电脑（本机/主机）：截屏看当前屏幕画面并分析、列本机目录/读本机文件、在独立桌面打开应用并按自然语言指令操作界面（点击/输入/按键）。用于获取这台电脑上的信息来回答，或替用户在电脑上执行界面操作。只针对这台本机，不查钉钉/群聊/公网数据。",
        "when_to_use": [
            "用户明确让看『电脑屏幕/桌面/当前界面/画面』，或让截屏、看电脑上现在显示什么、分析屏幕上的内容或报错",
            "用户问这台电脑本机上的文件/目录/路径：桌面上有哪些文件、某盘某目录有什么、读某个本地文件的内容",
            "用户让在这台电脑上打开/操作某个应用或桌面界面：打开记事本/浏览器、在窗口里输入文字、点击按钮、保存/关闭等",
            "用户让打开本机桌面应用并查看应用内的信息（WorkBuddy/CodeBuddy 的积分或余额、客户端设置、窗口内容等）→ computer_use；查公网上的产品介绍/官网文档仍走 websearch",
            "用户明确说『用 computer-use / 操控电脑 / 控制我电脑 / 在主机上』做某件事",
        ],
        "when_not_to_use": [
            "查群聊消息/群文件/通讯录/考勤/打卡/日程/审批等钉钉内部数据 → 对应专项能力或 dws_tool",
            "查 ERP 前端项目源码/组件文档 → erp_doc",
            "查公网信息（天气/新闻/菜谱/价格/通用知识/技术文档）→ websearch",
            "普通聊天、问概念、写文案、吐槽、画图 → chat/roast/text2image",
            "发消息、@人、发文档 → send/at/send_doc",
        ],
        "slots": {
            "query": {"type": "string", "description": "用户的原始要求，原样保留（含『电脑/屏幕/桌面/这台主机』等指代），不要压缩或改写成命令"},
            "action": {"type": "string", "enum": ["screen", "fs_list", "fs_read", "app", "gui"],
                "description": "单步操作时填；多步操作时填第一步，并把完整顺序写进 actions"},
            "actions": {"type": "array", "enum": ["screen", "fs_list", "fs_read", "app", "gui"],
                "description": "按用户要求的先后顺序填写多个操作，可多选：打开应用=app、看/识别画面=screen、列目录=fs_list、读文件=fs_read、点击/输入/保存=gui。只有一步时可留空"},
            "path": {"type": "string", "description": "涉及本机文件或目录时填绝对路径（如 D:/bot/notes.txt）；只说桌面/下载/文档就填这些词或留空"},
            "app": {"type": "string", "description": "action=app 时要打开/操作的应用名，如 Notepad、Chrome、记事本；没有留空"},
        },
        "examples": [
            "看看电脑屏幕上现在是什么",
            "截个屏看看电脑现在什么界面",
            "电脑桌面上有哪些文件",
            "读一下 D:/bot/notes.txt 这个文件的内容",
            "帮我在电脑上打开记事本写一句 hello",
            "打开WorkBuddy查看我的积分",
            "在电脑上点一下保存按钮",
        ],
    },
    {
        "type": "websearch",
        "description": "搜索完全没有内部指向的公开信息，例如天气、菜单、路线、新闻、通用知识、公开法规条文，以及 Vue/Element Plus/TypeScript 等第三方框架或库的官方技术文档、API 用法与通用技术知识。",
        "when_to_use": [
            "用户要查店、菜单、天气、新闻、路线、价格或公开的通用知识",
            "用户说打探/打听某家店、某类服务、某个公开价格，本质上是在问公开信息",
            "用户问公开的法律法规、政策条文、国家标准、行业规范具体怎么规定，需要查证后回答，而不是凭印象闲聊",
            "用户问公开框架/库的官方技术文档或 API 用法（如 Vue ref、Element Plus 组件、TypeScript 特性）",
            "用户问通用前端/技术知识或概念区别（如 ref 和 reactive 的区别、虚拟 DOM 原理），需要查证后回答，不要凭印象闲聊",
        ],
        "when_not_to_use": [
            "问题带有内部指向，例如我们公司、部门、同事、项目或内部资料",
            "用户问某个人本身的信息",
            "用户问需要根据群聊线索推断的事",
            "用户把我们的/内部的报价、数据、方案和网上公开信息做对比，此时不能只做外部搜索",
            "问题命中钉钉组织能力规范词组（打卡记录/考勤统计/排班/花名册/钉盘文件/日志报表等），这类要查钉钉内部系统而不是公网，走 dws_tool",
        ],
        "slots": {
            "keyword": {"type": "string", "description": "核心搜索词（单个主对象）"},
            "keywords": {"type": "array", "description": "同一问题里出现多个并列检索对象（多个城市/产品/公司）时，逐个写出各自的检索词；只有一个对象时留空数组"},
            "answer_mode": {"type": "string", "enum": ["tech", "general", "odds"],
                "description": "公开技术文档/API/通用技术知识填 tech；竞彩/比分/赔率/赛事预测填 odds；其它公开信息（天气、菜单、路线、新闻、法规）填 general"},
            "attach_images": {"type": "boolean", "description": "要菜单/价目/菜品/外观图片等需要配图的内容填 true，否则 false"},
            "multi_question": {"type": "boolean", "description": "一句话里含多个独立问题/诉求、需要逐条回答时填 true；只有一个诉求填 false"},
        },
        "examples": [
            "上海今天天气怎么样",
            "帮我搜一下79号渔船的菜单",
            "打探下那家刚开的小馆子什么菜值得点",
            "劳动法对试用期是怎么规定的",
            "vue技术文档ref的用法",
            "Vue 官方文档里 ref 怎么用",
            "Element Plus el-table 文档",
            "vue3 ref 和 reactive 的区别",
        ],
    },
    {
        "type": "image",
        "description": "搜索并发送现成的网图。",
        "when_to_use": ["用户要发一张或几张现成图片、表情包、风景图、猫图"],
        "when_not_to_use": ["用户明确要求 AI 生成图片", "用户附带图片链接让机器人识别"],
        "slots": {
            "keyword": {"type": "string", "description": "图片主题"},
            "count": {"type": "integer", "description": "张数，没有填 1"},
        },
        "examples": ["来三张风景图", "发张猫图"],
    },
    {
        "type": "text2image",
        "description": "用 AI 生成一张定制图片或海报。",
        "when_to_use": ["用户要求画、生成、制作图片或海报，尤其是引用了定制内容"],
        "when_not_to_use": ["用户要现成网图", "用户只是发图让机器人识别"],
        "slots": {"prompt": {"type": "string", "description": "完整画面描述"}},
        "examples": ["帮我画一只在窗台打盹的猫", "根据这份名单做一张花名海报"],
    },
    {
        "type": "branch_merge",
        "description": "把一个分支合并到另一个或多个分支，通常还要求合并后触发构建并在成功时通知某人。这是代码分支的 git 合并，不是文档/文件合并。",
        "when_to_use": [
            "用户说把某分支合并/合入/合到另一个分支，可能一次指定多个目标分支",
            "用户说合并后构建/然后构建/顺便触发构建",
            "用户附带构建成功后通知某人并转达一句话",
        ],
        "when_not_to_use": [
            "用户只是查构建状态或单纯触发构建——用 jenkins 能力",
            "用户说的是文档、数据或消息的合并",
        ],
        "slots": {
            "source_branches": {"type": "array", "items": {"type": "string"}, "description": "要被合并出去的源分支名数组"},
            "target_branches": {"type": "array", "items": {"type": "string"}, "description": "合并到的目标分支名数组"},
            "build_after": {"type": "string", "description": "是否合并后构建：yes/no"},
            "notify_names": {"type": "array", "items": {"type": "string"}, "description": "构建成功后要通知的人名；群聊名放 notify_group，不要放这里"},
            "notify_group": {"type": "string", "description": "构建成功后要通知的群聊名；通知对象是人或没有通知要求时留空"},
            "notify_message": {"type": "string", "description": "构建成功后要发给通知对象的内容。给了原话就原样保留；只说要通知/提醒就按语义写出内容；没有通知要求时留空"},
        },
        "examples": [
            "把 lfb-purchase 合并到 dev 和 test，然后构建，成功后告诉张三：都改好了",
            "feature-a>dev 构建",
        ],
        "counterexamples": [
            "查一下 dev 构建状态 → jenkins",
        ],
    },
    {
        "type": "command",
        "description": "管理/配置类操作：OA 审批、反馈补丁合并推送回滚、开发需求队列、消息转发、群聊/私聊/陪聊服务开关、请假、未读消息查询、cron 定时任务。这类操作有严格的固定指令格式，LLM 必须把大白话转成清单里已有的标准指令。",
        "when_to_use": [
            "用户要查看或处理 OA 审批待办、同意/驳回某条审批",
            "用户要列出/查看/合并/推送/回滚反馈补丁",
            "用户要提交/查询开发需求",
            "用户要把消息转发给某人或某群",
            "用户要开启或关闭代聊、陪聊、私聊自动回复等服务",
            "用户要在私聊里请假，或查询某人的私聊/群聊未读消息",
            "用户要创建/查看/删除按周期推送的定时任务（每天几点、每周几发什么）",
        ],
        "when_not_to_use": [
            "用户只是查询日程、个人信息、群聊记录、文档或ERP源码——这些有各自独立能力",
            "用户只是闲聊、吐槽、取名、看图或普通问答",
            "用户要触发 Jenkins 构建或用自然语言提问",
        ],
        "slots": {
            "command": {"type": "string", "description": "标准指令原文，必须来自【指令清单】中的 command 或 aliases，例如 /审批、/补丁详情 1、/需求 修复登录、/定时 每天9点提醒发日报"},
            "command_args": {"type": "string", "description": "指令后面的参数，没有则留空"},
        },
        "examples": [
            "看看有哪些审批要我处理 → /审批",
            "把第1个补丁合并进去 → /合并 1",
            "记个需求：给构建加耗时统计 → /需求 给构建加耗时统计",
            "每天9点提醒大家发日报 → /定时 每天9点提醒大家发日报",
        ],
        "counterexamples": [
            "明天有什么会议 → calendar（不是 /日程）",
            "触发一下开发构建 → jenkins",
        ],
    },
    {
        "type": "at",
        "description": "让机器人在群里 @ 指定的人，并可同时向对方传达内容。内容由你按语义产出：用户给了原话就原样转达，用户要求夸奖/问候/感谢/提醒/调侃等就由你写出要发的话。",
        "when_to_use": ["用户明确要求机器人 @ 某些人", "用户让机器人艾特某人并传达一句话或做一句话的互动"],
        "when_not_to_use": [
            "用户只是向机器人提问", "用户问某人是谁",
            "用户让机器人自己产出内容（评分/打分/评价/出题/总结/翻译等），"
            "即使指代消解补全后的句子里出现『给某人…』也不是 @ 人请求",
            "句子里只有呼叫机器人的 @机器人名，没有任何要求机器人去 @ 别人的动作",
        ],
        "slots": {
            "at_names": {"type": "array", "items": {"type": "string"}, "description": "要 @ 的人名；没写名字但上下文能确定时也填；要求 @全体/所有人/全员时留空（改用 at_all）"},
            "at_all": {"type": "boolean", "description": "是否要 @ 全体成员：用户明确要求 @全体、所有人、全员、每个人、群里每个人时填 true；只 @ 某几个具体的人时填 false。填 true 时 at_names 留空"},
            "message": {"type": "string", "description": "要发给对方的内容。原话转达就原样保留文字和标点；用户要求生成内容（夸一下、问好、感谢、提醒等）时直接写出要发的话；只是 @ 人且没有任何要传达的内容时才填空字符串"},
        },
        "examples": [
            "帮忙 @ 一下张三和王五 → at_names=[张三,王五], message=''",
            "艾特陈潘说可以没用，别人有的我也必须要有 → at_names=[陈潘], message=可以没用，别人有的我也必须要有",
            "艾特叶智强并夸一下他 → at_names=[叶智强], message=你写代码又快又稳，这次真的靠谱，赞！",
        ],
    },
    {
        "type": "game",
        "description": "在群里开一局多人小游戏、查看或结束当前游戏：成语接龙、猜数字、脑筋急转弯抢答。机器人出题并全权当裁判（判定、宣布胜负、计分），答案不公开；不代发红包。同一群已有游戏时不会重复开局。",
        "when_to_use": [
            "用户说要玩游戏、来一局、开一局，并点名玩法（成语接龙/猜数字/脑筋急转弯/抢答）",
            "用户问当前游戏进度、游戏规则、要结束/收摊当前游戏",
        ],
        "when_not_to_use": [
            "用户只是在正常提问、查资料或闲聊，即使话题里出现『游戏』二字（如游戏行业、游戏策划）",
            "用户发的是游戏进行中的一次输入（一个数字、一个四字成语、一个抢答答案）——这些由 game_mode 的形态闸门直接处理，不经过能力路由（成语按内置词典校验，@ 其它机器人/群友的消息不算游戏输入）",
            "用户要的是逻辑推理题/真假话排序题，那是 inference",
        ],
        "slots": {
            "game_kind": {"type": "string", "enum": ["idiom", "guess", "riddle", "status", "rules", "end"], "description": "idiom=成语接龙，guess=猜数字，riddle=脑筋急转弯抢答，status=查状态，rules=看规则，end=结束"},
            "game_args": {"type": "string", "description": "仅成语接龙可填首个四字成语，且必须是内置成语词典收录的真成语（不是成语的四字词会被提示换一个；接龙支持同字或同音字）；猜数字绝不填答案（群消息会泄露答案，答案由机器人随机生成）；没有则留空"},
        },
        "examples": [
            "我们来玩成语接龙吧 → game_kind=idiom",
            "开一局猜数字 → game_kind=guess",
            "来个脑筋急转弯抢答 → game_kind=riddle",
            "现在游戏进行到哪了 → game_kind=status",
            "游戏规则是什么 → game_kind=rules",
            "不玩了，结束游戏 → game_kind=end",
        ],
        "counterexamples": [
            "50 → 猜数字的一轮输入，不是 game 能力",
            "今天天气怎么样 → 普通 chat 提问，游戏期间也不屏蔽",
        ],
    },
]

TYPE_ALIASES = {
    "dify": "dify_knowledge",
    "knowledge": "dify_knowledge",
    "search": "websearch",
    "image_search": "image",
    "generate_image": "text2image",
    "build": "jenkins",
    "computer": "computer_use",
    "cua": "computer_use",
    "desktop": "computer_use",
    "pc_control": "computer_use",
    "computer_control": "computer_use",
}


class RouteError(RuntimeError):
    """LLM 没有给出可用的能力选择。"""


def _normalise_text(value: Any, limit: int = 240) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _current_request_snippet(text: Any) -> str:
    """Readable prefix of the 【当前请求】 block for cache-key debugging."""
    m = re.search(r"【当前请求】\s*(.*?)(?=\n\n【|$)", str(text or ""), re.S)
    raw = _normalise_text(m.group(1) if m else text, 120)
    return re.sub(r"[\s，,。.!！?？、:：;；]+", "", raw).lower()[:120]


def _as_int(value: Any, default: int = 0) -> int:
    try:
        if value in (None, "", False):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_list(value: Any) -> List[str]:
    if isinstance(value, list):
        raw = value
    elif isinstance(value, str):
        raw = [value]
    else:
        return []
    return [_normalise_text(v, 40) for v in raw if _normalise_text(v, 40)]


class CapabilityRouter:
    """用能力清单驱动 LLM 选择功能分支；失败时抛出异常交给调用方兜底。"""

    def __init__(self, llm_call: Callable[..., str], *,
                 capabilities: Optional[List[Dict[str, Any]]] = None,
                 cache_seconds: int = 300,
                 min_confidence: float = 0.0,
                 retries: int = 1,
                 max_tokens: int = 900,
                 bot_names: Optional[List[str]] = None,
                 command_catalog: Optional[List[Dict[str, Any]]] = None):
        self.llm_call = llm_call
        self.capabilities = list(capabilities or CAPABILITY_SPECS)
        self.cache_seconds = max(0, int(cache_seconds or 0))
        self.min_confidence = max(0.0, min(1.0, float(min_confidence or 0.0)))
        self.retries = max(0, int(retries or 0))
        self.max_tokens = max(200, int(max_tokens or 900))
        self.bot_names = [str(x).strip().lstrip("@") for x in (bot_names or []) if str(x).strip()]
        self.command_catalog = list(command_catalog or [])
        self._cache: Dict[str, tuple] = {}
        self._by_type = {str(c.get("type") or ""): c for c in self.capabilities}

    @property
    def allowed_types(self) -> List[str]:
        return list(self._by_type.keys())

    def build_messages(self, text: str, mode: str = "@",
                       context: str = "") -> List[Dict[str, str]]:
        manifest = json.dumps(self.capabilities, ensure_ascii=False, indent=2)
        system = (
            "你是功能路由器。请通读用户请求，理解动作、对象和上下文后，从【能力清单】里"
            "选择唯一一个最匹配的能力；不要按零散关键词做匹配，也不要因为某个词出现就机械选类。\n"
            "只输出严格 JSON，不要解释、不要 Markdown 代码块：\n"
            '{"type":"能力type","confidence":0到1的数字,"intent_words":"补全后的完整可执行请求",...该能力的slots字段}\n'
            "仲裁要求：\n"
            "- 先看用户真正想完成什么；有多个能力都可能时，选更具体、能实际执行用户动作的那个，chat 只作兜底。\n"
            "- 能力里的 when_not_to_use 是硬边界，命中排除语义时不得选择该能力。\n"
            "- 输出字段只能使用所选能力 slots 中声明的字段，加上 type/confidence/intent_words，"
            "以及通用编排字段 step/when/use_result_from/requires_confirm；不要输出 Manifest 里没有的其它字段。\n"
            "- 槽位按语义填充，不要做触发词匹配：描述里的举例只是帮助理解，用户换一种说法、没出现举例的词，只要语义上该填就必须填。\n"
            "- 内容类槽位（message、notify_message、topic、prompt 等）由你根据意图直接产出最终内容："
            "用户给了原话就原样保留文字和标点；用户要求你生成/创作/写出某段内容（夸奖、问候、感谢、提醒、调侃、文案等）"
            "就按语义写出要发送的话填进槽位，不要填空、不要只写动作名、也不要留到执行层再生成。"
            "只有该能力确实没有要传达的内容时才填空字符串。"
            "槽位值要符合声明的类型和对象归属：布尔填 true/false、整数填数字、数组只放该槽位语义的对象"
            "（人名数组不放群聊名，也不放「所有人」这类全体指称）。\n"
            "- intent_words 要把省略和指代补全成一句可直接执行的完整请求，保留关键对象和时间信息。\n"
            "- 出现『算了/还是/但是/改成/换成』是用户对前面对象的修正：仍要按完整语义理解整句，"
            "把修正前后涉及的对象都列进 keywords，intent_words 里也不要丢掉它们。\n"
            "- 若用户只是询问你的身份、模型或能力，选 chat，不要推断或调用工具。\n"
            "- 用户只回复『确认/确定/继续/执行/算了/取消/不用』等确认词时，那是对上一条待确认动作的应答，"
            "不是新请求；选 chat 且不要填任何动作槽位，绝不要判成 dws_action 等动作能力。\n"
            "- 请求开头的 @名字通常只是呼叫/选中机器人，不代表要把任务转给别的机器人；不要仅因 @ 的名字不是本机器人就选 chat。只有明确『让/叫某个机器人去做』时才视为转派。\n"
            "- 【吐槽可点名机器人】type=roast 时被吐槽对象可以是群里其它 AI 机器人/助手，把名字原样填进 target；只有呼叫本机器人的 @ 前缀不算 target。\n"
            "- 若用户请求超出所有能力范围，选最接近的现有能力；实在没有对应动作才选 chat。\n"
            "- 一句话里有多个动作时（不只是多个独立问题，还包括『先查 X，看完结果再决定要不要做 Y』"
            "这类前后依赖、带条件『如果/没…的话/就』、或『顺便/然后/接着/再/另外』承接的后续动作），"
            "逐句理解每个动作：只要它们需要不同能力或不同执行时机，不要只选一个，"
            "改输出 {\"intents\":[能力结果1,能力结果2,...],\"confidence\":整体把握,\"intent_words\":\"完整原始请求\"}；"
            "intents 里每个元素都按所选能力输出自己的 type、confidence、intent_words 和槽位，按用户提问顺序排列，最多 5 个。"
            "【绝不能把后续动作只写进 intent_words 就当完成】，那会导致后半段被静默丢弃；"
            "即使某个后续动作暂时没有完全对应的能力，也要在 intents 里用最接近的能力（实在没有才用 chat）把它列出来。\n"
            "- 通用编排字段（可出现在 intents 的任一元素里，不属于能力 slots）："
            "step=该步骤标识（字符串，供后续引用）；use_result_from=引用前序哪个 step 的结果（不填默认最近一步）；"
            "when=执行条件：优先写成中文业务条件描述（字符串，如『我还没有接受这个邀请』），"
            "执行层会结合前序步骤的真实结果智能判定；"
            "只有确实知道结果字段名时才写对象 {\"path\":\"payload.字段名\",\"op\":\"if_none|if_any|equals|not_equals|in|not_in|contains|not_contains\",\"value\":期望值}，"
            "【不要凭猜测编造字段名或把期望值当字段】；"
            "不填 when 表示无条件执行；requires_confirm=该动作需要群内人工确认后才可执行时填 true（写操作/有副作用的动作一律填 true）。\n"
            "- 【后续动作落点】复合请求里的后续动作若没有对应专项能力，优先用 dws_action 并在 query 里原样写动作描述；"
            "执行层会按钉钉运行时能力目录现选命令，写操作自动进入群内二次确认，不需要任何固定业务指令。\n"
            "- 【根据组织信息生图】『根据/基于 + 我们公司的组织架构/人物架构/人员关系/部门层级/花名册 + 生成一张图片（海报/架构图）』："
            "这里的 X 描述的是公司组织数据，不是一份文档名，绝不能判成 query/file 去找文档。"
            "应先用一个能查组织真实数据的步骤取数（personal_info 的组织架构，或 dws_action 查钉钉组织数据），"
            "再让 text2image 生成；生成步骤填 use_result_from 引用取数步骤，执行层会自动把真实数据注入画面描述。\n"
            "- 【发到群里不单独拆动作】text2image / image / video 等生成类能力本身就会把结果发到当前群；"
            "用户说『发到群里/发群里/发到当前群/发出来』只是交代结果去向，不要为它再拆一个 dws_action 步骤。"
            "只有明确要发到【另一个】群或发给某个具体人时，才需要单独的发送动作。\n"
            "- 同一能力的多个对象（比如查张三和李四的岗位、发两份文档）要合并成一个能力并用 persons/keyword 等数组槽位，不要拆成多个 intents；"
            "只有一个动作时直接输出单个能力对象，不要包 intents。\n"
            "- 【按姓名特征筛人】用户要找出『名字里带某字/某词的一批同事』（如『姓名带婷的都有谁』『名字里含强的同事』『姓李的有哪些人』）时，"
            "type=personal_info 且必须填 name_patterns（特征字/词数组，如 [\"婷\"]），name_scope 按范围填 company/my_dept/具体部门名；"
            "此时 person 和 persons 必须留空——『婷』『李』是姓名特征不是人名，不得塞进 persons，否则执行层会当成具体人去查并落到网上搜索。\n"
            "- 【姓名特征必须解析成具体字】用户用序号/常识指代姓氏时，name_patterns 必须填【解析后的具体姓氏字】，"
            "不要填序号描述：『百家姓第1个和第3个』→ [\"赵\",\"孙\"]（赵钱孙李），『百家姓第2个』→ [\"钱\"]，"
            "『姓李的』→ [\"李\"]。『26个字母姓氏』→ name_patterns 要列满 26 个拼音首字母对应的具体姓氏字"
            "（如 B→[\"白\"]、C→[\"陈\"]、L→[\"李\"]、Z→[\"赵\"]，每个字母挑一个真实存在的姓），不要只给字母或省略。\n"
            "- 【数量】用户明确说每人/每姓取几个（『每个首字母一个人』『各查5个』）时，"
            "在 intent_words 里保留这个数量词，执行层会据此截断；没说数量则列出全部匹配人员。\n"
            "- 【看电脑/操控电脑】用户明确让看『电脑屏幕/桌面/当前界面/画面』、截屏、列本机文件/读本机文件、"
            "或让在这台电脑上打开/操作应用时，type=computer_use：action 按语义选 screen（看屏幕/截屏）、"
            "fs_list（列目录看文件）、fs_read（读文件内容）、app（打开应用）、gui（点击/输入/按键等界面操作），"
            "path 填提到的本机路径，app 填应用名；query 原样保留用户原话。"
            "注意区分：『查群里的消息』『查钉钉打卡/通讯录』『网上搜一下』都不是 computer_use。\n"
            f"【能力清单】\n{manifest}\n"
        )
        if self.command_catalog:
            catalog = json.dumps(self.command_catalog, ensure_ascii=False, indent=2)
            system += (
                "\n【指令清单·仅 type=command 时使用】\n"
                "command 字段必须原样取自下面清单里的 command 或 aliases，"
                "不要凭空编造指令名；参数放进 command_args，不要塞进 command：\n"
                f"{catalog}\n"
                "- 只转换语义明确的管理/配置请求；拿不准是普通能力还是指令时，选普通能力。\n"
                "- 「/日程」查询走 calendar 能力，「/构建」触发走 jenkins 能力，不要转成 command。\n"
            "- 只要请求里含有『把某分支合并到某分支』这类代码分支合并动作，无论后面是否还要求构建或通知，"
            "都必须整体选 branch_merge 并填好源/目标分支，不要只选 jenkins 而漏掉合并动作；"
            "单纯查构建状态或只触发构建才选 jenkins。\n"
            )
        user = (
            f"【场景】{mode or '@助手'}\n"
            f"【当前请求】\n{text}\n"
        )
        if context and _normalise_text(context) != _normalise_text(text):
            user += f"\n【已消解上下文，仅供补全指代，不改变当前动作】\n{context}\n"
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

    def route(self, text: str, mode: str = "@",
              context: str = "") -> Dict[str, Any]:
        raw_text = str(text or "")
        cache_key = self._cache_key(raw_text, mode, context)
        if cache_key:
            hit = self._cache.get(cache_key)
            if hit and time.time() - hit[0] <= self.cache_seconds:
                return dict(hit[1])
            self._cache.pop(cache_key, None)

        messages = self.build_messages(raw_text, mode, context)
        last_error = "no attempt"
        for attempt in range(self.retries + 1):
            try:
                raw = self.llm_call(
                    messages,
                    max_tokens=self.max_tokens,
                    temperature=0,
                )
                obj = self._parse(raw)
                result = self._normalise_result(obj, raw_text)
                if self.min_confidence > 0:
                    conf = float(result.get("confidence", 0.0))
                    if conf < self.min_confidence:
                        raise RouteError(
                            f"low confidence {conf:.2f} < {self.min_confidence:.2f}")
                if cache_key:
                    self._cache[cache_key] = (time.time(), dict(result))
                return result
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
        raise RouteError(last_error)

    def clear_cache(self) -> None:
        self._cache.clear()

    # -- internal ----------------------------------------------------------
    def _cache_key(self, text: str, mode: str, context: str) -> str:
        if self.cache_seconds <= 0:
            return ""
        parts = [mode, re.sub(r"^@\S+\s*", "", text or "")]
        if context and _normalise_text(context) != _normalise_text(text):
            parts.append(context)
        joined = re.sub(r"[\s，,。.!！?？、:：;；]+", "", "\n".join(parts)).lower()
        # The classify text starts with a long 【引用的消息】 block.  The old
        # [:300] truncation dropped 【当前请求】 entirely, so different requests
        # inside one quoted thread collided on the same cached route result.
        # Hash the FULL text (context included) and keep a readable request
        # prefix so distinct requests never share a key and keys stay greppable.
        digest = hashlib.sha1(joined.encode("utf-8")).hexdigest()[:16]
        return ":".join((mode, _current_request_snippet(text), digest))

    def _parse(self, raw: Any) -> Dict[str, Any]:
        text = str(raw or "").strip()
        if not text:
            raise RouteError("empty router output")
        if text.lower().startswith("json"):
            text = text[4:].strip()
        text = text.strip("`").strip()
        try:
            obj = json.loads(text)
        except Exception:
            start, end = text.find("{"), text.rfind("}")
            if start < 0 or end <= start:
                raise RouteError("router output is not JSON")
            try:
                obj = json.loads(text[start:end + 1])
            except Exception as exc:
                raise RouteError(f"router JSON parse failed: {exc}")
        if not isinstance(obj, dict):
            raise RouteError("router output is not an object")
        return obj

    def _normalise_result(self, obj: Dict[str, Any], fallback_text: str) -> Dict[str, Any]:
        """Accept both legacy single-intent JSON and multi-intent JSON."""
        if "intents" not in obj:
            return self._normalise(obj, fallback_text)
        arr = obj.get("intents")
        if not isinstance(arr, list) or not arr:
            raise RouteError("empty intents array")
        items = [item for item in arr if isinstance(item, dict)]
        if len(items) != len(arr):
            raise RouteError("bad intent item in intents")
        results = [self._normalise(item, fallback_text) for item in items[:5]]
        main = dict(results[0])
        main["_multi_intents"] = results
        # Whole request is only as trustworthy as its weakest sub-intent.
        main["confidence"] = min(float(r.get("confidence", 0.0)) for r in results)
        main["intent_words"] = _normalise_text(
            obj.get("intent_words") or fallback_text, 160)
        return main

    def _normalise(self, obj: Dict[str, Any], fallback_text: str) -> Dict[str, Any]:
        raw_type = obj.get("type")
        if not isinstance(raw_type, str) or not raw_type.strip():
            raise RouteError("router output has no type")
        routed_type = str(raw_type).strip().lower()
        routed_type = TYPE_ALIASES.get(routed_type, routed_type)
        spec = self._by_type.get(routed_type)
        if spec is None:
            raise RouteError(f"unknown capability type: {routed_type}")

        slots = obj.get("slots")
        merged: Dict[str, Any] = {}
        if isinstance(slots, dict):
            merged.update(slots)
        for key, value in obj.items():
            if key not in ("type", "confidence", "intent_words", "slots"):
                merged[key] = value

        allowed_slots = set((spec.get("slots") or {}).keys())
        clean: Dict[str, Any] = {"type": routed_type}
        # 通用编排字段不属于任何能力的 slots，单独放行并按类型收敛；否则会被
        # allowed_slots 白名单丢掉，条件/依赖型后续动作就静默消失了。
        for key in ORCHESTRATION_FIELDS:
            if key not in merged:
                continue
            value = merged[key]
            if key == "when":
                # 条件既支持 {path, op, value} 结构，也允许 LLM 给纯文本描述。
                clean[key] = value if isinstance(value, (dict, list)) \
                    else _normalise_text(value, _ORCH_TEXT_MAX)
            elif key == "requires_confirm":
                clean[key] = value if isinstance(value, bool) else \
                    str(value).strip().lower() in (
                        "true", "1", "yes", "y", "是", "对", "需要")
            else:
                clean[key] = _normalise_text(value, 120)
        try:
            conf = float(obj.get("confidence", 0.8))
        except (TypeError, ValueError):
            conf = 0.8
        clean["confidence"] = max(0.0, min(1.0, conf))
        words = _normalise_text(
            obj.get("intent_words") or merged.get("intent_words") or fallback_text, 160)
        clean["intent_words"] = words

        for key in allowed_slots:
            if key not in merged:
                continue
            value = merged[key]
            schema = (spec.get("slots") or {}).get(key) or {}
            if schema.get("type") == "integer":
                clean[key] = _as_int(value)
            elif schema.get("type") == "array":
                clean[key] = _as_list(value)
            elif schema.get("type") == "boolean":
                if isinstance(value, bool):
                    clean[key] = value
                else:
                    clean[key] = str(value).strip().lower() in (
                        "true", "1", "yes", "y", "是", "对")
            else:
                clean[key] = _normalise_text(value, 240)

        # 字段语义修正（不是分支选择）：这些字段下游有固定枚举/格式。
        if routed_type == "query":
            kind = str(clean.get("kind") or "message").lower()
            clean["kind"] = kind if kind in ("message", "file") else "message"
            # 只收敛「填了但非法」的值；槽位缺失时留空，交给执行层的正则二道防线。
            if "response_mode" in clean:
                mode = str(clean["response_mode"]).strip().lower()
                clean["response_mode"] = mode if mode in ("summary", "list") else "list"
        if routed_type == "jenkins":
            action = str(clean.get("action") or "status").lower()
            zh_action = {"触发": "trigger", "重新构建": "trigger", "构建": "trigger",
                         "日志": "log", "查日志": "log", "状态": "status", "查状态": "status"}
            clean["action"] = zh_action.get(action, action)
            if clean["action"] not in ("status", "trigger", "log"):
                clean["action"] = "status"
            job = str(clean.get("job") or "").strip().lower()
            job_alias = {"测试": "test", "开发": "dev"}
            clean["job"] = job_alias.get(job, job)
        if routed_type == "computer_use":
            action = str(clean.get("action") or "").strip().lower()
            zh_action = {
                "看屏幕": "screen", "截屏": "screen", "截图": "screen",
                "screen": "screen", "screenshot": "screen",
                "列目录": "fs_list", "看文件": "fs_list", "列文件": "fs_list",
                "list": "fs_list", "ls": "fs_list",
                "读文件": "fs_read", "读取文件": "fs_read", "read": "fs_read",
                "打开应用": "app", "app": "app", "open_app": "app", "open": "app",
                "操作": "gui", "操作界面": "gui", "点击": "gui", "输入": "gui", "gui": "gui",
            }
            action = zh_action.get(action, action)
            if action in ("screen", "fs_list", "fs_read", "app", "gui"):
                clean["action"] = action
            else:
                # 槽位缺失/非法时留空，交给执行层从原话判断动作
                clean.pop("action", None)
            if clean.get("actions"):
                steps = []
                for raw_action in clean["actions"]:
                    a = zh_action.get(str(raw_action).strip().lower(),
                                      str(raw_action).strip().lower())
                    if a in ("screen", "fs_list", "fs_read", "app", "gui") and a not in steps:
                        steps.append(a)
                if steps:
                    clean["actions"] = steps[:5]
                    if not clean.get("action"):
                        clean["action"] = steps[0]
                else:
                    clean.pop("actions", None)
            if not clean.get("query"):
                clean["query"] = _normalise_text(fallback_text, 240)
        if routed_type == "websearch" and "answer_mode" in clean:
            mode = str(clean["answer_mode"]).strip().lower()
            clean["answer_mode"] = mode if mode in ("tech", "general", "odds") else "general"
        if routed_type == "personal_info":
            # 按姓名特征筛人时，person/persons 必须清空，避免执行层把特征字
            # 当成具体人名去查（这正是『带婷』落到 websearch 的根因之一）。
            if clean.get("name_patterns"):
                clean["name_patterns"] = [
                    str(p).strip() for p in clean["name_patterns"] if str(p or "").strip()
                ]
                if not clean["name_patterns"]:
                    clean.pop("name_patterns", None)
                else:
                    clean.pop("person", None)
                    clean.pop("persons", None)
            if "name_scope" in clean:
                scope = str(clean["name_scope"]).strip()
                scope_alias = {"全公司": "company", "公司": "company", "整个公司": "company",
                               "我们部门": "my_dept", "本部门": "my_dept", "我部门": "my_dept"}
                scope = scope_alias.get(scope, scope)
                if scope in ("company", "my_dept") or scope:
                    # company / my_dept / 具体部门名（如『研发部』）都保留
                    clean["name_scope"] = scope
                else:
                    clean["name_scope"] = "company"

        # @ 里的人名不应该是机器人自己；过滤后保持数组类型。
        if routed_type == "at" and clean.get("at_names"):
            names = {n.lower() for n in self.bot_names}
            clean["at_names"] = [n for n in clean["at_names"] if n.lower() not in names]
        # 确定性护栏（owner 2026-12-17）：指代消解补全句里出现「给某人…」时，
        # 模型容易把「@biu++ 请给邹京龙回答的题评分」误判成 at（向某人传达内容）。
        # 真正的 @ 请求必有明确目标人或 at_all；两者都没有就不该进 at 分支，
        # 否则执行层会回「没找到要@的人」，把评分/评价类请求变成噪音回复。
        if (routed_type == "at" and not clean.get("at_all")
                and not clean.get("at_names")):
            clean["type"] = "chat"
            clean["confidence"] = min(clean["confidence"], 0.6)
            clean.pop("message", None)
        if routed_type in ("personal_info", "style_summary") and clean.get("persons"):
            names = {n.lower() for n in self.bot_names}
            clean["persons"] = [n for n in clean["persons"] if n.lower() not in names]
        # owner 2026-12-17 23:12：机器人能力比较被 LLM 类比成「谁最话多」
        # 的推断题时，确定性改判 chat，不依赖模型每次都读对 when_not_to_use。
        if (routed_type == "inference"
                and _BOT_CAPABILITY_COMPARE_RE.search(str(fallback_text or ""))):
            clean["type"] = "chat"
            clean["confidence"] = max(clean["confidence"], 0.85)
            clean.pop("question", None)
            clean.pop("keyword", None)
        # owner 2026-12-17：吐槽允许点名群里其它机器人/助手，但不能自评。
        if routed_type == "roast":
            target = str(clean.get("target") or "").strip().lstrip("@").lower()
            if target and target in {n.lower() for n in self.bot_names}:
                clean["target"] = ""
        return clean
