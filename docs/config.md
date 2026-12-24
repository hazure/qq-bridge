# 配置

密钥只在 `.env`（见 `.env.example`）；其余全在 `config.json`，每个参数都真实生效。内置工具组开关 `tools.<组>.enabled` 热生效（旧配置的 `plugins.<组>` 仍可读、自动迁移），其余改完重启生效。本项目整机式设计，没有插件机制。运维常改的（阈值/频率/开关/别名/敏感词/提示词）都在这里，代码里只有默认值兜底。

## 视觉

`vision_api_base`+`vision_model` 默认 ModelScope Qwen3.8-Flash-Next（视觉），env `VISION_API_BASE`/`VISION_MODEL` 可覆盖，密钥只读 env `VISION_API_KEY`；没填 key 看图工具明确返回未启用。

## 参数表（默认值）

### actions_*

- `actions_enabled` = `true`

### admin_*

- `admin_port` = `0`

### affection_*

- `affection_apology_gain` = `6`
- `affection_apology_grudge_cut` = `2`
- `affection_care_gain` = `4`
- `affection_clash_cooldown_minutes` = `10`
- `affection_decay_per_week` = `1`
- `affection_enabled` = `true`
- `affection_grudge_decay_days` = `7`
- `affection_grudge_decay_step` = `2`
- `affection_grudge_per_insult` = `2`
- `affection_grudge_per_sarcasm` = `1`
- `affection_helper_bonus` = `1`
- `affection_helper_window_seconds` = `600`
- `affection_insult_penalty` = `8`
- `affection_laya_insult_threshold` = `0.8`
- `affection_laya_severity_insult` = `7`
- `affection_mood_decay_hours` = `6`
- `affection_mood_insult` = `15`
- `affection_mood_praise` = `10`
- `affection_praise_gain` = `5`
- `affection_praise_grudge_cut` = `1`
- `affection_rage_tier2_grudge` = `6`
- `affection_rage_tier3_grudge` = `8`
- `affection_reply_delay_max_seconds` = `3.0`
- `affection_reply_delay_min_seconds` = `1.0`
- `affection_self_image_enabled` = `true`
- `affection_self_image_joke_threshold` = `0.6`
- `affection_self_image_threshold` = `0.7`
- `affection_use_laya` = `true`

### agent_*

- `agent_name` = `"Muse"`

### allow_*

- `allow_group_member_openids` = `[]`
- `allow_all_c2c` = `true`（所有用户可私聊；`block_openids` 仍拦截，`allow_openids` 只标记主人/快捷命令）
- `allow_openids` = `[]`

### api_*

- `api_error_log_enabled` = `true`
- `api_fault_ack_enabled` = `true`
- `api_fault_ack_window_minutes` = `30`
- `api_issue_email_dedupe_minutes` = `60`
- `api_issue_email_enabled` = `true`
- `api_issue_email_max_per_hour` = `3`
- `api_issue_email_recipients` = `["api-service@deepseek.com"]`
- `api_issue_email_whitelist_extra` = `[]`

### block_*

- `block_openids` = `[]`

### bot_*

- `bot_alias_dynamic_enabled` = `true`
- `bot_aliases` = `["诺喵莉", "诺喵", "喵莉", "AyaSanKo", "aya", "Aya", "机器人", "猫娘"]`
- `bot_member_openids` = `[]`
- `bot_name` = `"诺喵莉"`
- `bot_role_check_enabled` = `true`
- `bot_role_probe_ttl_seconds` = `3600`

### card_*

- `card_default_pic_url` = `""`
- `card_max_per_hour` = `4`
- `card_min_interval_s` = `180`
- `card_tool_enabled` = `true`

### context_*

- `context_anchor_block` = `8`
- `context_window_keep` = `8`

### decision_*

