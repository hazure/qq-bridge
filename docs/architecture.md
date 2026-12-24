# 架构

## 一条群消息的流程

```
QQ 事件 → 解析成 event(record) → 预判定 run_pre_judges → 决策 → 生成 → 发送/后处理
```

1. **事件解析**（daemon `on_message_event`）：SDK 事件归一成 record dict：scene/content/mentions/author.member_role/引用关系。输入是原始事件，输出 record；bot 自己发的、重复 msg_id、非白名单私聊在这里丢弃。
2. **预判定**（`features.run_pre_judges`，整机式固定顺序，无判定插件/优先级系统）：群管信号 → @别人防抢答 → 已有人接 → 连续沉默。返回 `PreJudgeVerdict`：blocked 沉默（带 decision_path 写日志），否则把阈值增量交给概率判断累加。
3. **决策**：@她/喊别名/指向性疑问直接回；其余走本地 Laya 三阶段概率判断，与分桶阈值（directed/question/generic/chat/rhetorical）+ 社交属性 + 预判定增量比较，不确定带默认沉默。决策写 `state/decisions.jsonl`（decision_path/scenario/threshold）。
4. **生成**：DeepSeek function calling，工具列表由内置固定工具表（`features.ToolTable`，17 个工具全部写死在代码里）按场景/角色/开关裁剪生成；固定前缀保缓存，动态后缀放身份卡/记忆/当前消息/时间。
5. **发送/后处理**。`daemon.Bridge` 管理队列、配额、重试与归档。`outbound_sender.OutboundSender` 统一处理文本、引用、Markdown 降级、流式、媒体、卡片、提醒和主动消息的 QQ 请求。动作队列也经该模块调度。上传文件名用文件内容 SHA-256 加安全扩展名，本地文件保留原名。当前没有发送后钩子。

## Web 出站策略

| 策略 | 使用方 | 首次请求 | 重定向 | DNS |
|---|---|---|---|---|
| strict | 媒体等其他下载 | 各自白名单 | 禁止或逐跳查原白名单 | 仅公网 |
| relaxed | web_fetch、web_search | 用户指定公网目标或授权搜索端点 | 分三级，默认 10 跳 | 公网或精确授权的 Fake-IP |

1. Tier 1 `user_input` 来自当条消息授权的 web_fetch，可访问公网域名和字面公网 IP。
2. Tier 2 `search_engine` 只从授权的 DuckDuckGo Lite 或 HTML 端点发起。用户选择的 `/l/` 包装链接解码一次 uddg，或跟随搜索端点返回的重定向。搜索本身不访问结果站点。
3. Tier 3 `trusted_redirect` 从目标站继续跳转。同主机和已知站点继续，未知站外域名默认先验地址，再检测仿冒。通过后记录 `policy=relaxed_follow_unknown`。来源由调用路径决定，不能由模型指定，也不随跳转永久继承。

各级仅接受无凭据的 HTTP(S)。每跳只解析一次，检查全部结果。系统解析失败返回 `dns_resolve_failed`，出现非公网地址返回 `blocked_ip`。只有开关开启、当前域名精确命中对应名单且全部地址落在 `198.18.0.0/15` 才允许代理接管。连接直接使用本次校验的 IP，Host、SNI 和证书校验使用域名。内存中比对 resolved_ip 和 connected_ip，不一致时告警并中止。

域名含 xn-- 标签、混合 ASCII 与非 ASCII 字符或与已知域名编辑距离为 1 时，未知站外跳转默认在连接前拒绝，直接指定的目标提示 `suspicious_domain`。仅提取文本，忽略脚本和表单操作。逐跳日志记录 host、scheme、redirect_count、policy、redacted_fields 和固定事件分类。

搜索先调用 Lite，空页、挑战或异常时最多回退一次 HTML。工具消息 content 是完整 JSON 字符串，含 ok、status、query、encoded_query、source、results、warnings、untrusted_marker、fallback_used。结果保留标题、摘要、URL 和域名供模型读取。日志只保存查询摘要、编码长度、来源、状态、结果数、耗时、是否回退、HTTP 状态和可用的重试时间，按进程汇总最近 17 次。

## M2 撤回边界

原来的先 pop 再请求会在平台失败时丢失目标，重放时还可能误撤上一条。现在自撤、群管和动作队列经过同一处理器，先绑定目标，再确认平台结果，最后使用 `features.py` 的存储原语清理记录。

### 模块接口

