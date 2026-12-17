# dingtalk-bot

钉钉群聊 / 私聊智能机器人开源版：意图分类、Jenkins/GitLab 运维、OA 请假、Dify 工作流、反馈自进化。

> 本仓库为**脱敏开源版**，不含任何 webhook、secret、api_key、cookie、token 或真实聊天数据。
> 内部闭源版本另行维护，配置模板见 `config.example.json`。

## 功能

- **群聊机器人**：`@bot-a` / `@bot-b` 多机器人、多群路由，支持代聊、陪聊（按群开关）。
- **运维**：Jenkins 构建触发/状态/失败日志/修复建议；GitLab MR 合并与多分支构建（`src>dev&test build`）。
- **OA**：在自己的单聊窗口（私聊自己/机器人，非群聊）用 `/请假` 固定口令提交请假；草稿 + 确认两步，支持代理人、图片、工作时间自动算时长。
- **Dify 集成**：意图分类、网页助手、7 模式合并版 `text-analyst`、陪聊/代聊 `conversation-agent`。
- **自进化**：群聊记忆沉淀、网页反馈评分（1-5 分 + 问题类型，≤3 分或带标签/备注触发改进）、延迟 1 分钟自动生成修复候选分支。群聊 `0 / 0+理由` 已停用，可用 `reply_feedback.chat_feedback_enabled` 重新开启。
- **转发**：管理员用 `/发送 <姓名或群名> [内容]` 把聊天消息转给个人或群聊，目标自动识别；旧口令 `/转发给`、`/转发到` 仍兼容并强制指定个人/群聊目标。不写内容则转发引用消息。引用消息+手写内容时先发引用消息，再单独发手写内容。口语条数（上面/最近 N 条、左边 N 条=他人、右边 N 条=本人）使用钉钉原生合并转发，后面加手写内容则先发历史消息再单独发手写内容；手写多条用单独一行 `===` 分隔合并为一条 markdown、不加转发头。
- **指令帮助**：任意指令后加「帮助」即返回用法，如 `/审批 帮助`、`/构建 帮助`、`/补丁详情 帮助`；`/帮助` 列出全部指令，`/帮助 审批` 查单条。群聊/私聊均可，只读、对所有人生效。用法文本见 `command_help.py`，指令名从 `config.json` 读取。
- **其他**：网页抓取（curl 回退）、消息检索与归纳、@ 人、红包提醒、撤回监听等。

## 目录

| 文件 | 说明 |
|---|---|
| `bot.py` | 主逻辑：Dify 客户端、意图分类、Jenkins/GitLab、网页、反馈、自进化 |
| `llm_capability_router.py` | LLM 能力路由：用自然语言能力清单让模型自主选择功能分支并抽槽位（正常请求首选） |
| `intent_engine.py` | 声明式意图引擎：关键词/正则规格与仲裁，仅在 LLM 路由失败时应急兜底 |
| `group_services.py` | 群聊监听与事件分发（dws event +listen-im） |
| `direct_reply.py` | 私聊监听与 OA 请假入口 |
| `command_help.py` | 所有斜杠指令的帮助文本与匹配（`/指令 帮助`、`/帮助`） |
| `bench_fallback_latency.py` | 兜底链路耗时基准：实测“不命中本地意图”时的意图分析 + 回答生成耗时（stub 发送） |
| `oa_leave.py` | OA 请假模块（口令解析、时间换算、草稿/提交） |
| `feedback_auto_fix.py` | 负反馈延迟自动修复巡检器 |
| `config.example.json` | 配置模板（脱敏），复制为 `config.json` 后填写 |
| `config.json` | 本地真实配置（含密钥，已 gitignore） |
| `req_scanner.py` | 需求扫描线程：收到聊天通知后立即扫描 `/需求` 队列，委托 WorkBuddy 会话改代码 |
| `unified_workers.py` | 独立 worker 进程：负反馈巡检器、需求扫描、网页反馈双向同步、代码热重载 |
| `scheduler.py` | cron 定时任务：按 cron 表达式到点发消息到群/人，作为 worker 线程运行 |
| `forward_msg.py` | 管理员转发聊天消息到个人或群聊（群聊/私聊通用） |
| `feedback_web.py` | 网页反馈：本地/公网两种模式，答复列表服务端分页（默认每页 50 条）+ 1-5 分评分 |
| `feedback_web_publish.py` | 生成脱敏公网站点（人名/公司名/链接替换） |
| `feedback_web_sync.py` | 双向同步：`--push` 推脱敏新回复、`--pull` 拉回评分与处理状态；worker 每 120s 自动执行 |

## 快速开始

```bash
# 1. 安装依赖（按需）
pip install requests pyyaml

# 2. 准备配置
cp config.example.json config.json
# 编辑 config.json，填写 webhook、secret、api_key、cookie 等

# 3. 启动群聊服务
python -u group_services.py

# 4. 启动私聊服务
python -u direct_reply.py

# 5. 启动统一 worker 进程（负反馈巡检 + /需求 扫描）
python -u unified_workers.py
```

> 依赖钉钉 dws CLI（`dws event +listen-im`、`chat`、`oa` 等命令）及对应权限。

## 配置说明

