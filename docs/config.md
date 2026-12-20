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

### members_*

- `members_list_max` = `100`
- `members_max_pages` = `3`
- `members_tool_enabled` = `true`

### memory_*

- `memory_bind_openid` = `true`
- `memory_enabled` = `true`
- `memory_inject_limit` = `8`
- `memory_inject_recent` = `3`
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

- `web_fetch_max_bytes` = `512000`
- `web_fetch_max_chars` = `4000`
- `web_search_max_chars` = `3000`
- `web_search_max_results` = `5`
- `web_tool_max_rounds` = `3`
- `web_tool_timeout_seconds` = `15`
- `web_tools_enabled` = `true`

敏感词追加 `moderation_extra_words`；群管模型 `moderation_model` 可填 HuggingFace 分类模型 id，留空只用词表+Laya。
