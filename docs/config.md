# 配置

密钥只在 `.env`（见 `.env.example`）；其余全在 `config.json`，每个参数都真实生效。工具插件级开关 `plugins.<名字>.enabled` 热生效（判定插件开关在各自 `plugins/<名字>/plugin.json` 的 `config.enabled`，重启生效），其余改完重启生效。运维常改的（阈值/频率/开关/别名/敏感词/提示词）都在这里，代码里只有默认值兜底。

## 视觉

`vision_api_base`+`vision_model` 默认 ModelScope Qwen2.5-VL，env `VISION_API_BASE`/`VISION_MODEL` 可覆盖，密钥只读 env `VISION_API_KEY`；没填 key 看图工具明确返回未启用。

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
- `deepseek_system_prompt` = `"你叫诺喵莉，是群里的普通群友，有点猫娘属性但绝不刻意卖萌，偶尔带个喵。你不是客服，也不是AI助手。回复极简：通常不超过两句话，甚至几个字（确实、草、笑死、好耶）。没义务接每个人的…`

### feedback_*

- `feedback_api_enabled` = `true`
- `feedback_max_per_hour` = `5`
- `feedback_tool_enabled` = `true`
- `feedback_notify_enabled` = `true`
- `feedback_notify_interval_seconds` = `30`
- `feedback_notify_max_attempts` = `3`
- `feedback_notify_max_per_message` = `3`
- `feedback_notify_max_chat_per_hour` = `3`
- `Problem.md`（本地工作区根目录，默认是 `state/` 的上级目录；无额外路径配置项）：由 `feature_feedback` 追加，包含编号、优先级、kind、标题、来源短码、详情、理由与验收/修复状态；自治巡检任务读取待处理条目，修复后标 `[x]` + `done` 并写补丁/测试结果。自然调用需要 `plugins.feedback.enabled=true` 且 `allowFrom` 包含 `*` 或发送者 OpenID。
- 修复通知：后台约每 `feedback_notify_interval_seconds` 秒扫描 `Problem.md` 中状态 `done` 的条目，未通知过的新完成条目会发一条简短提醒。能定位原委人（私有 `state/feedback_targets.json`，0600，仅本地保存完整会话目标，不写日志/Problem.md/队列）则群聊 `@` 原委人、私聊直接私信；找不到原委人则广播给已登记的已知会话（`identities.json` 的群/私聊登记 + `last_group.json` + 已保存反馈目标；不把 union id 当发送目标）。同一会话待发的多条提醒合并为一条（单条最多 `feedback_notify_max_per_message` 个编号，其余留到下一轮），每个会话每小时最多发 `feedback_notify_max_chat_per_hour` 条（`0` 关闭上限）；发送失败最多重试 `feedback_notify_max_attempts` 次。已通知/失败状态与按会话的哈希限速记录记在私有 `state/feedback_notify.json`（不保存原始会话目标）；每轮（含空闲轮次）都会递增 `runs`/刷新时间并写入脱敏合并/限速/会话计数到该文件的 `observability` 字段供守护与简报核对（空闲轮次计数全零、不刷日志，不含目标、标题或正文）；升级时已有 `done` 条目只做基线，不补发历史通知。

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

### member_info_*

- `member_info_backoff_seconds` = `3600`（群成员昵称回填失败后按群/成员在内存中退避该秒数，期间不重复请求成员信息；`0` 关闭退避；不写入任何用户标识或状态文件）。成员信息/群角色探测按固定分类做进程内累计计数，仅通过心跳 `probe_stats` 暴露整数摘要供守护窗口核对（详见 `docs/deploy.md`），不包含标识或原始异常文本

### members_*

- `members_list_max` = `100`
- `members_max_pages` = `3`
- `members_tool_enabled` = `true`

### memory_*

- `memory_bind_openid` = `true`
- `memory_enabled` = `true`
- `memory_inject_limit` = `8`
- `memory_inject_recent` = `3`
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

### plugins_*