- 复制 `config.example.json` → `config.json` 后填写真实值；`config.json` 含密钥，已在 `.gitignore` 中排除，**不要提交**。
- 机器人名、管理员姓名、群名等身份信息全部由 `identity` / `bots` / `query_whitelist` 等配置驱动，源码中没有真实名称；不填 `identity` 时程序会从既有白名单自动回退。
- `dify.merged_text_workflow=true` 时所有文本生成子模块统一走 `dify.text_analyst` 应用。
- `dify.classify_backend=dify` 时启用意图分类熔断：连续 `classify_fail_threshold`（默认 2）次失败后，在 `classify_fail_cooldown`（默认 600 秒）内直接走本地 LLM，避免坏后端每条消息白等超时。`python bench_fallback_latency.py` 可实测兜底链路耗时（仅 stub 发送，LLM/dws 仍真实调用）。
- `feedback_auto_fix` 段控制负反馈自动修复：`delay_seconds=60`（1 分钟）、`auto_push`/`create_pr` 默认关闭，需配置 GitHub 远端和 token 后才可开启。
- `req_scanner` 段控制需求扫描：管理员在群聊/私聊 `/需求 <描述>` 写入队列后，聊天服务立即 POST `notify_port`（默认 47833）唤醒 worker；worker 扫描到新需求后通过本地 MCP 创建一次性 WorkBuddy 会话，按固定 7 步改代码→测试→合并本地 `main`（不推送）→回写结果。`fallback_poll_seconds`（默认 600）仅用于通知丢失时兜底。需求写入 `done/failed` 后，worker 的完成通知线程（默认 10 秒检查一次）会自动私聊通知管理员，首次启动只建基线、不补发历史需求。可用 `python req_scanner.py --status` 查看队列状态。
- `unified_workers.enabled` 控制 worker 进程内的两个线程；worker 与群聊/私聊解耦，重启群聊或私聊不影响巡检和需求扫描。
- `unified_workers.scheduler`（默认 `enabled=false`）开启 cron 定时任务：编辑 `scheduler_jobs.json` 定义任务，`scheduler.py` 按 cron 到点发消息；改 jobs 文件自动热加载，改开关需重启 worker。
- 配置支持热重载，但 `feedback_auto_fix.delay_seconds`、`req_scanner.notify_port` 等 daemon 启动参数在 worker 启动时读取一次，修改后需重启 worker 才生效。
- `llm_capability_router.enabled`（默认 true）开启 LLM 能力路由：`llm_capability_router.py` 用每个功能的自然语言描述、适用/不适用边界和示例让模型自主选择分支，不再靠补关键词或调正则。路由失败时按 `fallback_to_local`（默认 true）回退 `intent_engine` → 旧 OR 链 → Dify/LLM 分类。`cache_seconds=300` 缓存同一请求，`min_confidence=0` 表示低置信度交给现有门控处理。模型链用 `llm.router_model.model_chain`，未配置时回退 `llm.reference_model.model_chain`。`INTENT_LOG.route_source=llm_capability|fallback` 可核对实际来源。
- 一句话多个独立问题：LLM 会输出 `intents:[{type,slots,intent_words},...]`，路由器归一化为 `_multi_intents`（按提问顺序，最多 5 条，整体置信度取最弱子意图），`_process_event_impl()` 逐条分发执行，不再只答第一个。同一能力的多个对象（如查张三和李四）仍合并为一个意图并用 `persons` 数组。`INTENT_LOG.multi_intents` 记录子意图类型序列。
- 大白话转指令（仅 @机器人 时）：能力路由新增 `command` 能力，把「帮我看看有哪些审批」「把第1个补丁合并进去」这类请求转成标准指令（`/审批`、`/合并 1`）。指令清单来自 `command_help.command_catalog()`，与 `/帮助` 同源；执行时由 `group_services.py` 注册的 handler 走**原有权限校验和业务逻辑**，静默执行不加提示，零额外 LLM 调用。查日程/触发构建仍走各自的 calendar/jenkins 能力，不转成指令。日志关键字：`nl command converted msg=...`。
- 大白话分支合并：能力路由新增 `branch_merge` 能力，「把 lfb-purchase 合并到 dev 和 test，然后构建，成功后告诉许惠敏：bug都改好发到测试了」会整体输出源/目标分支、是否构建、通知人和通知内容，再还原成规范化 `lfb-purchase>dev、test 构建` 交给既有合并 handler（复用 admin 通知门控）。这样不会再把合并动作吞成单纯 jenkins 构建。日志关键字：`nl branch merge msg=...`。
- 排它任务冲突（Jenkins）：构建日志出现「发现正在执行的任务 …」「当前为排它任务，请…再重试！」时，明确标记为 `[排它任务冲突]` 错误（不是代码问题，跳过 Dify 失败分析），`test status` 与构建完成通知都会标注「FAILURE（排它任务冲突）」。`jenkins.exclusive_retry`（默认开启，`poll_seconds=15`、`wait_timeout_seconds=1800`、`max_retries=1`、`stable_checks=2`）会只读轮询日志里列出的冲突任务（含非白名单 job，仅 GET，不触发），确认连续空闲后自动重新触发白名单内的构建并沿用原通知参数；等待状态存 `jenkins_state.json` 的 `exclusive_retries`，重启可恢复。日志关键字：`jenkins exclusive error`、`jenkins exclusive auto-retry`。
- `intent_context.engine_enabled`（默认 true）仅控制应急兜底用的声明式意图引擎：`intent_engine.py` 仍保留分句+整句双通道、`triggers/vetoes/requires/priority` 仲裁和 `engine_trace`，正常请求不再经过它；`engine_trace_log=true` 时可在回退日志里看到命中词、否决和排序，用 `grep INTENT_LOG bot.log` 回溯。
- `/记忆 忘记 <关键词>`（仅管理员，需在群里 @ 机器人，如 `@biu++ /记忆 忘记 某关键词`）删除本群自我进化记忆里包含该关键词的条目并回复删除条数；只作用于当前 `conversation_id`，不会清掉其它群的沉淀，无群归属的旧记录保守保留。不带关键词时回用法提示。记忆本身由 `self_memory_extract()` 从群聊里带约定/规则/术语等信号的消息自动沉淀，回答 chat 时按当前群召回 top_k 条注入提示词；目前没有「查看/统计/添加」子命令。
- 多人同时 @ 的并发应答（owner 2026-12-14，方案 A）：`group_services.py` 监听主循环仍单线程做事件读取、去重与 `seen` 落盘，只把 `dispatch` 提交给有界线程池 `reply_workers`（默认 3）+ `reply_queue_size`（默认 12，`BoundedSemaphore` 回压，不无界堆积）。`bot.py` 的回复账本上下文 `_REPLY_CTX` 与反馈 ack 开关改为 `threading.local()`，避免并发串台；`min_reply_interval_seconds` 从「sleep 阻塞整个监听线程」改为带锁的「进入回答时刻」限流。收益：N 人等待从 sum 降到 max；代价是同群回复可能乱序（每条都带提问人 @），并发数需设小以免同时打满模型链触发冷却。改 `reply_workers` / `reply_queue_size` 需重启 group 服务生效。日志关键字 `reply queue full`、`dispatch submit failed`。
- 槽位按语义填充、不再逐场景打补丁（owner 2026-12-15）：`@biubiubiu 艾特叶智强并夸一下他` 只 @ 不说话。日志证实**走了 LLM**（`type=at, conf=0.92, route_source=llm_capability`），但路由层把 `message` 描述成「取『说/告诉/转告』后面的原话」，模型遇到生成式请求（夸一下）就按字面填空，执行层只能走纯 @。**不再新增 `compose` 之类槽位**，改为通用规则：`CapabilityRouter.build_messages()` 的 system prompt 增加「槽位按语义填充、不做触发词匹配；举例只是帮助理解，换说法只要语义该填就必须填」与「内容类槽位由模型直接产出最终内容：原话原样保留，生成/创作类直接写出要发的话，不要填空、不要留到执行层再生成」；同时把 `at.message`、`jenkins.notify_message`、`branch_merge.notify_message` 三个内容槽位从触发词式改为语义式，`at` 示例补生成式用法，bot.py 旧链路的 at 规则行同步。**审计了全部 22 个能力**：其余槽位要么是格式/枚举约束（`command.command`、`game.game_kind`、`jenkins.action`），要么本来就是语义描述（`roast.topic`、`text2image.prompt`、`websearch.keyword` 等），无同类缺口。真实模型复测：`艾特叶智强并夸一下他` → `message=「叶智强，你做事又靠谱又高效…」`；`@一下陈潘` → `message=''`；`艾特陈潘说你好棒！` → 原样；`触发 dev 构建，完成后通知张三说句辛苦了` → `notify_message='辛苦了'`。回归 `test_at_carry_message.py` 覆盖全局规则、生成式槽位保留与三类语义化描述，全量 40/40 PASS。
- @ 指定人带话（owner 2026-12-15）：事故 `@biu++ 艾特陈潘说可以没用，别人有的我也必须要有。` 只回「@发起人 已帮你@：@陈潘」，把要说的话丢了，还重复 @ 刚 @ 过机器人的发起人。根因：`at` 意图只有 `at_names` 槽位、没有「要说的话」，执行分支固定发「已帮你@」模板且 `at_user_ids=目标+发起人`。修复：意图提示词与 `CAPABILITY_SPECS.at` 新增 `message` 槽位（按语义产出内容：原话转达原样保留、生成式请求由模型直接写出，见下条；纯 @ 时留空）；新增 `extract_at_message()`（LLM 槽位优先，fallback 正则必须有引导动词，避免把「帮忙@李四和王五」误判成带话）；主分支与引用动作分支带话时只发「@目标 原话」、`at_user_ids` 只含目标人，**不再 @ 发起人**、不发「已帮你@」模板；纯 @ 请求（`@一下陈潘`）也改为直接发 `@陈潘`，同样不回模板、不 @ 发起人；只有权限拒绝 / 没找到人这类错误提示仍 @ 发起人。回归 `test_at_carry_message.py` 覆盖真实事故原句、fallback、端到端文案与 @ 列表、纯 @ 直接化、引用动作分支、没找到人与权限拒绝、路由归一化与提示词；全量 40/40 PASS。日志关键字 `@'ed N people with message for ...`。
- 群聊游戏模式（owner 2026-12-15，同日按评审意见重构为机器人当裁判）：此前**完全没有**游戏能力——`CAPABILITY_SPECS` 无 `game`、全项目只有 `_logic_puzzle_answer()`（真假话排序题穷举）和按 sender 的短时对话记忆，都不是有状态多轮会话。新增独立模块 `game_mode.py`，支持成语接龙 / 猜数字 / 脑筋急转弯抢答。**机器人全权当裁判**：猜数字由机器人 `random.randint(1,100)` 出题并判大小、**答案绝不公开**（不再接受群消息里指定答案，命令里带数字会被静默丢弃）；成语接龙由机器人判合规/犯规、点名宣布「接龙失败」并在超时或满轮时宣布获胜者（本局说过的词只提示换一个、不算犯规，见下条）；脑筋急转弯用内置 `RIDDLE_BANK` 出题，`_judge_riddle()` 按标准答案关键词判对错（零 LLM 调用、零延迟），答对才揭晓答案、计分并自动出下一题，共 `riddle_rounds`（默认 5）题。移除 `/游戏 对了|不对` 人工裁判命令。开局发 `RULES` 里的**完整规则**（目标/参与方式/判定标准/胜负计分/超时/退出），`/游戏 帮助` 与 `/帮助 游戏` 同源。**防重复开局**：`start_game()` 先查 `active(cid)`，同玩法或不同玩法的活跃游戏都拒绝覆盖并提示先收摊。**「玩游戏时是否屏蔽其它提问」的结论：不做全群屏蔽，改为形态闸门 + @ 保护 + 软隔离**——① 只有当前群有活跃游戏且消息符合玩法输入形态（1~100 数字 / 四字成语 / 非 @ 抢答短发言）才进状态机，其余 fall through 回原链路；② @ 机器人默认视为向机器人提问；③ `/游戏 结束`、`不玩了`、`idle_timeout_seconds`（默认 600s）超时收摊，`take_expired()` + `_expiry_notice()` 在有人发言时宣布结果。状态按 `conversation_id` 隔离存 `game_state.json`，`RLock` + `atomic_write_json`；`status_text()` 显示轮次、剩余时间、参与人数与积分榜。命令 `/游戏 成语接龙 [首词]`、`/游戏 猜数字`、`/游戏 脑筋急转弯`、`/游戏 状态`、`/游戏 帮助`、`/游戏 结束`（不要求 @）；大白话开局走 `game` 能力（`game_kind` 含 `rules` / `game_args` 槽位）；游戏内输入由 `group_services._dispatch_inner` 的 0.3 号入口 `handle_game_message()` 统一拦截。日志关键字 `game start/turn/end/expired/expire notice`。已知边界：成语按内置成语词典校验真假、不查释义/出处（同字或同音字都算，见下条）；脑筋急转弯为内置题库 + 关键词宽松匹配（不调 LLM，判定可控）；机器人不代发红包、不代做认错，只宣布由谁执行。
- 成语接龙放宽为同音字接龙（owner 2026-12-15）：用户要求「放宽一点，允许同音字接龙，词库按这个改」。`idioms.txt` 从「每行一个成语」改为「**成语<TAB>拼音**」，拼音是 4 个无声调音节（由 chinese-xinhua 的 `pinyin` 字段归一化：去声调符号/数字声调、`ü`→`v`），29502 条里 29497 条带有效拼音，5 条音节数异常的行保留词但不带拼音、退化为仅同字。`_load_idiom_dict()` 返回 `(words, pinyin_map)`，构建 `_IDIOM_PINYIN`、`_IDIOM_BY_FIRST`（首字）与 `_IDIOM_BY_FIRST_PY`（首音节）；新增 `_idiom_first_pinyin()` / `_idiom_last_pinyin()` / `_state_last_pinyin()`（末字读音从本局最后一个成语的拼音取，兼容未存读音的旧状态，也避免多音字误判）。`_on_idiom()` 首字判定改为「同字 OR 首音节 == 末音节（不计声调）」，`_idiom_can_continue(ch, py)` 同时查同字与同音索引：**严格同字下 3183 条成语末字无后续，同音放宽后只剩 40 条**（多为数据噪声），「睛」这类字不再卡死。规则、提示、`status_text` 文案全部带「或同音字」，犯规提示附读音（如「要用「人」或同音字（读 ren）开头」）。回归测试覆盖 `一心一意 → 一鸣惊人`（意 yi → 一 yi，不同字同音）接上、非同音仍犯规、拼音映射与索引、同音规则下真实死局「七拼八凑」收摊。
- 成语接龙内置词典校验 + @ 其它机器人保护（owner 2026-12-15）：原 `_IDIOM_RE` 只校验「四个汉字」，任意四字词语（如「发发发发」）都算接上，规则里甚至写着「成语真实性由群友监督」。现新增 `idioms.txt`（**29502 条**，提取自开源 `pwxcoo/chinese-xinhua` 成语数据的 `word` 字段，只保留四字纯汉字条目，最初每行一词；后续同音放宽时改为「成语<TAB>拼音」，见上条），模块加载时与 `_FALLBACK_IDIOMS`（30 条常用词，合并后 29505 条）构成 `_IDIOM_VALID` 集合并建 `_IDIOM_BY_FIRST` 首字索引，`_is_real_idiom()` O(1) 判定、零 LLM 调用、可离线；词库文件缺失时兜底集合仍可用。开局首词、`wait_first` 起头、`answering` 接龙三处都校验；非成语与重复词同样只提示换一个、不算犯规、不改动状态。**死局兜底**：`_idiom_can_continue(ch)` 判断末字是否还有可接成语，开局首词末字无后续就提示换首词（示例从「画龙点睛」改为「一心一意」），接龙后末字无后续则宣布上一位获胜收摊，避免当时严格同字规则下「睛」这类字把游戏卡死（同音放宽后签名改为 `(ch, py)`，见上条）。`RULES["idiom"]`、`/游戏 帮助`、`command_help.py` 示例/note、`llm_capability_router.py` 的 `game_args` 与 `when_not_to_use` 同源更新。**@ 其它机器人/群友不算游戏输入**：`bot.log` 实测 `@智能小助手2 什么书买不到？`、`@小bug 你也猜一下`、`@Carter（邹京龙） 查了吧` 都被 riddle 形态闸门吞成抢答答案（`@智能小助手2` 并未登记在 `relay.bots`，配置别名表覆盖不全）。改为 `_mentions_other_target()` 的**通用 @ 形态排除**：`clean` 已由 `_strip_mentions()` 剥掉本机器人 token，只要还残留 `@` 就说明是「对某个具体对象说话」，在命令分支与形态闸门之前排除，交回原链路做 relay / 正常问答；刻意不猜机器人名。已 @ 本机器人时检查剥离后的文本，保持「@ 我发纯四字成语也算接龙」。覆盖猜数字、成语接龙、抢答与 `/游戏` 命令。回归测试 `test_game_mode.py` 覆盖词典规模、真假成语、非成语不改状态、开局/起头/死局、三类玩法的 @ 其它机器人排除、@ 本机器人仍生效。
- 成语接龙重复词改为「提示换一个」（owner 2026-12-15）：原 `_on_idiom()` 把 `word in used` 与首字不对同列为「接龙失败」，点名要求发红包/认错一句，等于一次口误就惩罚。现重复词只回「🔁 这一局已经说过啦，换一个「X」开头的四字成语～（不算犯规，继续接，不用发红包）」，**不改动** `last_char` / `used` / `turn` / `last_player` / `players`，不刷新 TTL，本局继续；首字不对仍判犯规。`RULES["idiom"]` 判定行与 `/游戏 帮助`、`/帮助 游戏`、`command_help` note 同源更新，回归测试 `test_game_mode.py` 覆盖文案、不判犯规、状态不变、可继续接龙。
- 谜语库去重优化（owner 2026-12-15）：原实现每次开局固定 `idx=0`、答对后 `(idx+1) % len(RIDDLE_BANK)` 顺序循环，8 题题库第二局必然重复。`RIDDLE_BANK` 扩到 **52 题**（每题带稳定 `id` / `q` / `a` / `accept`），新增 `_pick_riddle(cid, exclude)` 从「未被近期抽过」的题里 `random.choice`，按 `conversation_id` 把最近出过的 id 持久化到 `game_riddle_seen.json`（上限 `riddle_seen_limit`，默认 24 ≈ 4~5 局），本局另用 `riddle_used` 双重排除；题库接近耗尽时回收 seen 最旧的一半，保证长跑群不会无题可出。状态里只存 `riddle_id` 和题面，**标准答案仍只在题库里、判对后由 `_riddle_entry_by_id()` 查回揭晓**，不写进 `game_state.json`；旧 id 失效时安全换题不卡局。规则文本与 `/游戏 帮助` 同步说明「不重题」。日志关键字 `game riddle pick ... id=... seen=... pool=...`。回归测试 `test_game_mode.py` 覆盖题库规模/字段、随机性、本局与连续 4 局不重题、seen 落盘与重启恢复、按群隔离、耗尽回收、陈旧 id 降级。
- 重复 @ 发起人修复（owner 2026-12-15，方案 A+B）：chat RAG 会把机器人自己带 `@发起人` 前缀的历史回复注入提示词，模型模仿该格式后 `f"{mention} {answer}"` 出现两次 @。**A**：`send_webhook()` / `send_webhook_markdown()` 入口统一调 `_strip_dup_requester_at()`，仅当开头连续两个 @ 都指向本次提问人（比对 `at_user_ids[0]` 与 thread-local `_reply_ctx()["sender"]`）时剥掉第二个；合法的 `@其它机器人`（bot_calls / at / roast / 原话转发）原样保留，一处收口覆盖约 20 处拼接点，反馈账本记的也是去重后文本。**B**：`ask_llm()` 提示词补「也不要以 @任何人 开头，@ 提问人由发送层统一加」；`_chat_rag_context()` 两处样本行构造改用 `_clean_rag_sample()`，只清洗 `_is_bot_name(sender)` 为真的机器人回复里钉钉渲染的 `@显示名（姓名）` 前缀（最多 2 个），人类手打的 @ 保留。回归测试 `test_leading_at_dedup.py`。
- LLM 回答截断防护与并发能力同步（owner 2026-12-14，方案 A+B+C）：`_llm_once()` 现在读 `finish_reason` / `usage`，`finish_reason=length` 抛 `LLMOutputTruncated`，`llm_request()` 只降级下一模型、不冷却该模型（`llm.truncated_cooldown_seconds=0`，因为模型没坏，只是这次预算不够）；`llm.max_tokens` 900→1400（reasoning 模型的隐藏思考 token 计入预算，实测 42~74）。`_chat_answer_needs_retry()` 新增保守半句结尾判定（1~4 汉字或中文标点收尾，613 条历史回答仅 3 条命中），命中即 `_chat_answer_retry()` 用强模型重答一次，重答指令明确「不要续写半句」。chat 两处系统提示词由 `_reply_concurrency_rule()` 动态注入当前并发现状（worker 数 / 队列上限 / 可能乱序但不漏答），避免模型再用「排队处理」的旧知识作答。日志关键字 `llm usage ... finish=length`、`output truncated, trying next model`、`chat quality retry improved answer`。已知代价：以「好的」「可以」这类无标点短答收尾会被判为疑似截断，多一次强模型重答（历史误判率约 0.5%）。
- 网页总结前置入口收敛（owner 2026-12-14）：`handle_webpage_summary()` 是意图分类前的确定性入口；`_webpage_query_from_text()` 遇到内部能力语义（画风/发言/报表/手册/群里/今天/日程…）直接返回空，交回 LLM 能力路由，避免「总结叶智强的聊天画风」被当成无 URL 网页请求。无 URL 的搜索结果再用 `_webpage_result_relevance()` 按 title/snippet 与 query 的重叠度过滤重排（`_WEBPAGE_MIN_RELEVANCE`，站点名后缀不计入），只抓相关结果；全不相关时回「没找到对应网址」。日志关键字 `webpage search relevance filtered`。
- 群消息样本不跨群（owner 2026-12-14）：`query_messages()` 默认 `scope=current_group`，给 dws `chat +search-msg` 加 `--group <当前会话 cid>`；`_chat_rag_context()` 的关键词检索与指代兜底两条路径也显式带上 `scope` / `conversation_id`，与默认收敛互为双保险。只有画风取样 `collect_style_samples()` 显式传 `all` / `other_groups` / `p2p` 才跨源，不受影响。日志关键字 `query_messages scoped cid=...`；只读缓存 key 含完整 args，不同群互不串。
- 响应速度相关：`query.style_parallel_cross`（默认 true）让跨群/私聊取样并行执行（原串行会叠加多次 dws 重试）；`query.dws_query_cache_seconds`（默认 45）缓存只读查询成功结果、`query.dws_fail_cache_seconds`（默认 20）在失败后短窗熔断跳过重试。缓存只作用于 `chat +search-msg` 等只读子命令，发消息/转发/事件流不缓存。
- 回答生成链：`llm.strong_chain` 按实测可用性/延迟排序（xiaomi → gemma → liquid → deepseek-chat），已移除持续报错的 `deepseek/deepseek-v4.1-flash`。`llm.intent_model.model_chain` 是意图分析专用链，失败后回退 `llm.model_chain`。`llm.fail_cooldown_threshold`（默认 1）表示模型失败 1 次即进入冷却：鉴权/空输出按 `model_cooldown_seconds`，限流按 `rate_limit_cooldown_seconds`，网络抖动按 `transient_cooldown_seconds`。
- `intent_context.lazy_context`（默认 true）与 `context_on_demand`：自包含请求不再拉取群聊上下文；只有代词、省略或引用出现时才拉上下文并做指代消解，消解结果作为路由输入。设 `lazy_context=false` 可恢复旧的「先拉上下文」行为做 A/B 对照。
- `intent_context.confidence_threshold_chat`（默认 0.35）：普通聊天单独用更低的置信度门控，Dify 对短句闲聊常给 0.4，直接回答比反问体验更好；执行类意图继续使用 `confidence_threshold`（默认 0.5）。
- 意图分析提速 P0：`intent_context.context_on_demand=true` 时，只有出现代词、省略或引用才拉群消息并跑指代消解；`dify.classify_timeout_seconds=8`、`classify_slow_seconds=5` 让慢调用也计入熔断；`classify_prompt_mode=compact` 只发请求正文（提示词留在 Dify 应用）；`intent_context.classify_cache_seconds=300` 缓存归一化后的分类结果。`INTENT_LOG.intent_stage_ms` 记录每阶段耗时。
- 意图分析提速 P1（现作为路由兜底保留）：`llm.reference_model.model_chain` 让指代消解优先走快模型；`intent_engine` 的 `websearch`、`chat`、`query` 预分类规则只在 LLM 路由不可用时使用，避免兜底链路每条都等 Dify。

