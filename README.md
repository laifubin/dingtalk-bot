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
| `intent_engine.py` | 声明式意图引擎：分句+整句双通道、规格注册、候选仲裁、通用槽位抽取、决策 trace |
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
- 配置支持热重载，但 `feedback_auto_fix.delay_seconds`、`req_scanner.notify_port` 等 daemon 启动参数在 worker 启动时读取一次，修改后需重启 worker 才生效。
- `intent_context.engine_enabled`（默认 true）开启声明式意图引擎：`intent_engine.py` 做分句+整句双通道分析，按 `triggers/vetoes/requires/priority` 仲裁，不再依赖 OR 链顺序；`engine_trace_log=true` 时每次意图日志带 `engine_trace`（命中词、否决、排序）与 `multi_actions`，可用 `grep INTENT_LOG bot.log` 回溯。设为 false 立即回退旧链路。
- 响应速度相关：`query.style_parallel_cross`（默认 true）让跨群/私聊取样并行执行（原串行会叠加多次 dws 重试）；`query.dws_query_cache_seconds`（默认 45）缓存只读查询成功结果、`query.dws_fail_cache_seconds`（默认 20）在失败后短窗熔断跳过重试。缓存只作用于 `chat +search-msg` 等只读子命令，发消息/转发/事件流不缓存。
- 回答生成链：`llm.strong_chain` 按实测可用性/延迟排序（xiaomi → gemma → liquid → deepseek-chat），已移除持续报错的 `deepseek/deepseek-v4.1-flash`。`llm.intent_model.model_chain` 是意图分析专用链，失败后回退 `llm.model_chain`。`llm.fail_cooldown_threshold`（默认 1）表示模型失败 1 次即进入冷却：鉴权/空输出按 `model_cooldown_seconds`，限流按 `rate_limit_cooldown_seconds`，网络抖动按 `transient_cooldown_seconds`。
- `intent_context.lazy_context`（默认 true）：本地意图命中（取名/Jenkins/吐槽/月报等）时不再拉取群聊上下文做指代消解——这些意图只吃当前消息，上下文原本就是白拉；只有走 LLM 分类时才拉，精确度不变。设 false 可恢复旧的「先拉上下文」行为做 A/B 对照。
- `intent_context.confidence_threshold_chat`（默认 0.35）：普通聊天单独用更低的置信度门控，Dify 对短句闲聊常给 0.4，直接回答比反问体验更好；执行类意图继续使用 `confidence_threshold`（默认 0.5）。
- 意图分析提速 P0：`intent_context.context_on_demand=true` 时，只有出现代词、省略或引用才拉群消息并跑指代消解；`dify.classify_timeout_seconds=8`、`classify_slow_seconds=5` 让慢调用也计入熔断；`classify_prompt_mode=compact` 只发请求正文（提示词留在 Dify 应用）；`intent_context.classify_cache_seconds=300` 缓存归一化后的分类结果。`INTENT_LOG.intent_stage_ms` 记录每阶段耗时。
- 意图分析提速 P1：`llm.reference_model.model_chain` 让指代消解优先走快模型；`intent_engine` 新增 `websearch`、`chat`、`query` 三条高精度预分类规则，清晰天气/观点/文档问题不再走 Dify，仍保留 veto 防止误抢 ERP、带代词和消息检索类问题。

### 新增一个意图（不再改 6 处硬编码）

只需在 `bot.py` 的 `build_intent_registry()` 里追加一条声明，无需改 `analyse_intent_for_mode`、`classify_intent` 白名单或提示词：

```python
_ie.register_custom(
    reg, "my_intent",
    triggers=[(r"关键词一|关键词二", 8)],   # 命中加分
    vetoes=[r"互斥说法"],                  # 命中即否决（消歧）
    requires=[r"必需要素"],                # 必须命中才成立
    slots={"person": lambda t: _ie.extract_person(t, reg.bot_names),
           "days": lambda t: _ie.extract_days(t)},  # 复用通用槽位
    priority=70,                           # 同分时的仲裁优先级
    handler=lambda text, slots: my_local_intent(text),  # 复用既有业务逻辑
    actions=True,
)
```

白名单由注册表自动导出；`test_intent_engine.py` 演示了「只加一条 spec 就能识别新场景」。

## 安全

- 真实 `config.json`、`reply_feedback.jsonl`、日志、消息归档等运行数据均已 gitignore。
- 提交前请确认没有把 webhook、secret、api_key、cookie、token 等写进仓库。

## Git 工作流

```bash
git status -sb
git log --oneline -5
```

负反馈自动修复会在隔离 worktree 中生成 `auto-feedback/*` 分支，默认不 push、不建 PR、不合并。