- `daemon.Bridge` 保留命令识别、权限、群管判断、动作白名单、队列和反馈。保留 `async _recall_last_own(record) -> None`、`_write_decision(record, row) -> None`、`_track_own_message(scene, chat_id, result, text="", source_msg_id="") -> None` 薄委托；后者同时保留 `daemon` 模块入口。`daemon._pop_last_own_message(chat_id)` 仅兼容旧调用，生产撤回不得用它选目标。
- `retract_handler.RetractHandler(state_dir, cfg, qq)` 由 Bridge 惰性取得；调用时解析 `daemon.STATE`，按目录隔离实例和 writer，支持测试替换状态目录和纯存储调用。
- 同步 `track_own_message(...)`、`write_decision(record, row)` 对应上述参数；`own_messages(scene, chat_id)` 返回引用解析所需的追踪快照，`latency_stats()` 供心跳读取。发送成功后由 M1 调追踪入口，追踪失败不得重发。普通发送、交互唤醒和撤回提示仍走 `OutboundSender`。
- `async recall_last_own(record)` 返回 `recalled / duplicate / empty / failed / pending_cleanup`，前两者静默；无目标或平台失败由 Bridge 短提示，提示不得入候选。`pending_cleanup` 表示平台已成功，只重试本地联动。
- `async recall(scene, chat_id, msg_id, *, hidetip=False)` 是自撤、群管和动作的共同执行入口，保留显式目标调用的 QQ 返回值和平台异常。动作在既有开关、白名单和参数检查后，先把 `recall_group/c2c/guild/dm` 的 `group_openid/openid/channel_id/guild_id` 和 `message_id` 映射到该入口，频道和私信透传 `hidetip`。只允许非撤回动作进入 M1 通用分发。所有入口都执行 `offline_safe` 检查，未知场景拒绝。

### 边界门禁（`tests/test_retract_handler.py`）

并发中的同命令返回 `in_progress`，不能提前归档。`uncertain` 隔离平台结果不明的请求；恢复消费者随在线心跳启动，凭成功记录只做本地联动。

扫描 `daemon.py` 和 `outbound_sender.py`：禁止直接调用或取出 QQ 的四个 `recall_*` 方法（含别名、`getattr`）、自行发撤回 DELETE、直接读写追踪文件或调用 `retract_turn` 等联动原语；禁止构造 `decisions.jsonl` 写入路径、创建其 writer 或直接追加、轮转、改写。允许白名单字符串、薄委托和统计读取。`qqapi.py` 保留底层接口定义。动态动作另用 mock 验证四种撤回均经过 handler、无法落入通用 `getattr`。数据与恢复约定见 [配置说明](config.md#m2-撤回数据约定)。

## 整机式：没有扩展点

本项目是整机式设计，不提供可扩展化架构：没有插件加载器、没有工具/判定注册 API、没有钩子（pre/post judge、post_send 都不存在）。全部能力都是内置的、写死在代码里的：

| 能力 | 位置 | 说明 |
|---|---|---|
| 预判定 | `features.run_pre_judges` | 固定四步顺序，改顺序/加检查直接改这个函数 |
| 模型工具 | `features.ToolTable` + `_tool_handlers()` | 17 个内置工具的固定表，运行时不可增删 |

加功能 = 改这个仓库的代码并跑全量测试，不存在第三方扩展、热加载或版本兼容协商。工具开关只剩配置层：`config.json` 的 `tools.<组>.enabled` / `allowFrom`（旧 `plugins.<组>` 仍可读，见配置文档）。

## 权限在调度层，不在 prompt

工具的 `requires_role` 由 `ToolTable._gate` 在调用前拦，`definitions()` 生成时也按角色/场景裁剪——普通成员时群管工具根本不出现在工具列表里。prompt 里写「只有管理员才能…」只是说明，不是防线；模型幻觉出调用也会被调度层拒绝。机器人角色来自事件 `member_role` + 成员接口探测缓存（`state/bot_roles.json`），unknown 时不宣称管理员。

## 状态归属

- 核心：`state/identities.json`（身份）、`state/memories.json`（记忆）、`state/bot_roles.json`、`state/decisions.jsonl`
- 功能状态：反馈队列 `state/feedback.jsonl`、API 故障 `state/api_issues.jsonl`（与反馈分流，永不混队列）、提醒/禁言/好感度/存档等各自文件
- 规则：每个功能只写自己的状态文件；跨功能读走 features 内的公开函数（如记忆工具）。状态写统一 per-file 锁 + 原子替换，防并发写坏 JSON。
- 状态格式兼容：当前没有自动兼容性校验。改动状态结构时须保证旧版能读新版写的数据（回滚路径），并在本地验证；updater 切换前备份 state 只作最后兜底。

## 保活与更新（不属于业务逻辑）

看门狗（指数退避+上限告警）、自动更新（原子切换+健康检查+回滚）独立于业务逻辑。健康端口与连接器 API 共用 8000，ThreadingHTTPServer 隔离慢请求，看门狗只看心跳文件。

## 工程约束

- 注释写为什么，不写是什么；命名统一 event/ctx/ToolResult；公开边界（工具/API）带类型注解
- 运维会改的阈值/频率/开关/别名/敏感词/提示词进 config，代码只留默认值；只出现一次的常量不抽配置
- 工具失败隔离：调用异常由调度层记日志并返回失败文本，不拖垮回复链
- 改判定/工具先跑 `bash test.sh` 与回放（tests/replay.py），误触发率不涨才合并
- 回放基线按 backend 分键（`tests/fixtures/replay_baseline.json` 的 `backends`）：CI 门禁覆盖 `rules_only`；`torch` 后端回放需在带 Laya 权重的环境手动执行 `python3 tests/replay.py --backend torch` 并单独维护基线，未接入 CI