### cron 定时任务（2026-12-16）

按 cron 表达式到点发消息到指定群/人，作为 `unified_workers` 的一个线程运行，与群聊/私聊解耦。

- **开启**：`config.json` 里 `unified_workers.scheduler.enabled=true`，重启 worker。
- **定义任务**：编辑 `scheduler_jobs.json`，每项字段：
  - `id` 唯一标识；`enabled` 是否启用；`cron` 标准 5 段（分 时 日 月 周，如 `0 9 * * 1-5` 工作日 9 点）
  - `target_kind`：`group` 群 / `person` 人；`target` 群名或姓名（按名称精确/唯一匹配）
  - `message` 发送内容（markdown）；`at_user_ids` 可选 @ 的人 id 数组
- **发送方式**：走 dws `chat +messages-send --as user`，按群名/姓名定位，可发任意群或个人。
- **漏跑策略**：进程重启或错过触发点超过 `grace_seconds`（默认 300s）的任务算漏跑、直接跳过，**不补发**，避免重启后消息轰炸。
- **热加载**：改 `scheduler_jobs.json` 后自动重载（按文件 mtime），无需重启 worker；改配置开关需重启。
- **状态**：每个任务上次触发的 cron 网格时间存 `scheduler_state.json`，据此算下次触发，不重复发。
- **依赖**：`croniter`（`pip install croniter`，已加入环境）。
- **验证**：`test_scheduler.py` 13 项 ALL PASS（cron 解析、首次锚定、到点触发、网格推进、漏跑跳过、非法表达式）。
- **对话式创建**（`/定时`）：私聊 owner 与群聊 @机器人（仅管理员）都能用自然语言建任务，无需手改 JSON。
  - `/定时 每天9点 提醒发日报` → LLM 抽出 cron/内容/目标（群聊默认当前群，私聊需写明），经 `croniter.is_valid()` 校验后原子写入；相同任务自动去重。
  - `/定时 列表｜删除 <ID>｜下次 <ID>｜帮助` → 管理已有任务。
  - 时间含糊或未指定目标时拒绝创建、回用法提示；建好自动热加载，无需重启 worker。
  - 入口：`direct_reply.py` / `group_services.py` 各一个薄 handler，复用 `dreq` 的权限与命令模式；`command_help.py` 已登记 `/定时`。
  - 验证：`test_schedule_command.py` 27 项 ALL PASS（cron 校验、CRUD、去重、NLP 解析、权限、命令路由）；真实 LLM 三种时间表达解析正确。
  - **纯口语化建任务**（无 `/定时` 前缀）：群聊里直接说「每天9点提醒大家发日报」，`llm_capability_router.py` 的 `command` 能力转成 `/定时 每天9点提醒大家发日报`，再由 `group_services._handle_nl_command()` 路由到既有 handler；管理员权限与去重照旧。
  - **防误触**：口语化转出的建任务先回「待确认」预览，回复 `/定时 确认` 才写入，`/定时 取消` 放弃（5 分钟有效）；显式 `/定时 ...` 仍立即创建，行为不变。

示例任务（默认关闭）：

```json
{ "id": "daily_report", "enabled": true, "cron": "0 9 * * 1-5",
  "target_kind": "group", "target": "研发群", "message": "早上好，该发日报了～" }
```

### 定时任务的动态内容生成（2026-12-16 20:10）

把「创建时固化的静态文案」升级为「触发时生成」：job 增加可选 `generator`，`scheduler.py` 的 daemon 到点调用 `content_generator.py` 产出 markdown 文本，再走原来的 `+messages-send --markdown -` 发送。