- `decision_already_answered_enabled` = `true`
- `decision_already_answered_penalty` = `0.25`
- `decision_already_answered_window_seconds` = `180`
- `decision_cache_ttl_seconds` = `120`
- `decision_followup_offset` = `-0.05`
- `decision_followup_window_seconds` = `300`
- `decision_max_inflight` = `3`
- `decision_offset_chat` = `0.15`
- `decision_offset_directed` = `-0.1`
- `decision_offset_generic` = `0.25`
- `decision_offset_question` = `0.0`
- `decision_offset_rhetorical` = `0.35`
- `decision_silence_streak_after` = `3`
- `decision_silence_streak_enabled` = `true`
- `decision_silence_streak_penalty` = `0.1`
- `decision_silence_streak_reset_seconds` = `600`
- `decision_social_none_penalty` = `0.2`
- `decision_social_weak_penalty` = `0.1`
- `decision_uncertain_margin` = `0.1`

### deepseek_*

- `deepseek_max_tokens_chat` = `320`
- `deepseek_max_tokens_direct` = `1000`
- `deepseek_max_tokens_moderation` = `160`
- `deepseek_max_tokens_tool` = `1400`
- `deepseek_model` = `"deepseek-chat"`
- `deepseek_system_prompt` = `"你叫诺喵莉，是群里的普通群友，有点雌小鬼的得意劲，聪明好胜，喜欢逗熟人，嘴硬也会认栽。你不是客服，也不是AI助手。闲聊顺着群里的节奏，能几个字接住就停。认真提问、写代码或邀请展…`

### feedback_*

- `feedback_api_enabled` = `true`
- `feedback_max_per_hour` = `5`
- `feedback_tool_enabled` = `true`

### gateway_*

- `gateway_recover_seconds` = `20`

### group_*

- `group_full_messages` = `true`
- `group_reply_window_seconds` = `270`

### heartbeat_*

- `heartbeat_seconds` = `20`

### identity_*

- `identity_card_enabled` = `true`
- `identity_nickname_history_max` = `8`
- `identity_tracking_enabled` = `true`

### liveness_*

- `liveness_timeout_seconds` = `90`

### local_*

- `local_decision_enabled` = `true`
- `local_decision_threshold` = `0.3`
- `local_decision_uncertain_band` = `0.15`

### markdown_*

- `markdown_reply_enabled` = `true`

### max_*

- `max_replies_per_message` = `4`

### media_*

- `media_archive_cleanup_interval_seconds` = `3600`
- `media_archive_download_timeout_seconds` = `15`
- `media_archive_enabled` = `true`
- `media_image_allow_fake_ip` 缺省关闭，仓库示例为可信代理环境开启。已有配置需自行按网络环境设置。仅图片归档允许名单精确匹配的 `qpic.cn`、`multimedia.nt.qq.com`、`multimedia.nt.qq.com.cn` 通过 HTTPS 443 使用纯 `198.18.0.0/15` 解析，连接时复查，语音和文件不适用。
- `media_archive_max_bytes` = `10485760`
- `media_archive_max_items` = `500`
- `media_archive_referenced_ttl_days` = `7`
- `media_archive_shared_ttl_hours` = `2`
- `media_archive_short_ttl_hours` = `24`
- `media_archive_unreferenced_ttl_days` = `3`
- `media_download_timeout_seconds` = `30`
- `media_max_bytes` = `20971520`
- `media_max_per_hour` = `4`
- `media_min_interval_s` = `180`
- `media_tool_enabled` = `true`

### members_*

- `members_list_max` = `100`
- `members_max_pages` = `3`
- `members_tool_enabled` = `true`

### 对话连续性

同一会话按话题补充至多一条已发送的观点或承诺预览，复用发送记录中最近 20 条的前 60 字，撤回清理后不再从该记录提取。`memory_enabled` 关闭时不补充。好感度开启时，按会话和发言者保留短时语气提示，2 分钟后减弱，5 分钟后失效，道歉、认真求助时收敛。要求展开、推导或写代码时放开闲聊的 120 字裁剪。

### memory_*