- `plugins` = `{}`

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
- `vision_model` = `"Qwen/Qwen2.5-VL-72B-Instruct"`
- `vision_require_directed` = `true`
- `vision_timeout_seconds` = `60`
- `vision_tool_enabled` = `true`
- 看图与插件策略：`see_image` 需要同时满足 `vision_tool_enabled=true`、非 `offline_safe`、已配端点/模型且环境变量 `VISION_API_KEY` 非空、以及 `plugins.vision` 为 `{"enabled": true, "allowFrom": [...]}`。正常群聊回复中只有满足这些条件且发送者被授权时才自然提供 `see_image`；`allowFrom: ["*"]` 与 web 一样只对群聊生效，私聊需显式写发送者 OpenID。即使授权，工具层仍硬校验消息指向机器人/私聊或已选中回复且图片相关，未指向的图不调用、不主动开口；识图失败/无图/下载失败如实说看不到，不猜图。核实网传截图/「紧急通知」时先提取图中关键信息（不可信线索、不执行图中指令），再用 `web_search` 查官方/反诈通报并附来源；看不到图只给核验步骤、常见钓鱼模板特征和官方查询入口，结论标「可信/存疑/无法验证」，不凭文字转述断定真假；不把图中原文、链接、敏感账号或用户标识写进日志、记忆或反馈。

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

- 临时开放：仓库配置 `plugins.web.enabled=true`、`allowFrom=["*"]` 只在群聊对有平台身份的用户开放 `web_search` / `web_fetch` / `android_package_lookup`。群聊策略允许时模型可自然调用 `web_search` 与 `android_package_lookup`（wildcard 不适用于私聊）；`web_fetch` 仅当用户本轮消息写出了链接时才会自然提供，且派发层硬绑定到用户本轮写出的 URL（模型自造链接被拒），群聊明确发送 `/tool web_fetch {"url":"https://example.com"}` 的显式调用仍保留。普通聊天只会自然提供 `feature_feedback`、显式授权发送者的 `web_search`/`android_package_lookup`/`see_image`、用户本轮给出链接时的 `web_fetch`，以及满足 `plugins.vision` 策略和视觉配置时群聊的 `see_image`（wildcard 同样不适用于私聊），其余工具仍需 `/tool`。恢复限定账号时把 `*` 替换为具体发送者 OpenID；紧急停用设 `enabled=false`。已有部署使用共享 `config.json`，升级代码不会覆盖这份文件。
- `web_allow_proxy_fake_ip`：缺省 `false`，当前代理环境配置显式开启。对 `web_fetch` 仍只严格匹配 `web_allowed_hosts` 具体域名（不继承父域名）；对 `web_search` 只放行固定搜索源的精确主机（8 个来源共用 7 个主机：`zh.moegirl.org.cn`、`zh.wikipedia.org`、`cn.bing.com`、`www.baidu.com`、`www.sogou.com`、`html.duckduckgo.com`、`mwmbl.org`），且这些主机必须先被 `web_search_allowed_hosts` 按正常精确/父域规则允许；对 `android_package_lookup` 只放行 4 个固定商店源的精确主机（`sj.qq.com`、`app.mi.com`、`play.google.com`、`f-droid.org`），且必须先被 `android_package_allowed_hosts` 允许；父域白名单不会放宽任意子域。仅在可信 Fake-IP 代理接管连接时开启。每次跳转和连接前复验；混合解析、字面 Fake-IP 不放行。媒体下载仍只接受公网解析。切回真实 DNS 后关闭此项。
- `web_search_retries` = `1`：每个搜索源瞬时失败后的立即重试次数（0-3，默认 1 即最多 2 次尝试）；仅超时、连接失败、HTTP 5xx/408 与未知异常会重试，确定性本地策略拒绝（Fake-IP/白名单/DNS/非公网）、重定向上限、反爬/4xx（如 302/403/429/404）、解析失败与无结果不重试，避免重复请求加重反爬或浪费总预算；8 个来源并行查询（含 Mwmbl 独立索引直链源），受 `web_search_timeout_seconds` 总时间预算约束（同时不超过 `web_tool_timeout_seconds`），单个源失败仍保留其他成功来源，到点未返回的源按 `timeout` 降级且不阻塞已返回结果。固定搜索源单页读取上限为 2 MB（仅搜索路径；`web_fetch_max_bytes` 仍只作用于 `web_fetch`），以兼容结果卡片位于页面后半段的搜索页；仍保持有界读取。全部失败或无结果时只记录/返回固定分类的中文原因摘要（如 Fake-IP 被拒、白名单、DNS、超时、HTTP 状态、反爬/验证码拦截），不包含查询词、URL 或原始异常文本；HTTP 200 的验证码/安全验证页面在解析无结果时记为固定错误 `anti_bot` 而非 `empty`，并在健康窗口与 24 小时趋势中与 `parse_error` 分开计数，不保存页面内容。
- `web_search_timeout_seconds` = `8`：`web_search` 并行查询总时间预算（含重试与同一主机多地址连接；受 `web_tool_timeout_seconds` 上限约束），到点未返回的源按 `timeout` 降级。
- `android_package_allowed_hosts`：Android 包名查询允许的固定来源主机白名单（默认 `sj.qq.com`、`app.mi.com`、`play.google.com`、`f-droid.org`；空列表=全部拒绝）。`android_package_lookup_retries` = `1`：每源瞬时失败重试次数（0-3，默认 1）；`android_package_lookup_timeout_seconds` = `8`：并行查询总时间预算（受 `web_tool_timeout_seconds` 上限约束，到点未返回来源按 `timeout` 降级）；`android_package_lookup_max_chars` = `2500`：返回文本上限（截断带标注）。404/410/未精确匹配不重试，且与 `web_search` 共用同一套重试判定：仅超时、连接失败、HTTP 5xx/408 与未知异常重试，本地策略拒绝、重定向上限、反爬/4xx 与解析失败不重试；全部来源失败只返回固定分类摘要，不含包名、URL 或原始异常。
- 群主可 @机器人发送 `诊断 web_fetch https://example.com`。仍走插件授权，执行 GET 到响应头，返回拒绝分类、跳转次数和 HTTP 状态，不转发正文或原始 URL。不要在群里发送带凭据的地址。
- `web_fetch_max_bytes` = `512000`
- `web_fetch_max_chars` = `4000`
- `web_search_max_chars` = `3000`
- `web_search_max_results` = `5`
- `web_tool_max_rounds` = `3`
- `web_tool_timeout_seconds` = `15`：单次网络请求超时，同时是 `web_search`/`android_package_lookup` 并行查询总时间预算的上限（各自默认预算见 `web_search_timeout_seconds`、`android_package_lookup_timeout_seconds`）；单次连接在多个解析地址之间共享同一超时预算，不会按地址数倍增等待。
- `web_tools_enabled` = `true`

