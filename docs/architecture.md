# 架构

## 一条群消息的流程

```
QQ 事件 → 解析成 event(record) → 判定链 pre_judge → 决策 → 生成 → 发送/后处理
```

1. **事件解析**（daemon `on_message_event`）：SDK 事件归一成 record dict：scene/content/mentions/author.member_role/引用关系。输入是原始事件，输出 record；bot 自己发的、重复 msg_id、非白名单私聊在这里丢弃。
2. **判定链 pre_judge**（`plugin_core.JudgeChain`，priority 升序）：群管信号(10) → @别人防抢答(20) → 已有人接(30) → 连续沉默(40)。每环返回 `JudgeVerdict`：PASS 继续、BLOCK 沉默（带 decision_path 写日志）、DEFER 交给概率判断。阈值增量累加。
3. **决策**：@她/喊别名/指向性疑问直接回；其余走本地 Laya 三阶段概率判断，与分桶阈值（directed/question/generic/chat/rhetorical）+ 社交属性 + 判定链增量比较，不确定带默认沉默。决策写 `state/decisions.jsonl`（decision_path/scenario/threshold）。
4. **生成**：DeepSeek function calling，工具列表由注册表按场景/角色/开关动态生成；固定前缀保缓存，动态后缀放身份卡/记忆/当前消息/时间。
5. **发送/后处理**。`daemon.Bridge` 管理队列、配额、重试与归档。`outbound_sender.OutboundSender` 统一处理文本、引用、Markdown 降级、流式、媒体、卡片、提醒和主动消息的 QQ 请求。动作队列也经该模块调度。上传文件名用文件内容 SHA-256 加安全扩展名，本地文件保留原名。当前没有发送后钩子。

## M2 撤回边界

原来的先 pop 再请求会在平台失败时丢失目标，重放时还可能误撤上一条。现在自撤、群管和动作队列经过同一处理器，先绑定目标，再确认平台结果，最后使用 `features.py` 的存储原语清理记录。

### 模块接口

- `daemon.Bridge` 保留命令识别、权限、群管判断、动作白名单、队列和反馈。`async _recall_last_own(record, *, on_bound=None) -> str` 返回处理状态；绑定回调在目标日志持久化后、QQ 请求前写入 INBOX。`_write_decision(record, row)` 和 `_track_own_message(scene, chat_id, result, text="", source_msg_id="")` 是薄委托；后者同时保留 `daemon` 模块入口。`daemon._pop_last_own_message(chat_id)` 仅兼容旧调用，生产撤回不得用它选目标。
- `retract_handler.RetractHandler(state_dir, cfg, qq)` 由 Bridge 惰性取得；调用时解析 `daemon.STATE`，按目录隔离实例和 writer，支持测试替换状态目录和纯存储调用。
- 同步 `track_own_message(...)`、`write_decision(record, row)` 对应上述参数；`own_messages(scene, chat_id)` 返回引用解析所需的追踪快照，`latency_stats()` 供心跳读取。发送成功后由 M1 调追踪入口，追踪失败不得重发。普通发送、交互唤醒和撤回提示仍走 `OutboundSender`。
- `async recall_last_own(record)` 返回 `recalled / duplicate / empty / failed / pending_cleanup`，前两者静默；无目标或平台失败由 Bridge 短提示，提示不得入候选。`pending_cleanup` 表示平台已成功，只重试本地联动。
- `async recall(scene, chat_id, msg_id, *, hidetip=False)` 是自撤、群管和动作的共同执行入口，保留显式目标调用的 QQ 返回值和平台异常。动作在既有开关、白名单和参数检查后，先把 `recall_group/c2c/guild/dm` 的 `group_openid/openid/channel_id/guild_id` 和 `message_id` 映射到该入口，频道和私信透传 `hidetip`。只允许非撤回动作进入 M1 通用分发。所有入口都执行 `offline_safe` 检查，未知场景拒绝。

### 锁顺序（单进程、单事件循环）

| 路径 | 允许的嵌套顺序（从左到右） |
|---|---|
| 自撤 | 命令锁 → 会话选择锁 → 会话执行锁；显式撤回、心跳只取执行锁 |
| 追踪和绑定 | 异步锁 → `own_messages.json` 文件锁；释放文件锁后才写 INBOX、等待 QQ 或清理 |
| 决策追加与轮转 | Writer 缓冲锁 → `decisions.jsonl` 主锁 → `retracted_sources.json` 锁 |
| 记忆写入 | `memories.json` 锁 → `retracted_sources.json` 锁 |
| 撤回清理 | 先发布来源标记并释放锁，然后分别取决策主锁、记忆锁，最后单独取追踪锁确认完成 |