- **生成器类型**：
  - 无 `generator` / `type=text`：静态 `message`，行为完全向后兼容。
  - `type=websearch`：联网检索 + 整理（天气/新闻/行业动态），复用 `bot.websearch_answer()`；可用 `keyword`、`prompt`、`answer_mode`、`extra_rules`。
  - `type=llm`：调用 LLM 做咨询/总结/文案生成，复用 `bot.llm_request()`；可用 `prompt`、`system`、`max_tokens`、`temperature`。
  - `type=image`：搜图后拼成 markdown 图片，复用 `bot.search_images()`；`source=generate` 时走 `bot.generate_image()` 文生图。
  - `type=text2image`：`type=image` + `source=generate` 的别名。
- **口语化建动态任务**：`/定时 每天9点 整理今天的科技新闻简报`，`PARSE_SYSTEM` 让 LLM 抽出 cron 并把口语需求**优化成清晰 prompt** 写入 `generator`；`message` 退化为一句简短说明。动态任务缺 prompt 会拒绝创建。
- **隔离与降级**：`content_generator.py` 惰性 import `bot`（只在真正生成时），worker 进程仍与群聊/私聊解耦；生成放在独立线程，`generator_timeout_seconds`（默认 90s）超时即放弃；`generator.fallback` 提供兜底文案，无兜底则跳过本次发送（仍写 state，避免重试风暴）；生成异常只记 WARN，不打断 worker。
- **去重**：`add_job()` 的 key 从 `(target_kind,target,cron,message)` 扩为再加 `generator` 归一化 JSON，改 prompt 视为新任务。
- **@ 身份修复（重要）**：`--as user` 下 dws 只接受 `--at-open-dingtalk-ids`，旧 `send_message()` 用 `--at-user-ids`（bot/webhook 专用）会被 dws 直接拒绝、整条任务发送失败。现改为：
  - 新字段 `at_open_dingtalk_ids`（推荐，直接用通讯录里的 openDingTalkId）
  - 兼容旧 `at_user_ids`：按**人名**走 `dws contact user search --query` 解析成 openDingTalkId，解析不到只 WARN 并丢弃该项，不再连累整条发送
  - 新增 `at_all: true` → `--at-all`
- **配置**：`unified_workers.scheduler.generator_timeout_seconds`（默认 90）；`scheduler_jobs.json` 里新增 `example_news_digest` 示例（默认关闭）。
- **验证**：`test_scheduler_dynamic.py` 27 项 ALL PASS（生成器分派、归一化/去重、@ flag、legacy 解析、NL 优化提示词、daemon 生成/兜底/跳过）；`test_scheduler.py` 13、`test_schedule_command.py` 27、`test_command_help.py` 全 PASS。

### 定时任务批量创建与联动（2026-12-16 20:35）

一次 `/定时` 可建多条任务，并支持相对延迟与「后一条引用前一条生成内容」。

- **多任务解析**：`PARSE_SYSTEM` 新增 `jobs` 数组；`parse_nl_jobs()` 返回列表，`parse_nl_job()` 保留为单任务兼容包装。每条可带 `offset_minutes`（相对第 1 条 cron 的分钟偏移）与 `follow_ref`（1-based，引用同批次第几条）。
- **偏移换算**：`shift_cron_minutes()` / `_shift_minute_field()` 只平移分钟段、保留其余 4 段，并用 `croniter.is_valid()` 校验；`*/10 * * * *` +2 → `2-59/10 * * * *`，触发点正好每题后 2 分钟。由 `resolve_batch()` 统一算 cron，不让 LLM 直接写偏移表达式。
- **批次落库**：`resolve_batch()` 先给每条分配稳定 `id`（`job_<秒>_<序号>`），再解析 `follow_ref` → `generator.follow_job`，并把引用条目的 generator 转成 `followup`。`/定时 确认` 一次批量 `add_job()`，逐条回报创建/去重。
- **跨任务联动**：daemon 生成成功后 `record_content(jid, text)` 写入 `scheduler_content.json`（按 job id，上限 100 条，超限淘汰最旧）；触发 `followup` 任务前把被引用任务的内容注入 `generator.follow_text`，`content_generator._gen_followup()` 把它拼进 LLM 提示词。`remove_job()` 会同步清理内容。
- **示例**：`/定时 每隔10分钟发一道十万个为什么，延迟2分钟告诉我们答案` → 两条任务：出题 `*/10 * * * *`（llm 生成器），答案 `2-59/10 * * * *`（followup，引用第 1 条刚生成的问题）。
- **边界**：仍需管理员、明确时间、确定目标；`follow_ref` 只能引用同批次更早的任务；无引用内容时 followup 报错并走 `fallback`/跳过（仍写 state 防重试风暴）；`scheduler.enabled=true` 后任务才会真正触发。
- **验证**：`test_scheduler_batch.py` 31 项 ALL PASS（偏移换算与触发点、多任务解析、批次 id/引用、一次确认建多条、内容存储与清理、followup 生成器、daemon 注入与记录）。

### NL command 的 UnboundLocalError 修复 + 艾特解析（2026-12-16 20:40）
- 现象：`@biu++ 每隔2分钟艾特并调戏一下美女小秘书` 经 command 能力转成 `/定时 ...` 后回「这个问题处理时出错了（UnboundLocalError）」。
- 根因：`_process_event_impl` 里的嵌套函数 `_dispatch_one` 读取外层闭包变量 `event`；为打 `_nl_command` 标记时写成 `event = dict(event or {})`，赋值让 `event` 变成 `_dispatch_one` 的局部变量，RHS 及后续读取全部触发 `UnboundLocalError: cannot access local variable 'event'`。
- 修法：改用独立局部变量 `cmd_event = dict(event or {})`，只把 `cmd_event` 传给 handler，`try/finally` 里 `cmd_event.pop("_nl_command", None)`；外层 `event` 保持只读闭包变量、不被污染。
- 顺带修复口语里的「艾特」：`PARSE_SYSTEM` 新增 `at_names`，`_normalize_job_dict()` 转成 `at_user_ids`（发送时由 `resolve_at_open_ids()` 按人名解析成 openDingTalkId）；规则明确「@某人」时 `target` 仍是群名、不要退化成 `target_kind=person` 私发。真实 LLM 复测已输出 `target=研发群 / at_user_ids=['小秘书'] / generator.llm`。
- 回归：`test_nl_command_event_scope.py` 8 项（静态检查 `_dispatch_one` 内无 `event` 赋值 + 功能跑完整 `_process_event_impl` 链路无异常、handler 拿到 `_nl_command`、原 event 不被改）；`test_scheduler_batch.py` 33 项含 at_names 两条。

### 新增一个能力（不写关键词/正则）

正常请求由 LLM 能力路由选择分支。新增功能时，在 `llm_capability_router.py` 的 `CAPABILITY_SPECS` 里加一条自然语言能力声明，再在 `bot.py::_process_event_impl()` 里按 `intent["type"]` 接执行分支即可：

```python
{
    "type": "my_intent",
    "description": "用一句话说明这个能力能做什么",
    "when_to_use": ["用户想完成什么", "什么上下文适合用它"],
    "when_not_to_use": ["哪些情况不能选它", "与相邻能力的边界"],
    "slots": {
        "keyword": {"type": "string", "description": "要处理的核心对象"}
    },
    "examples": ["一个用户可能怎么说"],
    "counterexamples": ["一个容易被误抢的说法应该走哪个能力"],
}
```

不需要维护关键词表、veto 正则或优先级；本地回归测试用「提示词里没有的说法」验证同义改写仍能被模型选中（测试文件仅在本机保留，不入库）。`intent_engine.py` 的 `register_custom` 只用于应急兜底能力，不再作为正常分支的首选配置方式。

### 槽位声明必须与执行层对齐

能力路由的 `_normalise()` 只保留 `slots` 里声明的字段，声明里没有的字段一律丢弃。因此执行层从 `intent` 读取的每个 LLM 信号字段，都必须在对应能力的 `slots` 里声明，否则模型即便语义上填对也会被过滤，只能把对象塞进相邻槽位。

曾出现两次这类漏槽位：

- `wants_at_all()` 支持 LLM 的 `at_all` 布尔信号，但 `at` 能力没声明，模型把「所有人/全体成员」塞进 `at_names`。
- `resolve_build_notify_targets()` 读 `notify_group`，但 `jenkins` / `branch_merge` 没声明，模型把「前端群/研发群」塞进 `notify_names`（人名数组）。

修复采用通用化而非逐场景补丁：补齐 `at.at_all`（boolean）、`jenkins.notify_group`、`branch_merge.notify_group` 三个声明；`_normalise()` 增加 boolean 归一化（对接 `wants_at_all` 的 `is True`）；在 `build_messages()` 已有的「内容类槽位」填充规则末尾补一句类型/对象归属约束（布尔填 true/false、整数填数字、数组只放该槽位语义的对象，人名数组不放群聊名或「所有人」这类全体指称）。

注意：该约束**不能新增为独立仲裁条目**。仲裁要求里多加一条会稀释「先看用户真正想完成什么」的优先级，实测会让「发张猫图」从稳定 `image` 漂到 `chat`（A/B：旧版 7/8 image，独立条目版本 1/8 image，收敛为填充规则补充句后 8/8 image）。`test_slot_declarations.py` 会断言系统提示词里仍只有一个仲裁块、且不含独立条目措辞。

`test_slot_declarations.py` 会扫描 `_dispatch_one` 读取的字段与 `CAPABILITY_SPECS` 声明求差集，防止再次出现「执行层要、spec 没声明」的漏槽位。

### ERP 文档查询：找不到文档时用 LLM 分析

群里问「某个组件 / ERP 功能怎么用」但仓库里查不到文档时，不再只回固定模板：

- 能力路由会把「怎么用」抽成纯技术词，导致使用文档模式根本不触发。现在 `erp_doc_search(keyword, question=...)` 用 `question`（原始问法）判断是否问用法，`keyword` 仍只用于搜索，疑问词不会进搜索。
- `usage_empty`（问用法但无使用文档）与「完全无命中且原始问法是用法类」两个分支调用 `erp_doc_llm_fallback()`，走 `STRONG_CHAIN` 生成**带「分析推测、非查证结果」标注**的回答：给出 Vue3+TS 项目里这类组件/功能的常见用法、易错点和仓库查证线索，禁止把编造的路径、props、函数签名写成项目事实。引用消息的动作分支同样处理。
- LLM 失败、空响应或 `gitlab.erp_doc_llm_fallback=false` 时回退到原来的「没找到」提示模板，绝不静默。
- 顺带修掉 `erp_doc_usage_candidates()` 的泛化标识符误命中：`vue`/`erp`/`api`/`hooks` 等进黑名单且要求长度 ≥ 4，避免「`DocPrintPreviewDialog.vue` 怎么用」命中无关的 `Vue对接文档.md` 全文。

`test_erp_doc_llm_fallback.py` 覆盖提示词标注、LLM 失败回退、配置开关、意图识别、两条分支接线与泛化词过滤。

### ERP 文档查询改版：命中后由 LLM 查阅，不返回路径

群里问「`VTable支持虚拟表格吗`」这类**组件/功能能力问题**时，旧版 `search` 模式只回文件名/代码匹配清单（路径 + 链接），用户要的是答案而不是路径：

