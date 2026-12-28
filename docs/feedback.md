# 反馈与 API 故障

两条渠道严格分流，永不混队列：

## feature_feedback（问题/功能需求 → Problem.md）

机器人被问想要什么功能、发现缺能力/出错，或前台群友/主人明确口述要制作什么功能时，先思考需求，再调用：
`feature_feedback(kind, title, detail, reason, priority)`。

- 写入本地工作区 `Problem.md`（默认相对 `state/` 的上级目录，即仓库根）与 `state/feedback.jsonl` 队列（status=new，带来源与发言人短码）
- 同标题近似去重、每小时限频；`Problem.md` 只记录脱敏摘要，不写完整 openid、原始消息或凭据
- 特色格式：`### [ ] fb-xxxxxxxx — [P1][feature] 标题`，附状态/时间/来源/详情/理由/验收修复；修复后把 `[ ]` 改 `[x]`、状态改 `done` 并补补丁与测试结果
- 自治巡检计划任务会优先读取 `Problem.md` 待处理条目，做针对性彻底修复
- 修复后提醒：`Problem.md` 条目标为 `done` 后，后台会发一条简略提醒（含标题短句与反馈编号）；能找到原委人时群聊 `@` 原委人/私聊直接发，找不到原委人时广播给已知全部会话。同一会话的多条提醒会合并为一条（单条最多 `feedback_notify_max_per_message` 个编号，其余下轮再发），每个会话每小时最多 `feedback_notify_max_chat_per_hour` 条，避免集中修好时刷屏。完整会话目标只保存在私有 `state/feedback_targets.json`（0600），广播从已登记群/私聊会话与已保存反馈目标收集（不把 union id 当发送目标），已通知状态与哈希限速记录在 `state/feedback_notify.json`（不含原始会话目标），日志不记目标/正文，升级时不补发历史已完成条目。每轮（包括没有待发条目的空闲轮次）都会向该文件 `observability` 写入固定白名单计数（`messages_sent`/`merged_messages`/`merged_entries`/`delayed_entries`/`delayed_per_message`/`delayed_rate_limit`/`chats_sent`/`chats_failed`/`entries_sent`/`entries_failed`/`skipped_no_recipient`）以及递增的 `runs`/`updated_at`，空闲轮次计数全零且不刷日志；有活动（含仅跳过无接收方条目）时输出一行 `feedback_notify summary ...` 结构化日志；`delayed_*` 为本轮因单消息上限或每会话每小时上限而延迟的去重反馈编号数（延迟不消耗重试，恢复后照常送达）。守护只读取白名单计数写入 `latest.json` 的 `observed.feedback_notify`，自治巡检简报展示在 `反馈通知观测` 字段，不含目标标识、标题或正文。
- 不是实时直达：机器人不承诺马上完成，不编造已修好；连接器 API（`GET /api/feedback`、`POST /api/feedback/ack`）仍可读写 `state/feedback.jsonl`

## api_issue_log（API 哪里坏了 → 官方）

DeepSeek 与 QQ 官方调用失败记 `state/api_issues.jsonl`：source、带时区时间戳、http_status、分类（服务故障 vs 调用侧）、脱敏 error_body、request_id（DeepSeek x-request-id / QQ X-Tps-trace-ID）、截断的触发上下文、模型。不记密钥。

- DeepSeek 服务故障自动邮件 `api-service@deepseek.com`：收件人严格白名单（`api_issue_email_recipients`），同类去重合并、每小时上限，SMTP 走 `.env` 的 `API_ISSUE_SMTP_*`，未配置只落日志
- QQ 官方问题不发邮件，留日志供主人走开发者社区/工单带 trace-id 投递
- 群里骂 API 挂了且近 30 分钟确有服务故障记录时她认账不硬洗；无证据不乱认