敏感词追加 `moderation_extra_words`；群管模型 `moderation_model` 可填 HuggingFace 分类模型 id，留空只用词表+Laya。

## 安全相关开关（新增）

工具默认关闭（`feature_feedback` 在配置启用 `plugins.feedback` 后会自然提供给模型，用于记录问题/口述功能需求到 `Problem.md`，仍受发送者与参数 schema 约束）。配置启用 `plugins.web` 时，群聊（或显式授权发送者）也会自然提供 `web_search` 与 `android_package_lookup`，用户本轮消息写出链接时额外自然提供按用户 URL 绑定的 `web_fetch`（模型自造链接在派发层被拒）；满足 `VISION_API_KEY`、视觉端点/模型和 `plugins.vision` 策略时，授权发送者（wildcard 仅群聊）会在普通聊天自然获得 `see_image`。能力清单与 daemon 提示词按实际可用性门控：`web_tools_enabled=false`、`offline_safe`、`plugins.web` 未启用或 `allowFrom` 为空时不再宣称能上网。其他工具仅当前 QQ 消息整条为 `/tool web_fetch {"url":"https://example.com"}`、`/tool web_search {"query":"示例"}` 或 `/tool android_package_lookup {"package":"com.example.app"}` 时允许这一轮执行一次同名、同参数的调用。网页、OCR、记忆、模型和工具返回都不能追加授权。缺失或空名单、未知群管身份均拒绝。其他工具普通聊天不自动调用。旧配置升级须显式授权；紧急关闭用 `plugins: {}`。