- `erp_doc_search()` 的 `search` / `docs` 模式把命中项放进 `mode[2]`（`[{"path","frag"}]`）；`usage` 模式的「其他相关文档」也不再列路径，只给数量提示。
- 新增 `erp_doc_llm_lookup(question, kw, hits, kind)`：**只读 GET 最多 3 份文件/源码**（`.md` 优先，全文读失败时用搜索片段兜底），把真实内容交给 `STRONG_CHAIN` 的 LLM 做查证式回答。提示词要求直接给结论、不列文件路径、禁止编造、内容矛盾要指出、不以 @ 开头；输出 `**ERP 查证 · 已查阅仓库文件/源码 · 只读**`，尾注只说查阅份数。
- 主分发与引用动作分支都接入；LLM / 读文件失败或 `gitlab.erp_doc_llm_lookup=false` 时回退原清单模板，绝不静默。

`test_erp_doc_llm_lookup.py` 覆盖提示词约束、路径不泄漏、读取失败兜底、配置开关、`mode[2]` 接线与清单回退。

### ERP 文档查询统一为 LLM 分析总结 + 路由边界

- **全部走 LLM**：`usage` 模式不再返回整份文档全文（3 条刷屏），改为 `erp_doc_llm_lookup(..., kind="usage")` 只读查阅命中文档后针对问题做分析总结（usage 给 9000/18000 字上下文预算）；`read` 模式同样先走 LLM 查证，`erp_doc_analyze_md()` 的 .md 分支也 LLM 化（Dify → 本地强链 → 全文兜底），源码分析头不再带路径；完全无命中一律走 `erp_doc_llm_fallback()`（带「非查证结果」标注），不再有 `usage_like` 闸门。主分发与引用动作分支同步，LLM / 读文件失败才回退全文或原模板。
- **路由边界**：`query.when_not_to_use` 明确排除 ERP 前端项目（ctmy_erp_vue）的组件/hook/源码/使用文档；`erp_doc.when_to_use` / `examples` 覆盖「支持吗 / 用法 / XX文档 / 找一下erp项目文档」。只改 spec、不动仲裁条数（新增仲裁条会稀释能力选择优先级）。A/B 实测 3 条边界问法从 `query` 改到 `erp_doc`，其余 5 条不变。
- `test_erp_doc_all_llm.py` 覆盖 spec 边界、全分支接线与 LLM 失败兜底。

### ERP 文档查询：未找到文档时改从源码分析

「`DocPrintPreviewDialog.vue` 怎么用」这类问法，仓库里其实有组件源码和同目录的 `README.md` / `document-schema.ts`，但没有专门的 `.md` 使用文档。旧版 `usage` 只筛 `.md` 并按组件名走 `erp_doc_usage_candidates()`，够不着源码，于是短路成 `usage_empty`，LLM 只能给「非查证结果」的通用推测。

- `erp_doc_search()` 在 `usage` 没有命中文档时不再直接判「没找到」，而是继续检索：文件名含技术词的 blob 作为**源命中项**，加上其同目录下的 `.md` / `.vue` / `.ts` / `.d.ts` 作为辅助文件，返回 `("code", kw, hits)`；源命中项打上 `primary` 标记。连源码也没有才落到 `usage_empty` → `erp_doc_llm_fallback()`。
- `erp_doc_llm_lookup()` 支持 `kind="code"`：排序改为 `primary` 优先 → `.md` 次之 → 路径长度，查阅上限 4 份；`primary` 主源码单文件读到 20000 字（`defineExpose` / `open` 常在文件末尾），其它文件 6000 字、总证据 36000 字。回答头仍是 `**ERP 查证 · 已查阅仓库文件/源码 · 只读**`，不列路径。
- 主分发 `handle_erp_doc_query()` 与引用动作分支 `exec_quoted_action()` 都把 `lookup_hits` **前置到 `if res:` 之前**：`code` 模式没有清单文本，若仍走原顺序会被 `if res` 短路掉、拿不到 LLM 查阅机会。
- 端到端效果：该问法现在返回基于 test 分支真实源码的查证结果（`ref` 调 `open(rows)`、`v-bind="cfg"`、真实 props、`printed` 事件、内部打印/分页能力），不再是「非查证结果」推测。

`test_erp_doc_code_lookup.py` 覆盖 `code` mode 声明、`primary` 标记与排序、上下文预算、主源码读取上限、lookup 前置接线、同目录文件命中、LLM 查证非推测与无源码回退。

### ERP 仓库文档 vs 网上公开技术文档：路由边界

「`vue技术文档ref的用法`」问的是 Vue 官方 API，不是 ERP 仓库内容，但旧版会判成 `erp_doc`（实测 0.85~0.92），随后拿 `ref` 这种极泛的词去 ctmy_erp_vue 仓库里搜一堆无关文件；`Element Plus el-table 文档` 也在 `erp_doc` / `websearch` 之间摇摆。根因全在 `CAPABILITY_SPECS` 的描述：`erp_doc.when_to_use` 第二条「某个前端组件/hook/方法怎么用」没限定 ERP 项目自研，`when_not_to_use` 也没排除第三方框架文档，而 `websearch.when_to_use` 只写了通用知识/法规，抢不过「技术文档」「用法」字眼。

仍然**只改 spec、不动仲裁条数**（新增独立仲裁条会稀释「先看用户真正想完成什么」）：

- `erp_doc`：`description` 追加「仅限该项目仓库内的内容，不覆盖 Vue、Element Plus 等第三方框架/库的官方技术文档与 API」；`when_to_use` 前两条加「ERP 前端仓库（ctmy_erp_vue）」「该项目自研」；`when_not_to_use` 追加「Vue、Element Plus、TypeScript 等第三方框架/库的公开技术文档、官方 API 用法或通用技术知识 —— 这属于 websearch」。
- `websearch`：`description` / `when_to_use` 覆盖公开框架官方技术文档、API 用法与通用技术概念区别，`examples` 补 4 条；`chat.when_not_to_use` 同步写明这类问题属于 websearch（通用技术问答也走联网查证，不凭印象闲聊）。
- `query.when_not_to_use` 原有的「ERP 前端项目 → erp_doc」边界保持不变。

真实模型 A/B（`xiaomi/mimo-v2.6-flash-mopd`，12 条）：改后 `vue技术文档ref的用法`、`Vue 官方文档里 ref 怎么用`、`Element Plus el-table 文档`、`vue3 ref 和 reactive 的区别`、`虚拟 DOM 原理是什么` 全部 → `websearch`；4 条 ERP 基线仍 `erp_doc`；`查一下项目排期文档`→query、`发张猫图`→image、`研发部的负责人是谁`→personal_info 均无副作用。

`test_erp_doc_web_boundary.py` 覆盖 spec 边界措辞、examples、chat 排除、仲裁块数量不变，以及执行层数据源差异（`erp_doc` 走 GitLab 只读、`websearch` 走公网抓取）。

### websearch 能力加强：搜索内容结果质量

改版前真实端到端 `vue技术文档ref的用法` 暴露的问题：来源写成 `[Vue 2 中 ref 的使用指南_CSDN博客](https://blog.csdn.net/)（链接不确定，原文未给出完整 URL）`——**context 里压根没有把 URL 传给 LLM**，模型只能编造首页地址；搜索源（Baidu + Bing）靠 urllib + cookiejar，代理/SSL 抖动时整轮 30s 空结果；结果不排序、正文死取开头 1200 字、4 个网页串行抓取、无结果直接回「换个关键词」。

- **可用性**：新增 `_web_get_html()` 统一「urllib 优先 + curl 兜底」（复用 `web_fetch.curl_fallback`），搜索源与 `fetch_page_text` 同源；`search_web()` 两个引擎用线程池**并发**请求，一轮耗时取较慢者而非相加；结果少于 3 条时补一轮；搜索超时 8s。
- **结果质量**：`_search_result_score()` 纯本地按「核心词命中（标题加权）+ 官方文档域名 +6 + 聚合站/搜索页/广告 −5 + 摘要长度」排序，不增加任何网络请求。`_search_core_terms()` 抽中英文技术词并过滤「技术文档/怎么用/用法」等口语词。
- **百度跳转先解析再打分（2026-12-16）**：`_SEARCH_JUNK_RE` 去掉 `baidu.com/link?` 减分（用户反馈：跳转链接被扣分不合理，真实目标常是高质量官方文档）。改为 `search_web()` 在排序前用 `_resolve_result_urls()` 并发解析 `link?url=` 为真实 URL（最多 8 条、超时 8s、失败保留原链接），再按 `_canonical_result_url()` 去跟踪参数/尾斜杠规范化去重；这样权威域名 +6 能命中真实域名，来源链接也不会再是百度中转页。开关 `web_search.resolve_baidu_links` / `resolve_max_results` / `resolve_timeout_seconds`。
- **正文质量**：`ThreadPoolExecutor` 并发抓取前 4 份；`_focus_excerpt()` 优先截包含核心词的窗口（不再死取开头）；`_is_junk_page_text()` 识别百度中转页的混淆 JS（`window.onload=setTimeout` 等）并丢弃，避免污染上下文，此时只靠摘要作答。
- **回答质量**：context 每条都带 `链接: {真实URL}`；`link_rule` 要求「来源链接必须逐字复制 `链接:` 字段，严禁编造、截断成首页、改写域名或写『链接不确定』」，普通模式与竞彩模式共用。`_is_tech_lookup()` 识别技术文档/API/通用技术问法，给 1600 字正文窗口、500 字输出、示例代码与「查证/推断」区分、1100 tokens；其它场景保持 1200/300 字/700 tokens。菜单/店名防混淆条款压缩成一条通用「名字相近但不是同一对象」约束。
- **无结果兜底**：`_search_fallback_keyword()` 去掉口语疑问词并去重后二次检索（如 `vue技术文档ref的用法` → `vue ref`），受 `web_search.search_budget_seconds`（默认 35s）总闸门约束，避免网络抖动时越等越久。

- **查证失败兜底**：`websearch_llm_fallback()` 只对 `_is_tech_lookup()` 为真的公开技术问题生效，输出「**技术分析 · 联网查证失败（以下为分析推测，非查证结果）**」，给常见做法/易错点/示意代码/查证方向，严禁输出来源链接或编造版本号；天气、菜单、价格这类必须查证的问题仍回原提示。开关 `web_search.llm_fallback`。

`config.json` / `config.example.json` 新增 `web_search` 段：`quality_rank`、`resolve_baidu_links`、`resolve_max_results`、`resolve_timeout_seconds`、`fetch_workers`、`fetch_sources`、`max_results`、`tech_max_tokens`、`search_budget_seconds`、`llm_fallback`；竞彩模式仍强制至少 8 条结果 / 6 份来源 / 1800 tokens，不被配置削弱。

真实端到端对比：改版前 30.3s 且链接编造；改版后 14.7s，来源逐字复制真实链接，回答含 `ref()` 创建/读写、模板自动解包、Vue2 模板 ref 对比、完整示例代码与易错点。

`test_websearch_quality.py` 56 项 + `test_websearch_redirect.py` 12 项 ALL PASS：打分排序、curl 兜底、关键词窗口、垃圾正文过滤、context 真实链接、分层预算与提示词、并发抓取、清洗词二次检索与时间闸门、竞彩模式不回退、查证失败兜底、跳转解析后打分、规范化去重、去掉 link? 减分。