- `memory_bind_openid` = `true`
- `memory_enabled` = `true`
- `memory_inject_limit` = `4`，每轮仅取当前群或当前私聊的记忆。已有配置显式指定的数量优先。
- `memory_inject_recent` = `1`，给最近的记忆预留一个位置。
- `memory_group_style_enabled` = `true`，当前发言与最近 12 条上下文中另一名群友重复使用带语气特征的中文短语时，提取 3 至 8 字的片段作为低信任记忆。每轮最多一条，每群最多八条，容量不足时优先淘汰用语。关闭后停止新增，已有条目仍按记忆规则召回。
- 普通对话可按需补查一次 `memory_recall`。需启用 `tools.memory` 并将发送者明确列入 `allowFrom`。另开启 `memory_model_write_enabled` 才向模型提供 `memory_save`。未配置工具组时仍自动选取记忆和学习群内用语。
- `memory_inject_low_trust_max` = `2`（单次注入低信任记忆上限）
- `memory_inject_low_trust_when_trusted` = `false`（默认有高信任命中时不注入低信任；仅当本轮无高信任命中时最多注入 N 条）
- `memory_max_items` = `200`
- `memory_recall_max_chars` = `2000`
- `memory_recall_max_limit` = `10`
- `memory_tools_enabled` = `true`
- `memory_ttl_days` = `180`

### mentions_*

- `mentions_others_block` = `true`

### message_*

- `message_merge_enabled` = `true`
- `message_merge_window_seconds` = `1.5`

### moderation_*

- `moderation_cooldown_minutes` = `10`
- `moderation_enabled` = `true`
- `moderation_extra_words` = `[]`
- `moderation_max_per_hour` = `3`
- `moderation_model` = `""`
- `moderation_threshold` = `0.85`
- `moderation_use_laya` = `true`
- `moderation_whitelist_openids` = `[]`

### owner_*

- `owner_name` = `"星野梓の猫喵"`

### tools_*

- `tools` = `{}`（内置工具组策略：`tools.<组>.enabled` / `allowFrom`，热生效；旧键 `plugins` 仍可读并自动迁移到 `tools`）

### proactive_*

- `proactive_enabled` = `true`
- `proactive_retries` = `3`
- `proactive_retry_delay_seconds` = `5`

### quick_*

- `quick_commands` = `true`

### quote_*

- `quote_reply_auto_on_quoted` = `true`
- `quote_reply_enabled` = `true`

### recall_*

- `recall_own_enabled` = `true`
- `recall_own_trigger` = `"anyone"`

### reconnect_*

- `reconnect_notice_max_age_seconds` = `600`

### reminder_*

- `reminder_check_interval_seconds` = `20`
- `reminder_max_ahead_days` = `30`
- `reminder_max_late_seconds` = `600`
- `reminder_max_pending` = `20`
- `reminder_tool_enabled` = `true`

### reply_*

- `reply_backend` = `"deepseek"`
- `reply_window_seconds` = `3300`

### silence_*

- `silence_default_minutes` = `10`
- `silence_enabled` = `true`
- `silence_max_minutes` = `120`

### sticker_*

- `sticker_max_per_hour` = `6`
- `sticker_min_interval_s` = `120`
- `sticker_tool_enabled` = `true`

### stream_*

- `stream_chunk_interval_ms` = `1200`
- `stream_chunk_min_chars` = `12`
- `stream_holdback_chars` = `40`
- `stream_reply_enabled` = `true`

### timezone_*

- `timezone_default` = `"Asia/Shanghai"`
- `timezone_tool_enabled` = `true`

### tool_*

- `tool_result_max_chars` = `4500`

### typing_*

- `typing` = `true`

### usage_*

- `usage_cache_warn_min_calls` = `10`
- `usage_cache_warn_rate` = `0.5`
- `usage_ledger_enabled` = `true`
- `usage_ledger_retention_days` = `31`

### vision_*

- `vision_api_base` = `"https://api-inference.modelscope.cn/v1"`
- `vision_high_confidence` = `0.85`
- `vision_max_images` = `4`
- `vision_max_per_hour` = `10`
- `vision_min_confidence` = `0.6`
- `vision_min_interval_s` = `60`
- `vision_model` = `"Qwen/Qwen3.8-Flash-Next"`
- `vision_require_directed` = `true`
- `vision_timeout_seconds` = `60`
- `vision_tool_enabled` = `true`

### voice_*