禁止反向持锁，尤其不能持来源锁等待 Writer。文件锁为进程内可重入锁；跨文件不具备事务性，局部失败从 `pending_cleanup` 幂等重做。

### 重启行为清单

| 状态 | 重启后的依据与限制 |
|---|---|
| 命令去重、追踪、空目标 | INBOX/DONE 和 `own_messages.json`；异步锁只合并并发。追踪落盘失败不能重发原消息，也无法补推丢失的 ID |
| 群管、撤回动作 | 动作结果写完才删队列；独立目标日志与成功回执可在无原文件时恢复清理。群管频控为内存窗口，重启重置 |
| 流式发送、决策缓冲 | 首个返回 ID 持久追踪；流位置不续传。进程内失败重刷检查来源，崩溃会丢失尚未写盘的缓冲，不能当成持久队列 |
| 普通回复、主动发送、其他动作、提醒 | 依赖队列、`send_progress.json` 和提醒状态；平台成功到本地标记之间仍有重复风险，扩展前需平台幂等键或对账 |
| 合并窗口、近期上下文、判定缓存、别名、模型进程 | 重启丢弃或重建；会话锁、在途计数不作已发送凭据。普通 INBOX 仅在被动回复窗口内恢复 |

### 边界门禁（`tests/test_retract_handler.py`、`tests/test_retract_process.py`）

子进程使用临时状态、真实 SDK 解析器和 Bridge，屏蔽网络并注入 QQ 替身。入站生成真实队列文件，SIGKILL 后新解释器读取同一目录。生产 `offline_safe` 不创建 Bridge，单独由 `tests/lifecycle_offline.sh` 验收。

并发中的同命令返回 `in_progress`，不能提前归档。`uncertain` 隔离平台结果不明的请求；恢复消费者随在线心跳启动，凭成功记录只做本地联动。