### websearch 底层改用 DeepSeek 工具 API（2026-12-17）

百度/Bing 抓取源在生产环境频繁返回空：`bot.search_web('今天 科技新闻 简报')` 0 结果、`websearch_answer()` 43.5s 返回空，定时任务的 `websearch` 生成器因此报「联网检索无结果 / 生成超时」。改为 DeepSeek 官方**网页搜索与抓取**工具 API（面向 Agent/RAG 的原始 JSON 接口，不是对话里的服务端联网工具）：

- `POST https://api.deepseek.com/v1/tools/search`：`query`(1~128 字符)、`count`(1~50)、`ori_question`、`localization`(字符串 IP)、`need_content`；返回 `results[]`，含 `title/url/snippet/summary/content/site_name/date/authority/rerank_score`（`rerank_score ≥ 1.5` 为优质结果）。
- `POST https://api.deepseek.com/v1/tools/fetch`：`{"url": ...}` → `{"title", "content"}`，正文为 Markdown，服务端代抓可绕过站点反爬。
- 鉴权与 DeepSeek API 同源 Bearer；**不硬编码密钥**，优先 `deepseek_tools.api_key`，留空回退 `llm.providers.deepseek.api_key`。计费按成功请求 $0.75/1000 次，空结果/失败不计费；服务端联网工具（对话内）不计费但需 `deepseek-flash`。

新增 `deepseek_tools.py` 封装配置热加载、字段映射、参数上限、Bearer、408/429/5xx 有限重试与日志。`bot.py` 保持原函数签名换内核：

- `search_web()` → `_ds_tools.search()` 优先，结果规范化去重后返回；保留 `_source=deepseek` 与 `rerank_score/authority/summary/content`。旧链路原样保留为 `_legacy_search_web()`，仅当 DS 失败/空结果且 `fallback_to_legacy=true` 时回退。
- `fetch_page_text()` → `_ds_tools.fetch()` 优先，失败/空正文回退 `_legacy_fetch_page_text()`（urllib→curl）。
- `websearch_answer()`：`need_content=true` 时 8/8 来源直接使用搜索内嵌正文，**不再逐条 Fetch**；抓不到正文时用 `summary`（600~800 字长摘要）补上下文；全部为 DS 结果且 `skip_local_rank=true` 时跳过本地关键词重排，保留服务端语义 rerank。
- 连带受益：`handle_webpage_summary()`（网页总结）、`content_generator._gen_websearch()`（定时任务动态内容）自动走新链路；`_resolve_search_url()` 百度中转解析在 DS 路径不再需要，仅为旧链路保留。

`config.json` / `config.example.json` 新增 `deepseek_tools` 段：`enabled`、`search_url`、`fetch_url`、`api_key`、`localization`、`need_content`、`timeout_seconds`、`max_retries`、`retry_backoff_seconds`、`fallback_to_legacy`、`skip_local_rank`。改完需重启 group/direct/workers 三个进程。

实测：`search_web` 1.3s 返回 6 条带正文结果，`fetch_page_text` 1.5s 返回 Markdown；端到端 `websearch_answer('今天 科技新闻 简报')` 检索段 2.6s（原 43.5s 空结果），生成含真实来源链接的科技简报。`test_deepseek_tools.py` 37 项 ALL PASS。

### 非组织内联网处理统一走 DeepSeek 服务端工具（2026-12-17）

与上节的原始 Search/Fetch API 并行，新增**服务端联网工具**通道：`llm.web_tools` / 顶层 `llm_web_tools` 配置（`enabled`、`model=deepseek:deepseek-flash`、`tools=[deepseek_web_search, deepseek_read_url]`、`timeout_seconds=75`、`max_tokens=1800`、`webpage_summary`、`websearch_answer`、`citation_limit`）。这些服务端工具本身不计费，只计模型 token。

- `_llm_once(..., web_tools=True, meta_out=None)`：仅 deepseek provider 注入 `tools`（OpenRouter 模型收到会 400）；用独立超时；注入当天日期锚点（模型记忆里的日期常过期）；`message.annotations`（url_citation）转成 `> 来源：[标题](URL)` 追加正文；`server_tool_calls`/`usage.server_tool_use` 写入 `meta_out`。不传官方互斥字段（web_search_options/response_format/logprobs/tool_choice）。`finish_reason=length` 但正文完整且有引用时接受，避免 reasoning 吃预算导致整段丢弃。
- `llm_request(..., web_tools=..., meta_out=...)` 透传两个参数。
- 新增 `deepseek_web_answer()`：按 tech/odds/general/webpage 组装系统提示词，一次调用完成「搜索→读链接→生成」，失败自动回退 `search_api` 链路。
- `websearch_answer()` 默认先走统一入口（本地生活推荐除外），失败回退 `/v1/tools/search + fetch`；`handle_webpage_summary()` 不再做 URL 抽取、`_webpage_result_relevance` 相关性过滤、逐页抓取与 Dify 总结，改为整条消息交给工具（仍保留 `_WEBPAGE_INTERNAL_INTENT_RE` 路由判断，避免「总结张三的聊天画风」被误当网页请求）。
- 自动受益：`message_query_web_fallback`、`build_person_answer_md` 的联网兜底、引用回复 websearch、定时任务 `content_generator` 都经 `websearch_answer`，无需分别改。

**现有功能体检结论**：`search_images()` 不能替换（官方 Search API 明确「暂不支持图片搜索」，图片搜索只在对话服务端工具里且需用户上传图片）；`describe_image()` 走 vision 模型、Dify/GitLab/Jenkins/ OA 等走内部系统，都不属于 DeepSeek 对外工具 API 的适用范围。可进一步优化的两个候选：`handle_webpage_summary()` 可用对话服务端工具 `deepseek_read_url`、`websearch_answer()` 可用 `deepseek_web_search` + `deepseek_read_url` 在 `deepseek-flash` 上一次完成（服务端工具免费、只计 token），但需改 `_llm_once()` 支持 `tools` 并接管 `annotations`/`server_tool_calls`，会失去当前「逐字复制链接」的强约束与多模型降级，暂留作后续方案。

### 功能子分支改由意图槽位驱动（两阶段一起做）

「`@biu++ 总结一下今天群里的聊天内容`」被降级到公网搜索后暴露的架构问题：主分支已由 LLM 能力路由的 `intent["type"]` 决定，但**主分支内部的子分支仍靠正则命中原文**（`_summarizing`、`_is_tech_lookup`、`_is_odds_prediction`、菜单配图正则、`is_multi_question`、`_chat_rag_days` 等），等于同一个意图被切成两次判断、两套标准，换一种说法就误判。沿用既有成功模式（`query.kind`、`jenkins.action`、`game.game_kind`、`at.at_all`），把这些子决策显式化为槽位，由 LLM 在选能力时一并产出。

- **新增 6 个槽位（22 能力 / 56 槽位，仲裁块仍只有 1 个）**：
  - `query.response_mode`（enum `summary`/`list`）：归纳群聊要点 vs 查原始发言；描述里带「查一下上周群里关于合同的讨论是 list」这类反例。
  - `websearch.answer_mode`（enum `tech`/`general`/`odds`）：替代 `_is_tech_lookup` + `_is_odds_prediction`，决定上下文预算、提示词与 700/1100/1800 tokens。
  - `websearch.attach_images`（boolean）：替代 `菜单|价目|菜品|图片...` 正则决定是否配图。
  - `chat.multi_question`、`websearch.multi_question`（boolean）：替代 `is_multi_question` 决定是否注入多问规则。
  - `chat.rag_days`（integer）：RAG 检索窗口，模型填 0 时由时间词正则兜底。
- **执行层**：新增 `_slot(intent, key, fallback=None)`，返回 `(value, source)`；`_dispatch_one` 的总结/配图/多问/chat 兜底、`websearch_answer(..., answer_mode=...)`、`ask_llm*`(透传 `intent`)、`_chat_rag_context(days=...)`、`message_query_web_fallback()` 全部**槽位优先**。`response_mode=summary` 直接跳过公网兜底（内部数据专属，公网无解），不再靠关键词猜。日志带 `src=slot|fallback`，便于观测填充率。
- **正则保留为二道防线**：槽位缺失、开关关闭、或走 `fallback_to_local` 本地应急兜底链路（没有 LLM 槽位）时自动回退原正则判定，保证不中断服务；B 类安全/形态护栏（禁搜人、@全体、游戏输入形态、附件识别、引用消息）与 C 类纯文本处理（HTML 剥离、错误码分类、时间词值解析）一律不动。
- **归一化**：`_normalise()` 的「字段语义修正」区只收敛「填了但非法」的 enum 值（`SUMMARY`→`summary`、乱填→`list`/`general`），**槽位缺失时保持留空**，否则二道防线永远不会被触发；多意图 `intents` 数组逐元素归一化自动生效。
- **开关**：`llm_capability_router.slot_branches`（默认 true，可热重载关闭一键回退正则分支）。

验收：30 条真实模型 A/B 探针 **主分支 30/30 零漂移**（22 能力抽样 + 换说法边界问法），槽位填充全对，此前误判的「查一下上周群里关于合同的讨论」由 `summary` 纠正为 `list`；`test_intent_slots_drive_branches.py` 53 项 ALL PASS（槽位声明、enum 收敛、槽位优先/开关回退、执行层接线、正则二道防线仍在、行为验证 general 槽位覆盖技术词正则）。

### 多供应商 LLM 端点（DeepSeek 官方）

背景：OpenRouter Key 总额度耗尽（`Key limit exceeded (total limit)`，`$3.00 of $3.00 used; does not reset`），链上 4 个模型全部 403；唯一可用的 `:free` 模型是 reasoning 模型，路由器 1200 / 总结 800 的预算被思考吃光，`finish_reason=length` → 截断降级 → `all LLM models failed` → 群里回「处理时出错了（RuntimeError）」。

- **语法**：模型名支持 `provider:model` 前缀，如 `deepseek:deepseek-chat`。`_llm_endpoint(model)` 解析后返回 `(url, api_key, upstream_model, provider)`；**不带前缀的名字完全走原 `llm.url` / `llm.api_key`，旧配置零迁移**。含冒号的免费模型名（如 `baidu/ernie-5.5-flash-preview:free`）不会误判为前缀。未知前缀自动回退默认端点。
- **配置**：`llm.providers` 下声明 `openrouter`（只写 url，key 复用顶层 `llm.api_key`）与 `deepseek`（独立 url + api_key + models）。`_llm_once()` 与 `describe_image()` 两处直连（正常循环 + 全冷却强制兜底）统一走供应商解析，视觉链保持原样。
- **链路优先级**：`model_chain`、`strong_chain`、`intent_model`、`reference_model`、`router_model` 五条链均为「**OpenRouter 高质量免费模型 → DeepSeek 官方**」：首选 `nvidia/nemotron-3-ultra-550b-a55b:free`（550B MoE，复杂路由任务 reasoning 仅 112~152 tokens / 8~11s，不截断），次选 `deepseek:deepseek-chat`（官方，非 reasoning，1~2s）。`vision.model_chain` 不动。
  - 实测排除了其它免费候选：`gemma-4-31b/26b:free`、`z-ai/glm-5.3:free` 当前 429 限流；`nemotron-3.5-lightning:free`、`meta/muse-ember-1.1:free`、`~recursive/flint-latest:free`、`openrouter/free`、`liquid/lfm-3-1.7b:free` 在 1200 预算的路由任务下 reasoning 溢出（`finish_reason=length`），只会白等 6~38s 再降级 DeepSeek，故不放在 DeepSeek 之前。
  - `config.example.json` 同步但密钥留空。