- `voice_asr` = `false`
- `voice_max_chars` = `120`
- `voice_max_per_hour` = `4`
- `voice_min_interval_s` = `180`
- `voice_tool_enabled` = `true`
- `voice_tts_pitch` = `"+20Hz"`
- `voice_tts_rate` = `"+0%"`
- `voice_tts_timeout_seconds` = `20`
- `voice_tts_voice` = `"zh-CN-XiaoxiaoNeural"`

### web_*

- 仓库配置 `tools.web.enabled=true`、`tools.vision.enabled=true`、`allowFrom=["*"]` 只在群聊对有平台身份的用户开放 `web_fetch` / `web_search`、`see_image`。限定账号时把 `*` 替换为具体发送者 OpenID，紧急停用设 `enabled=false`。已有部署使用共享 `config.json`，升级代码不会覆盖这份文件。
- Web 的 `allowed_senders` 与 `allowFrom` 同义，同时设置时优先使用 `allowed_senders`。`/tool web_search {"query":"DeepSeek"}` 优先请求 DuckDuckGo Lite，空页、挑战或异常时最多回退一次 HTML 端点，无需 API Key。打开结果须另发命令。
- `web_search_allowed_hosts` 默认含 `lite.duckduckgo.com`、`html.duckduckgo.com`。`web_fetch_allowed_hosts` 是已知站点名单，兼容 `web_allowed_hosts`。新键优先。
- `web_fetch_initial_allow_any_public=true` 允许直接指定公网域名和公网 IP。关闭时首个请求查抓取名单。`web_search_follow_result_redirects=true` 允许用户选择 DuckDuckGo 包装链接。`web_follow_unknown_after_trusted` 默认为 `verify`，未知站外跳转先检查仿冒域名。`block` 禁止未知跳转，`allow` 允许并保留告警。任何模式都校验协议与地址。
- `web_allow_fake_ip_for_whitelist=true`（旧键 `web_allow_proxy_fake_ip`）。仅在可信代理环境使用，要求每跳域名精确命中对应名单且所有地址均在 `198.18.0.0/15`。媒体不适用。

群内 @机器人、喊名字、已被选中回复的对话和已授权私聊可按需使用工具。遇到未知或时效性强的事实，模型可以自行选择搜索。明确说「搜索 Python 文档」「帮我看看 https://example.com」会直接查询或读取指定的单个网址。搜索关键词会发送给搜索服务，模型不能自行构造抓取地址。说「不要联网」可跳过本轮自动查询。

@机器人只发图片也能识别。先发图片再单独 @机器人时，关联窗口为 15 秒。附带问题或追问时，优先使用当前附件、引用图，再关联同一会话同一发送者前 120 秒内最近的图片消息。自然对话默认发送第一张给视觉服务，限流期间同一发送者追问同一图片消息会复用之前的有效观察。模型只根据已有观察作答，细节不足时可稍后重发图片提问。

也可发送 `/tool web_search {"query":"Python 文档"}` 或 `/tool see_image {"question":"图里写了什么？","image_indexes":[1]}`。此时序号从 1 开始，按当前附件、引用、同会话最近图片排序，省略时取第一张。总结服务不可用时返回搜索标题或识图摘要。
- `web_similar_domain_guard=true`（兼容 `web_hook_similar_domain_guard=true`），可疑最终域名在正文前告警。`web_untrusted_marker="[UNTRUSTED:web]"` 标明外部文本。
- 群主可 @机器人发送 `诊断 web_fetch https://example.com`。仍走工具授权，执行 GET 到响应头，返回拒绝分类、跳转次数和 HTTP 状态，不转发正文或原始 URL。不要在群里发送带凭据的地址。
- 搜索结果 URL 不会自动抓取。另发抓取命令时按用户输入处理。搜索状态为 `ok`、`empty`、`blocked`、`rate_limited`、`parse_error` 或 `network_error`。
- `web_fetch_max_bytes` = `512000`
- `web_fetch_max_chars` = `4000`
- `web_search_max_chars` = `3000`
- `web_search_max_results` = `5`
- `web_tool_max_rounds` = `3`
- `web_tool_timeout_seconds` = `15`
- `web_tools_enabled` = `true`