扫描 `daemon.py` 和 `outbound_sender.py`：禁止直接调用或取出 QQ 的四个 `recall_*` 方法（含别名、`getattr`）、自行发撤回 DELETE、直接读写追踪文件或调用 `retract_turn` 等联动原语；禁止构造 `decisions.jsonl` 写入路径、创建其 writer 或直接追加、轮转、改写。允许白名单字符串、薄委托和统计读取。`qqapi.py` 保留底层接口定义。动态动作另用 mock 验证四种撤回均经过 handler、无法落入通用 `getattr`。数据与恢复约定见 [配置说明](config.md#m2-撤回数据约定)。

## 钩子：能挂哪、不能挂哪

当前真正接入调度的挂点只有以下两个：

| 钩子 | 位置 | 用途 |
|---|---|---|
| `pre_judge` | 判定链，Laya 之前 | 规则拦截、阈值调整（Judge 子类，声明 priority） |
| `tool` | ToolRegistry | 模型可调用能力（Tool：name/description/parameters/requires_role/run） |

预留但未接入：`post_judge` 只有 `Judge.stage = "post"` 的数据结构和 `JudgeChain.run(stage)` 接口，daemon 当前从不调用 `run("post")`，也没有内置实现。`post_send` 尚未实现，代码里没有发送后钩子；统计/存档等副作用请走现有主流程，不要假装能挂插件。新增挂点前先改本文档再改代码。

不支持：改事件解析、绕过判定链直接发消息、插件间直接调用对方内部状态。

## 权限在调度层，不在 prompt

工具的 `requires_role` 由 `ToolRegistry._gate` 在调用前拦，`definitions()` 生成时也按角色/场景裁剪——普通成员时群管工具根本不出现在工具列表里。prompt 里写「只有管理员才能…」只是说明，不是防线；模型幻觉出调用也会被调度层拒绝。机器人角色来自事件 `member_role` + 成员接口探测缓存（`state/bot_roles.json`），unknown 时不宣称管理员。

## 状态归属

- 核心：`state/identities.json`（身份）、`state/memories.json`（记忆）、`state/bot_roles.json`、`state/decisions.jsonl`
- 插件：反馈队列 `state/feedback.jsonl` 与工作区 `Problem.md`（供自治巡检任务读取修复）、API 故障 `state/api_issues.jsonl`（与反馈分流，永不混队列）、提醒/禁言/好感度/存档等各自文件
- 规则：插件只写自己的状态；跨插件读走公开接口（如记忆工具）。状态写统一 per-file 锁 + 原子替换，防并发写坏 JSON。
- 状态格式兼容：当前没有自动兼容性校验。改动状态结构时须保证旧版能读新版写的数据（回滚路径），并在本地验证；updater 切换前备份 state 只作最后兜底。

## 保活与更新（不属于业务逻辑）

看门狗（指数退避+上限告警）、自动更新（原子切换+健康检查+回滚）独立于插件系统，插件不得依赖或干预。健康端口与连接器 API 共用 8000，ThreadingHTTPServer 隔离慢请求，看门狗只看心跳文件。

## 工程约束

- 注释写为什么，不写是什么；命名统一 event/ctx/ToolResult；公开边界（插件/工具/API）带类型注解
- 运维会改的阈值/频率/开关/别名/敏感词/提示词进 config，代码只留默认值；只出现一次的常量不抽配置
- 插件失败隔离：加载/调用异常记日志降级跳过，不拖垮回复链
- SDK logger 输出统一由 `_SDKLogRedactionFilter` 脱敏路径标识/URL/凭据；成员/角色探测 quiet 上下文中的预期失败（400/403/404、11253/permission denied/Forbidden/无接口访问权限）记录在过滤器内直接抑制、不落盘也不输出 traceback（避免被守护巡检误判为 `runtime_traceback` 工单），意外 5xx 及其他失败仍以脱敏后的 ERROR 输出；扩展 SDK 日志调用不得绕过 `setup_logging()` 安装的过滤器。审计覆盖 `qqbot_agent_sdk` 全部模块（`api_client`、`websocket`、`audio`、`media_loader`、`attachment`、`approval`、`onboard`、`session_store`、`utils`、`event_parser`）：除 `https`/`wss` URL 与查询串、`QQBot`/`Bearer` 凭据、长路径标识、UUID/长 hex/token、短数字路径段外，还会将原始 JSON 帧、语音转写/原始音频片段、上传文件名/upload_id/ETag/task_id/session_id/openid/bot_appid、会话目标与 API 异常响应体替换为固定占位（`{url}`/`{query}`/`{id}`/`{redacted}`/`{payload_redacted}`/`{transcript_redacted}` 等），保留操作名、状态码、计数与固定错误分类
- 业务 logger 静态脱敏门禁：`tests/test_log_redaction_static.py` 将路径/文件名/stem/隔离目标目录变量视作敏感标识（inbox/outbox/proactive 队列文件按原始消息 ID 命名），日志只允许计数、布尔、固定分类或 `_id_digest` 指纹；队列损坏/不可读/隔离失败与归档日志统一记录 `msg_fp=`/`msg_len=` 或 `file_fp=`，不得输出原始文件名、stem 或隔离目录路径。新增日志调用不满足白名单时须显式说明安全依据，禁止直接放宽门禁。
- SDK 日志模板升级审计：`python3 scripts/sdk_log_audit.py --strict` 只读解析已安装 `qqbot_agent_sdk` 的 logger 调用模板，按固定分类（`dynamic_format`/`repr_format`/`sensitive_field`/`sensitive_argument`/`parse_error`）报告未覆盖高危模板；输出仅含模块名、行号与固定分类，不输出源码片段、模板文本、参数名、运行数据或绝对路径。`--strict` 存在未知高危项时退出 2（默认退出 0），`--json` 输出机器可读摘要；`tests/test_sdk_log_audit.py` 纳入 `test.sh` 回归，当前固定版本 `qqbot-agent-sdk==1.2.2` 审计结果为 `unknown_high=0`（33 个已由运行时过滤器覆盖的模板指纹登记在 `COVERED_FINGERPRINTS`）。SDK 升级出现未知分类时，须先确认 `daemon.py` 运行时脱敏已覆盖（否则补脱敏规则），再把新指纹登记入白名单并说明依据。
- 改判定/工具先跑 `bash test.sh` 与回放（tests/replay.py），误触发率不涨才合并
- 回放基线按 backend 分键（`tests/fixtures/replay_baseline.json` 的 `backends`）：CI 门禁覆盖 `rules_only`；`torch` 后端回放需在带 Laya 权重的环境手动执行 `python3 tests/replay.py --backend torch` 并单独维护基线，未接入 CI