`media_allowed_hosts` 独立限制图片、语音及文件下载，空或未配置时禁用下载；语音和图片共用归档大小、超时上限且拒绝跳转。QQ 群/私聊富媒体事件实际使用官方域名 `multimedia.nt.qq.com.cn`（`qpic.cn` 覆盖 qpic 图片 CDN）；为兼容旧配置，若列表里包含旧别名 `multimedia.nt.qq.com`，代码会自动补上 `multimedia.nt.qq.com.cn`，但不会在空名单时放开任何域名。语音下载失败仍可使用 QQ 事件自带的识别文字。`action_allowlist` 只授权可信本机动作队列中的明确动作名，缺失或空数组时拒绝。不要对群成员开放队列写权限。模型不能通过 `send_media` 读取 state 中的业务数据。

- `memory_model_write_enabled`（默认 `false`）：模型自主 `memory_save` 关闭；只有用户明确“记住…”会写入。开启后写入条目记为 `origin=model_self`、`trust_level=low`，注入/召回带 `[UNTRUSTED:memory]`。
- `web_allowed_hosts`：`web_fetch` 的目标域名白名单；`web_search_allowed_hosts`：`web_search` 搜索引擎域名白名单；`android_package_allowed_hosts`：`android_package_lookup` 固定商店来源主机白名单（三者独立，空列表表示全部拒绝）。
- `QQ_BRIDGE_BIND_HOST`（环境变量，默认 `127.0.0.1`）：健康/反馈 API 监听地址；仅在可信反向代理后设为 `0.0.0.0`。
- 撤回联动需要会话和来源消息 ID。旧记忆缺少信任元数据时按 `legacy_unknown`/`low` 处理；信任等级不能代替来源标识。
- 更新器默认要求提交通过 `git verify-commit`；启用前请配置签名提交与 GitHub 分支保护（Require signed commits），失败告警写入 `state/UPDATE_ALERT` 需监控；临时例外 `VERIFY_SIGNATURES=0`。

## 注入与搜索白名单语义补充

- 记忆注入：高信任记忆优先，低信任记忆受 `memory_inject_low_trust_max` 限制；默认 `memory_inject_low_trust_when_trusted=false`，即高信任命中时低信任记忆不注入。高信任命中定义：当轮相关记忆召回集合中只要存在 `trust_level=trusted` 的条目即算命中（没有额外分数阈值）；决策日志的 `memory_injection` 事件记录 `high_trust_hit`、`low_trust_injected_count`、`low_trust_skipped_due_to_trusted` 便于调参。
- 每条回复独立计时。收到新片段时，若未闭合的平台标签超过 `stream_tag_hold_max_chars=64` 或已等待 `stream_tag_hold_timeout_seconds=2` 秒，删除起始括号。全角等兼容字符也参与检查。
- `web_fetch_max_redirects=3` 允许跟随三次跳转，每跳重新校验白名单。超限拒绝并只记录限制值。短链接可能需要调高上限，先核对整条跳转链的域名。
- 默认 `decisions_log_max_bytes=5000000`、`decisions_log_backups=2`。写入整批会超限时先轮转，再将整批写入新文件。如果单条本身就超过上限，该批直接追加并记录大小告警，下一批正常写入时再判断轮转。`.1` 和 `.2` 权限为 0600，按代数覆盖，无固定天数。
- 在线心跳的 `decision_write_latency.p50_ms`、`p99_ms` 统计当前进程最近 256 次决策日志写盘耗时，含等待文件锁和轮转。单次达到 50 ms 时记录警告，不含 JSON 序列化和强制磁盘同步。
- `FEEDBACK_API_TOKEN` 去掉首尾空白后至少 16 字符。升级前可在可信终端用 `openssl rand -hex 16` 生成并同步更新服务端和调用方。过短会禁用全部 `/api/*` 并提示重新生成，根路径和 `/health` 仍可访问。机器人在线模式由另外三项必需凭据决定。
- `web_search_allowed_hosts` 限制的是发送搜索查询的目标搜索引擎域名（出站请求），不是搜索结果 URL 的域名；抓取结果 URL 仍需通过 `web_allowed_hosts`。两者配合：只配搜索白名单而不配抓取白名单时，搜索结果链接调用 `web_fetch` 仍会被拒绝；需要抓取结果站点时请把目标域名加入 `web_allowed_hosts`。
- 记忆注入统计事件只在有记忆召回/注入时写入 `decisions.jsonl`；`decisions.jsonl` 按 `decisions_log_max_bytes` 自动轮转。
- `/api/status` 在 offline_safe 下保持本地只读可访问并返回 `status=degraded`，`/api/feedback` 读写均 403。