敏感词追加 `moderation_extra_words`；群管模型 `moderation_model` 可填 HuggingFace 分类模型 id，留空只用词表+Laya。

## 安全相关开关（新增）

工具需要启用对应功能开关和工具组，例如 `"tools":{"web":{"enabled":true,"allowFrom":["具体发送者 OpenID"]},"vision":{"enabled":true,"allowFrom":["具体发送者 OpenID"]}}`。`allowFrom=["*"]` 仅对群聊的 `web_fetch`/`web_search`/`see_image` 生效，私聊仍须列具体发送者 OpenID。每轮至多查询一次，工具返回不能触发其他调用。其他工具仍要求明确授权。缺失或空名单时拒绝，紧急关闭用 `tools: {}`。旧配置的 `plugins` 段仍可读。

`media_allowed_hosts` 独立限制图片、语音及文件下载（默认含 `qpic.cn`、`multimedia.nt.qq.com`、`multimedia.nt.qq.com.cn`），空名单时禁用下载；语音和图片共用归档大小、超时上限且拒绝跳转。语音下载失败仍可使用 QQ 事件自带的识别文字。`action_allowlist` 只授权可信本机动作队列中的明确动作名，缺失或空数组时拒绝。不要对群成员开放队列写权限。模型不能通过 `send_media` 读取 state 中的业务数据。

- `memory_model_write_enabled`（默认 `false`）：模型自主 `memory_save` 关闭；用户明确“记住…”仍可写入，群内用语由独立开关控制。旧版模型输出的记忆标记只清除，不写入。开启后写入条目记为 `origin=model_self`、`trust_level=low`，注入/召回带 `[UNTRUSTED:memory]`。
- `QQ_BRIDGE_BIND_HOST`（环境变量，默认 `127.0.0.1`）：健康/反馈 API 监听地址；仅在可信反向代理后设为 `0.0.0.0`。
- 撤回联动需要会话和来源消息 ID。旧记忆缺少信任元数据时按 `legacy_unknown`/`low` 处理；信任等级不能代替来源标识。
- 更新器默认要求提交通过 `git verify-commit`；启用前请配置签名提交与 GitHub 分支保护（Require signed commits），失败告警写入 `state/UPDATE_ALERT` 需监控；临时例外 `VERIFY_SIGNATURES=0`。

## 注入与搜索白名单语义补充

- 记忆注入：高信任记忆优先，低信任记忆受 `memory_inject_low_trust_max` 限制；默认 `memory_inject_low_trust_when_trusted=false`，即高信任命中时低信任记忆不注入。高信任命中定义：当轮相关记忆召回集合中只要存在 `trust_level=trusted` 的条目即算命中（没有额外分数阈值）；决策日志的 `memory_injection` 事件记录 `high_trust_hit`、`low_trust_injected_count`、`low_trust_skipped_due_to_trusted` 便于调参。
- 每条回复独立计时。收到新片段时，若未闭合的平台标签超过 `stream_tag_hold_max_chars=64` 或已等待 `stream_tag_hold_timeout_seconds=2` 秒，删除起始括号。全角等兼容字符也参与检查。
- `web_fetch_max_redirects=10` 允许跟随十次跳转。后续公网域名可跨名单，每跳仍校验 HTTP(S)、域名和全部解析结果。超限告警并返回 `too_many_redirects`。设为 0 禁止跟随。
- 默认 `decisions_log_max_bytes=5000000`、`decisions_log_backups=2`。写入整批会超限时先轮转，再将整批写入新文件。如果单条本身就超过上限，该批直接追加并记录大小告警，下一批正常写入时再判断轮转。`.1` 和 `.2` 权限为 0600，按代数覆盖，无固定天数。
- 在线心跳的 `decision_write_latency.p50_ms`、`p99_ms` 统计当前进程最近 256 次决策日志写盘耗时，含等待文件锁和轮转。单次达到 50 ms 时记录警告，不含 JSON 序列化和强制磁盘同步。
- `FEEDBACK_API_TOKEN` 去掉首尾空白后至少 16 字符。升级前可在可信终端用 `openssl rand -hex 16` 生成并同步更新服务端和调用方。过短会禁用全部 `/api/*` 并提示重新生成，根路径和 `/health` 仍可访问。机器人在线模式由另外三项必需凭据决定。
- 记忆注入统计事件只在有记忆召回/注入时写入 `decisions.jsonl`；`decisions.jsonl` 按 `decisions_log_max_bytes` 自动轮转。
- `/api/status` 在 offline_safe 下保持本地只读可访问并返回 `status=degraded`，`/api/feedback` 读写均 403。