- **顺带修复**：配置写的是 `summarize_max_tokens: 1200`，`bot.py:3377/7968` 却读 `summary_max_tokens`（默认 800），导致归纳预算 1200 从未生效，已改为读 `summarize_max_tokens`。
- **验证**：`test_llm_multi_provider.py` 20 项 ALL PASS（前缀解析、冒号模型名、未知前缀回退、五条链顺序、模板脱敏、键名漂移）。真实端到端复测：此前失败的「把今天群里聊的东西捋一捋，提炼下主要观点」→ `query` + `response_mode=summary src=slot`（2.5s）；此前被应急正则误判成 `style_summary` 的「足彩竞彩…比赛分析预测」→ `websearch` + `answer_mode=odds src=slot`（1.7s）。

### 第一人称部门指代：先解析再拆分（A 方案）

「`@biu++ 我的部门有哪些人`」LLM 正确判成 `personal_info`（`route_source=llm_capability`，conf=0.9），但槽位填 `person='我的部门'`，下游 `extract_person_list()` 用 `clean_person_name()` 去掉「的」变成「我 部门」再按空格拆成 `['我','部门']` 两个伪人名；`_VAGUE_PERSON_RE` 不含「我/我们」，组织查不到后落进 `personal_info.web_fallback`，搜到百度百科「我」「部门」词条，`sources=['web','web']`。

- **修复**：新增 `_MY_DEPT_RE`（匹配 `我的部门 / 我所在部门 / 我们部门 / 我们的部门 / 咱部门 / 咱的部门 / 本部门 / 所在公司` 及 `有哪些人 / 的人员 / 的同事 / 都有谁 / 的` 等后缀，但**不匹配**「我们部门的产品经理」「我们部门的负责人是谁」——这类留给既有职位过滤逻辑）。`我们/咱们` 后的「的」可选，避免 LLM 槽位常填的 `persons=['我们部门']` 与用户原话「我们的部门」两种形态漏判。`resolve_my_department(event)` 复用 `lookup_org_person(sender, "")` 取本人部门完整路径最末段（如 前端组），机器人发送者不解析。
- `extract_person_list()` 在拆分前优先整体解析这类指代，命中后直接返回 `[部门名]`；解析不到时保留原拆分兜底，不影响既有行为。解析成真实部门名后，`lookup_org_person()` 因 question 含「有哪些人」自动走 `lookup_org_dept()` → 部门成员查询，不再落公网。
- **验证**：`test_my_department_slot.py` 31 项 ALL PASS；真实组织端到端三种问法均 `extracted=['前端组']`、`src=org`、返回 4 名成员且零公网调用。全量 50/50 PASS。

### 回复内容质量优化：画风分支与通讯录（2026-12-16）

**画风分支（style_summary）**：
- 问题：主分支拿不到 person 时用正则从原文抓，`总结群里的画风` 被抓成 `person=群里` → 查不到、回垃圾答案；而写好的 `infer_eval_persons()` 只在引用分支用了。
- 修复：LLM 槽位优先；泛指词（`_STYLE_VAGUE_TARGET_RE`：群里/大家/各位/成员/群友…）视为「没指定人」，改走 `infer_eval_persons()` 挑最近活跃成员；活跃成员推断补机器人排除（`is_bot_sender` + `recall.bot_sender_names` + `*小助手/小秘书/机器人` 形态兜底），不再评价机器人画风；spec 补「总结群里的画风」泛指 examples。

**通讯录分支（personal_info）**：
- 问题：`前端组产品经理` 的旧解析把限定词取成「前端组产品」，过滤 0 人后落 none（明明有 13 位产品经理）；`前端组的产品经理` 因「的」被清洗成空格也拆不出；person 回答把部门完整路径一整串给、title 回答不含部门，部门—组—人员—岗位关系不清。
- 修复：入口规范化「的」；复合职位先查完整 title（产品经理），再拆「部门限定 + 职位根」并用 `org_users_depts()` 补全部门过滤；部门内有 0 人时如实说明「X 内没有职位为 Y 的人员」，不再静默换成部门全员清单；person 回答拆 `公司 / 中心 / 组 / 部门` 层级并标所属组别与上级部门；title 回答每行补真实部门。
- 验证：`test_style_summary_quality.py` 24 项、`test_org_answer_quality.py` 12 项 ALL PASS；真实组织数据下 13 位产品经理带部门展示、`前端组的产品经理` 正确回答「前端组没有产品经理」。

### websearch 样本条数与多问题覆盖（2026-12-16）

- **问题**：「化州市常住人口/支柱产业/橘红规模/前景」这类多问题，整串关键词把证据摊薄，原配置 `max_results=6 / fetch_sources=4` 实际只 4 条进上下文、正文摘录 1200 字、来源最多 2 条；页面抓取全失败时只剩摘要，回答出现「支柱产业不确定」「橘红产业」空标题。
- **改动**：
  - `web_search` 配置 `max_results` 6→10、`fetch_sources` 4→8、`fetch_workers` 4→6，一般模式正文摘录 1200→1800、general 字数上限 300→500（多问 700）、tokens 700→900（多问 1200）、来源 2→3 条。
  - `_multi_question_search_terms()` 按并列词拆子问、去修饰词（`化州市 常住人口` / `化州橘红 产业规模`），过滤单个泛词，最多 2 个；每子问独立补搜一轮，用 `sub_query_budget_seconds=10` 独立预算，不因主搜索变慢被挤掉。
  - 合并结果重新排序；加**子问覆盖保障**：某子问核心词在前 N 条无代表时，从其余结果补最匹配的一条进上下文（避免常住人口这类子问全军覆没）。
  - 主搜索整串无结果时，**改用更短的子问词 / 清洗词重试**，短词在搜索源抖动时更容易命中。
  - 日志 `websearch context: results=N picked=M excerpt_n=… sub_queries=K` 便于核对实际样本数。
- **验证**：`test_websearch_sample_quality.py` 16 项 ALL PASS；网络正常窗口的端到端实测显示产业规模/产值/企业数/政策/前景均查到、来源 3 条（该次从「产业不确定」提升到完整回答）。搜索源 403/429/超时属外部抖动，链内已有 urllib+curl 兜底与短词重试。

### 画风回答：整体 + 个人两层模板（2026-12-16）

「总结群里的画风」的界定：泛指（没指定人）时取最近 30 天本群活跃真人（排除机器人和发起人），输出**两层**——

1. **群整体画风**：`summarize_group_style()` 把多位活跃成员样本合并采样，LLM 归纳 2~3 句群体氛围，每句带真实例证 `[E编号]`，150 字内；
2. **逐个成员画像**：每人一段（关键词/依据/角色定位），并追加「• 与群整体对比」一行点出相对群共性的差异；Dify 链路靠 payload 传 `group_vibe`，LLM 链路靠 system，Python 侧还有缺失时的保守兜底行。

开头标注范围「基于最近 N 天本群 M 位活跃成员的真实发言（已排除机器人与发起人）」。指定具体人时保持原来的单人画像不变。`test_group_style_two_layer.py` 11 项 ALL PASS。

### websearch 本地生活/商圈推荐类回答质量（2026-12-16 20:50）

**线上案例**：`@biu++ 深圳市大浪商业中心好玩的地方推荐` 两次（20:14 / 20:29）都回「没有具体好玩去处信息，无法给出可靠推荐」，明显不如同类机器人给出的「后浪新天地 / DA浪玩家运动街区 / 覔书店超级旗舰店 / 夜市夜经济 / 交通」结构化清单。

**根因（确认是 websearch 链路，不是意图识别）**：
- 意图正确：`type=websearch`、`confidence=0.9`、`route_source=llm_capability`。
- 长串关键词 `深圳市大浪商业中心 好玩的地方 推荐` 只召回泛城市页：`sz.gov.cn`、`百度百科「深圳市」`、百度图片页、知乎泛内容；商圈别名（后浪新天地）与业态词（覔书店、夜市、打卡）完全没进 query。
- `_DOC_AUTHORITY_DOMAINS` 含 `gov.cn`（+6 分），反而把无关政府门户顶到前排；日志里 `curl fallback ok url=https://www.sz.gov.cn/` 就占了 3 条。
- `websearch_answer()` 的 general 分支 prompt 仍是保守型（`只使用搜索结果里真实出现的信息` / `如果搜索结果不足…直说不够`），检索稀疏时模型只能回「没查到」；此前优化过的「结论优先 + 可靠常识补全」风格没有落到这个分支。
- 无 query 扩展、无本地生活/POI 专用回答模板，字数上限仅 500 字 / 900 tokens。

**改动**：
- 新增 `_is_local_recommend()` / `_local_place_term()` / `_local_recommend_queries()`：识别「好玩/推荐/打卡/攻略/美食/夜市」类问法，抽地点核心词，生成别名/业态/攻略场景补搜词；技术文档与赛事预测专用分支优先，不被抢走。
- 新增 `_llm_expand_local_queries()`：用 LLM 把地点扩成 2~3 条含别名与知名业态的检索词（如「大浪商业中心」→「后浪新天地 覔书店 打卡」）；兼容 JSON 数组 / 代码围栏 / 逐行列表，失败或纯英文解释一律降级为空，不当事实引用。
- `websearch_answer()` 增加 `local_mode`：补搜带 `local_query_budget_seconds` 预算、结果去重并入；`_search_result_score(..., strict_topic=True)` 对与地点核心词零命中的结果 -8 分并抵消 `gov.cn` 权威加分，让 POI 内容上浮；正文摘录 2000 字、来源 8 条。
- 新增推荐型 system：结论/定位优先，**允许检索结果不足时用可靠常识补全**打卡点、店铺类型、美食与玩法，但须标注「可作为参考/建议现场确认」，不编造价格、营业时间、门牌号；明令禁止「没查到、无法给出可靠推荐」开场白和「来源1是…来源2是…」检索复盘；输出 3~5 个板块的分点清单 + 小贴士，1200 字以内。非 local 分支保守 prompt 保持不变。
- `web_search` 配置新增 `local_query_expansion` / `local_expansion_max_queries` / `local_query_budget_seconds` / `local_max_tokens`，`config.example.json` 同步。

**二次真实复测发现并修掉的三个边界**：
- `_LOCAL_RECOMMEND_RE` 先命中「好玩」导致地点核心词残留「地方」（`大浪商业中心 地方`）；长词「好玩的地方」前置，并在噪声词里补 `地方/去处`。
- 网络抖动时主搜索/补搜全空，旧逻辑 `return None`，82s 后群里没有任何回复。现改为 **local 模式零结果仍出参考推荐**：prompt 追加「本次联网检索没有拿到任何可用结果」，要求基于可靠常识给清单并在开头标注「以下为参考建议，建议现场确认」，不假装查证、不附来源。
- 零结果时 `picked=[]` 触发 `ThreadPoolExecutor(max_workers=0)` 的 `ValueError`，已保证 `max_workers >= 1`。
- 补搜条数硬上限 4 条、同时受 `local_query_budget_seconds` 与 `search_budget_seconds` 双重约束，避免单条 `search_web` 超时把请求拖到分钟级。