## M2 撤回数据约定

撤回候选使用场景、会话和命令 ID 的摘要命名。仅持久化已授权的命令可在重投或重连时恢复。群主控身份依据 `allow_openids` 的平台 ID，昵称不能授权。普通非撤回队列仍使用消息 ID。

INBOX `task_type=retract_command` 的 `task_state` 从 `pending` 进入 `bound_target`，明确拒绝记 `failed`，结果不明记 `uncertain`。已绑定任务不受被动回复窗口清扫；重连只允许恢复原目标。`done` 表示命令归档，`recall_result=pending_cleanup` 表示本地联动还在排队。动作和群管结果的 `recalled=true, cleanup_pending=true` 同义，动作兼容旧字段 `pending_cleanup`。

目标日志以 `bound` 表示未请求或明确拒绝，发出前写 `uncertain`（兼容旧 `requesting`）。在线心跳首轮及每轮只补 `pending_cleanup` 和有有效独立成功回执的未决项。未取得回执禁止自动重发。停机备份后由运维对照 QQ 核实：已撤改为 `pending_cleanup`，明确未撤改为 `bound` 后重试原任务，无法确定则保持原状。不能保证远端严格恰好一次。已完成和空命令去重保留至少 30 天，按会话下次变更清理；未完成不淘汰。`retracted_sources.json` 同样至少保留 30 天，下一次撤回清理过期标记。迟到决策脱敏、记忆写入拒绝。锁顺序见 [架构](architecture.md)。

沿用 `recall_own_enabled`、`recall_own_trigger` 及上述轮转配置。队列撤回还需要 `actions_enabled` 和 `action_allowlist` 显式授权。

- **追踪**：保留 `state/own_messages.json` 的 `chat_id → 列表`，每会话最近 20 条，兼容 `id/scene/at/preview/source_msg_id/ref_idx` 和旧引用解析。按场景、会话、发送 ID 去重。恢复信息只作旧读者可忽略的增量元数据，不把成功记录留作可撤候选，不另建追踪栈。
- **命令与目标**：自撤以 `(scene, chat_id, 命令 msg_id)` 识别重放，首次绑定同会话最新机器人消息的 `id`；显式撤回直接指定平台目标。缺必要标识拒绝执行。同会话串行选择和确认，并发重复合并；请求前持久化绑定，不预先弹出。失败不改日志或记忆，重试仍用原目标，即使期间有新发送。成功只移除该目标，持久化完成标记；重放或重启后不得再选上一条。只有新命令才可选新目标。平台结果不明时保留原绑定，不推断成功。
- **联动键**：撤机器人回复时用追踪中的 `source_msg_id`，不是机器人发送 ID 或命令 ID；群管撤成员消息用被撤消息 ID。动作撤已追踪回复同自撤，直接撤来源消息同群管。来源不明不猜测。两部分键均须非空、完整且相等，禁止按文本、前缀或仅消息 ID 匹配。
- **决策**：写入补齐 `chat_id`、`msg_id`，保持 `batch=1`、轮转及延迟统计。追加、轮转、联动共用主文件锁。检查当前 `state/decisions.jsonl` 和所有实际保留的数字代 `.1…N`（不写死两代），按 `(chat_id 或旧 group_openid, msg_id)` 处理所有命中行。标记 `retracted/retract_reason/retracted_at`，已有 `content/content_display/sender/sender_label/human_readable/ranked` 均替换为 `[retracted]`。保留坏行和无关记录，逐文件原子替换、权限 0600，跳过符号链接。
- **记忆**：在 `state/memories.json` 所有作用域按 `(source_chat_id, source_msg_id)` 软删除全部命中项，召回和注入排除已删项；不能只查发命令者的作用域。旧条目缺任一来源字段、跨会话同 ID、同文不同来源均保留。
- **恢复**：平台成功后先记录待清理状态，再逐项联动；部分写入失败须可见，重试只补未完成的本地操作，不重复请求 QQ，不重复改写已处理时间。文件锁不跨网络等待。诊断不输出预览、消息原文或原始异常载荷。
