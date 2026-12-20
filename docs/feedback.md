# 反馈与 API 故障

两条渠道严格分流，永不混队列：

## feature_feedback（想要什么 → 主人审）

机器人被问想要什么功能、或发现自己缺能力/出错时，调用 `feature_feedback(kind, title, detail, reason, priority)` 记进 `state/feedback.jsonl`（status=new，带场景与发言人短码）。同标题近似去重、每小时限频。不是实时送达：主人侧通过连接器 API 读队列、审批准后才开发，机器人只说「已记下会转达」，不承诺一定做。

连接器 API 挂健康端口（默认 8000）：

- `GET /api/status`：版本/心跳/READY/未读反馈数/今日 token 账本
- `GET /api/feedback?since=<id或时间>&status=new`
- `POST /api/feedback/ack {ids, status:seen|done|rejected}`

鉴权 Bearer token 读 `.env` 的 `FEEDBACK_API_TOKEN`；未配置或 `feedback_api_enabled=false` 时 `/api/*` 全部 403。限流、只收 JSON、body 上限 16KB、不返回配置/密钥。

## api_issue_log（API 哪里坏了 → 官方）

DeepSeek 与 QQ 官方调用失败记 `state/api_issues.jsonl`：source、带时区时间戳、http_status、分类（服务故障 vs 调用侧）、脱敏 error_body、request_id（DeepSeek x-request-id / QQ X-Tps-trace-ID）、截断的触发上下文、模型。不记密钥。

- DeepSeek 服务故障自动邮件 `api-service@deepseek.com`：收件人严格白名单（`api_issue_email_recipients`），同类去重合并、每小时上限，SMTP 走 `.env` 的 `API_ISSUE_SMTP_*`，未配置只落日志
- QQ 官方问题不发邮件，留日志供主人走开发者社区/工单带 trace-id 投递
- 群里骂 API 挂了且近 30 分钟确有服务故障记录时她认账不硬洗；无证据不乱认