**验证**：新增 `test_websearch_local_recommend.py` 63 项 ALL PASS（识别、地点抽取、LLM 扩展解析与降级、严格主题打分、补搜进上下文、推荐型 prompt、零结果兜底、非 local 回归）；`test_websearch_quality.py` 旧断言随三分支更新为 56 项 ALL PASS；全量 74 个测试无破坏。
真实 LLM + 真实联网复测：从「没有具体好玩去处信息，无法给出可靠推荐」变为一份含 **覔书店超级旗舰店 / 洪大厨 / 夜市美食 / 工业风街区 / 地铁阳台山东站 / 小贴士** 的分板块清单，且附 3 条真实来源。网络抖动窗口下耗时约 72s（主搜索与页面抓取的外部超时占大头，补搜已被总预算正确跳过）。
改完需 `hot_reload.py --restart --only group,direct` 重载，线上进程才会加载新代码。

### 意图上下文韧性：dws rc=5 时回退本地归档（2026-12-17）

`dws chat +chat-messages` 在 detached worker 里间歇性退出 `rc=5`（stderr/stdout 为空），或 20s 超时。这个退出码是**子进程返回码，不是「5 条消息」/引用跨度限制**；实际拉取条数是 `topic_fetch_messages=60`，过滤机器人消息后按主题相关性挑 `recent_messages=10` 条。

- `bot.py` 新增 `_archive_context_rows(max_items)`：只读 `recall_monitor.archive_file`（`message_archive.jsonl`）尾部 `archive_fallback_bytes`（默认 512KB），反向按行扫描，按 `_active_conversation_id()` 过滤同群消息，把 `content → text` / `message_id → id` 映射成与 `list_group_messages()` 相同的 DESC 顺序和字段形状，坏 JSON 行与缺失文件一律跳过、不抛异常。
- `build_intent_context()` 把 `list_group_messages()` 单独包 try：`dws` 失败时打 WARN，再走归档回退并打 INFO `intent context history from local archive: N rows`，后续照常走 `is_bot_sender` 过滤 + `score_relevance` 主题排序。显式引用消息来自 `event["quoted_message"]`（`get_quoted_plain_text()`），从来不走 dws，因此 rc=5 不会丢引用正文；现在连「更宽的群聊上文」也不会丢。外层装配异常文案改为 `intent context assembly failed` 以便区分。
- `config.json` / `config.example.json` 的 `intent_context` 新增 `archive_fallback: true`、`archive_fallback_bytes: 524288`；置 false 可回到旧降级行为。
- `llm_capability_router.py` 修缓存 key：原来 `re.sub(...).lower()[:300]` 会把开头的长 `【引用的消息】` 之后所有内容截断，导致 `【当前请求】` 完全不参与 key —— 同一引用话题下三条不同请求命中同一份缓存路由结果（11:06/11:08/11:09 三条 `words` 完全相同、`classify_ms=0` 即此现象）。现改为 `mode : 当前请求摘要 : sha1(全文)[:16]`，全文含 `context`，并新增 `_current_request_snippet()` 抽出 `【当前请求】` 段做可读前缀；相同文本仍命中缓存，`cache_seconds=0` 仍返回空 key。

**验证**：新增 `test_intent_context_resilience.py`（归档读取/desc 顺序/同群过滤/字段映射/坏行容错/开关关闭/rc=5 下上下文段恢复/长引用下缓存 key 区分/端到端三次路由调用）；全量 **65 个测试文件 0 失败**；已 `hot_reload.py --restart`。

### 只读 dws 查询绕过 .CMD shim 直调（2026-12-17）

`dws.CMD` 是 npm 生成的 shim，末行 `endLocal & goto ... || title %COMSPEC% & "%_prog%" ".../bin/dws.js" %*` 中的 `title` 在无控制台 / `CREATE_NO_WINDOW` 的 detached 服务里会间歇性 rc=5 且吞掉 stdout+stderr。**本环境没有独立的 `dws.exe` CLI 二进制**：包 `bin` 指向 `./bin/dws.js`，由 `node.exe` 执行；`scheduler.py::_dws_cmd` 早就这么绕过 shim。日志里进程名 `dws.exe` 指的是监听器/遥测 worker，不是可调用的 CLI。

- 新增 `dws_direct.py`：`resolve_entry()` 定位 `node.exe + node_modules/dingtalk-workspace-cli/bin/dws.js`（60s 缓存、支持配置覆盖），`is_read_command()` 用**显式只读白名单**识别 `chat +chat-messages` / `contact ...` / `drive +search*` / `calendar +agenda` / `oa approval list-pending|tasks` / `aisearch person` 等，`build_cmd()` 返回 `(cmd, kwargs, used_direct)`，scope 为 `read` / `all` / `off`。直调时不带 `shell=True`、带 `CREATE_NO_WINDOW`。
- `bot.py run_dws_json()` 改用 `build_cmd()`，把 `query.dws_direct_scope` 默认设为 `read`；仅只读查询绕过 shim，`chat +send` 等写操作保持原 `.CMD` 路径不变。首次命中每个只读子命令打一条 INFO `dws direct entry (bypass .CMD shim) for read query: ...`，便于线上确认。
- `oa_approval.py` / `org_calendar.py` / `oa_leave.py` 的 `_dws_json()` 同步接入，用 `legacy_list=True` 保证直调不可用时仍回到原来的 `shell=False` list 形式（避免 cmd.exe 吃掉 argv 里的 JSON 引号）；`oa approval approve/reject/create-instance` 等写操作不受影响。
- **不改** `group_services.py` / `direct_reply.py` / `forward_msg.py` / `group_chat.py` / `companion.py` / `req_scanner.py` 的 `_dws_cmd`：它们承载 `event +listen-im` 事件总线与发送链路，改动会波及共享事件总线稳定性。
- `config.json` / `config.example.json` 新增 `query.dws_direct_scope`（`read` / `all` / `off`）、`dws_direct_node`、`dws_direct_js` 三个可覆盖项。

**直调不等于根除 rc=5**：线上观察到 detached worker 里即便走 `node.exe + dws.js`，`oa approval list-pending` 仍会偶发 rc=5 且无输出（独立进程里同一命令 3/3 成功、2.3~2.8s），与 `scheduler.py` 对 detached worker 的既有观察一致。因此 `oa_approval._dws_json()` 额外加了「仅对 `rc=5` 瞬时类错误重试最多 3 次、短退避」并打 WARN `dws rc=5 transient (attempt N/3), retrying`，业务错误立即抛出；`bot.run_dws_json()` 原本就有 `retries=2`。线上观察：部分轮询在第 2 次重试后成功，但仍有 3 次全失败的窗口 —— 剩下的是 workers 进程内多 worker 并发 spawn dws 的环境问题（`scheduler.py` 用进程内 `_DWS_LOCK` 串行化缓解），不属于直调改造范围。意图上下文另有本地归档回退兜底，rc=5 不再导致丢上文。

**验证**：实测 `node.exe dws.js chat +chat-messages --max-items 3` rc=0 / 2.79s / 返回 3 条；`run_dws_json` 真实只读调用 3.41s 返回 2 条。新增 `test_dws_direct_read.py`（白名单正反例、入口解析与缓存、三种 scope、`legacy_list`、端到端命令构造、直调失败重试 3 次仍报 rc=5、三个业务模块只读接入、写操作留 shim）；全量 **66 个测试文件 0 失败**；已 `hot_reload.py --restart`。

### 周期任务原生次数上限 max_runs（2026-12-17）

原来「每隔2分钟…只执行2次」只能靠改说法拆成两条 `once=true` 的一次性任务，周期任务本身没有次数概念，LLM 解析出的「只执行2次」会被忽略、变成无限循环任务。现原生支持 `max_runs`。

- **任务模型**：`scheduler_jobs.json` 的周期任务增加可选 `max_runs`（正整数，上限 1000），例如 `{"cron":"*/2 * * * *","target_kind":"person","target":"陈潘","message":"你好","max_runs":2}`。执行计数单独存 `scheduler_runs.json`（`{"jobs":{"<id>":N}}`），跨 worker 重启不丢失；`once=true` 的一次性任务不写该字段。
- **解析层**：`PARSE_SYSTEM` 新增 `max_runs` 字段与「只执行N次/共发N次/最多N次/N次后停止 → max_runs=N，保留 cron，不要拆成一次性任务、不要把次数写进 message」规则，并给出「每隔2分钟私聊陈潘向他问好，只执行2次」的完整输出示例。`_normalize_job_dict()` 只接受 1~1000 的整数（用 `str(...).isdigit()` 挡住 `0`、`-1`、`1.5`、`True`；注意 Python 里 `0 == False`，不能用 `not in (None,"",False)` 判空），一次性任务自动丢弃冗余上限。
- **批量联动**：`resolve_batch()` 把批次里出现的第一份 `max_runs` 传播给未显式指定上限的其它条目，让「先出题、延迟2分钟给答案，只执行2次」两条一起停；各自显式指定则以自身为准。
- **去重**：`add_job()` 的 key 增加第 6 项 `job_max_runs()`，因此「同一 cron + 同一文案」的无限任务与「最多2次」任务互不吞并；创建时清掉复用 id 的陈旧计数。
- **执行层**：`daemon()` 在 due 判定前查 `run_count(jid)`，达到上限就直接 `disable_job()`（自愈「计数已到但任务仍 enabled」的重启窗口）；真正触发时 `bump_run_count()` 原子落盘并打 `job X run N/M`，达到阈值时把 `disable_after=True` 传给 `_deliver_job()`，发送完成后（与 `once` 同一条路径）关闭任务，并立即从本轮 `jobs_cache` 移除防重复触发。计数按「触发次数」而非「发送成功次数」计，与既有「避免重试风暴」语义一致。
- **文案**：`/定时 列表` 增加「上限 N 次（剩 M 次）」，`/定时 下次 <ID>` 与创建回执的下次时间带「还剩 M 次」，待确认预览与创建回执带「最多 N 次」；`command_help.py` 的 `/定时` 标题、用法、示例、说明同步更新。
- **清理**：`remove_job()` 同步清计数；`read_runs()` 对脏值、负值和坏 JSON 容错。

**验证**：新增 `test_scheduler_max_runs.py` 60 项 ALL PASS（提示词规则、合法/非法取值、计数读写与容错、`add_job` 去重与清陈旧计数、剩余次数文案、预览/回执/列表、批次传播、`remove_job`、`_deliver_job` 关闭、daemon 连跑两次后自动停用与第三次不触发、重启自愈、帮助文案）；原有 4 个调度测试全 PASS。

## 安全

- 真实 `config.json`、`reply_feedback.jsonl`、日志、消息归档等运行数据均已 gitignore。
- 提交前请确认没有把 webhook、secret、api_key、cookie、token 等写进仓库。

## Git 工作流

```bash
git status -sb
git log --oneline -5
```

负反馈自动修复会在隔离 worktree 中生成 `auto-feedback/*` 分支，默认不 push、不建 PR、不合并。