## M2 撤回数据约定

撤回候选使用场景、会话和命令 ID 的摘要命名。仅持久化已授权的命令可在重投或重连时恢复。群主控身份依据 `allow_openids` 的平台 ID，昵称不能授权。普通非撤回队列仍使用消息 ID。

在线心跳扫描 `pending_cleanup` 和有独立成功回执的 `requesting`，只补本地清理。未取得回执的 `requesting`（超时或中断）禁止自动重发。停机备份后由运维对照 QQ 核实：已撤改为 `pending_cleanup`，明确未撤改为 `bound` 后重试原任务，无法确定则保持原状。不能保证远端严格恰好一次。已完成和空命令去重保留至少 30 天，按会话下次变更清理；未完成不淘汰。`retracted_sources.json` 同样至少保留 30 天，下一次撤回清理过期标记。写前在决策或记忆锁内查标记，先发布标记再分别扫描存储，不反向嵌套锁。迟到决策脱敏、记忆写入拒绝。

沿用 `recall_own_enabled`、`recall_own_trigger` 及上述轮转配置。队列撤回还需要 `actions_enabled` 和 `action_allowlist` 显式授权。

- **追踪**：保留 `state/own_messages.json` 的 `chat_id → 列表`，每会话最近 20 条，兼容 `id/scene/at/preview/source_msg_id/ref_idx` 和旧引用解析。按场景、会话、发送 ID 去重。恢复信息只作旧读者可忽略的增量元数据，不把成功记录留作可撤候选，不另建追踪栈。
- **命令与目标**：自撤以 `(scene, chat_id, 命令 msg_id)` 识别重放，首次绑定同会话最新机器人消息的 `id`；显式撤回直接指定平台目标。缺必要标识拒绝执行。同会话串行选择和确认，并发重复合并；请求前持久化绑定，不预先弹出。失败不改日志或记忆，重试仍用原目标，即使期间有新发送。成功只移除该目标，持久化完成标记；重放或重启后不得再选上一条。只有新命令才可选新目标。平台结果不明时保留原绑定，不推断成功。
- **联动键**：撤机器人回复时用追踪中的 `source_msg_id`，不是机器人发送 ID 或命令 ID；群管撤成员消息用被撤消息 ID。动作撤已追踪回复同自撤，直接撤来源消息同群管。来源不明不猜测。两部分键均须非空、完整且相等，禁止按文本、前缀或仅消息 ID 匹配。
- **决策**：写入补齐 `chat_id`、`msg_id`，保持 `batch=1`、轮转及延迟统计。追加、轮转、联动共用主文件锁。检查当前 `state/decisions.jsonl` 和所有实际保留的数字代 `.1…N`（不写死两代），按 `(chat_id 或旧 group_openid, msg_id)` 处理所有命中行。标记 `retracted/retract_reason/retracted_at`，已有 `content/content_display/sender/sender_label/human_readable/ranked` 均替换为 `[retracted]`。保留坏行和无关记录，逐文件原子替换、权限 0600，跳过符号链接。
- **记忆**：在 `state/memories.json` 所有作用域按 `(source_chat_id, source_msg_id)` 软删除全部命中项，召回和注入排除已删项；不能只查发命令者的作用域。旧条目缺任一来源字段、跨会话同 ID、同文不同来源均保留。
- **恢复**：平台成功后先记录待清理状态，再逐项联动；部分写入失败须可见，重试只补未完成的本地操作，不重复请求 QQ，不重复改写已处理时间。文件锁不跨网络等待。诊断不输出预览、消息原文或原始异常载荷。
