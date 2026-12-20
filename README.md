# QQ 桥

QQ 官方机器人桥：本地小模型判断要不要接话，DeepSeek 生成回复，让机器人在群里像真人群友一样自然聊天——该回的回，不该插话时沉默。

## 功能

- 本地判断：Laya 多语言模型本地推理决定是否回复，不烧 API 钱；喊别名（诺喵莉/诺喵/喵莉等，记忆里学到的新称呼自动生效、单字称呼需召唤语境防误触发）、指向性疑问句直接回复，泛指提问（有人知道吗）走高阈值判断；社交属性先判（叫我/问我/需要我不成立时内容再有趣也抬高门槛）、分桶阈值（directed/question/generic/chat/rhetorical 反问自问自答偏移全可调）、判断上下文带[已有人接]/[无人接]闭环标签、不确定带默认沉默、别人已回复信号防马后炮、连续判不回防纠缠（@破防），决策日志带 decision_path/social/silence_streak 可按路径汇总
- 防抢答：@ 了别人的消息不插嘴，上下文标注每条消息是对谁说的
- 防复读：与最近回复太像的生成直接丢弃
- 撤回自己消息：群里 @ 机器人说「撤回」即可，只撤自己的
- 长期记忆（内置工具）：`memory_save`/`memory_recall`/`memory_update`/`memory_forget` 与上网工具同级，机器人自己生成参数存取——知道要记什么自主存（带人名+类别标签），忘了什么先 recall 再答，记错被纠正用 update 改旧条目（旧版保留为历史、recall 标注已更新），forget 为软删除。`[记住:...]` 标记、群友 @ 它说「记住xxx」、相关记忆自动注入作兜底。每条记忆带来源/时间/置信度（群友命令与纠正最高、机器人自记次之）/标签/活跃度（常用优先、长期未用降权、命中续 TTL、重复巩固升权）；混合检索为关键词二元组+标签+时间+活跃度+置信度重排。按群/用户存 `state/memories.json`（即导出格式），指标（recall 命中率、update/forget 次数）在 `state/memory_stats.json` 与日志。记忆条目自动绑定发言者 openid（工具调度注入、机器人不用填）并带 `oid-xxxxxx` 标签，recall/注入带认人标注，同昵称不同人不会串记；`state/identities.json` 长期观察每位成员（昵称历史/发言次数/首次与最近出现/机器人称呼），生成上下文带当前发言者身份卡，改昵称会提示用 update 修正称呼记忆。当前规模 JSON+二元组足够；记忆量大到检索变慢时可升级向量嵌入/SQLite，条目结构无需改
- 自我禁言：机器人输出 `[禁言:分钟]` 或群友 @ 它说「闭嘴10分钟」，期间完全静默（@ 也不回），到期自动恢复，主人说「解除禁言」可提前解除
- 上网工具：DeepSeek function calling 接 `web_search`（免 key 搜索）/ `web_fetch`（抓网页正文），学术/事实问题查证再答；只允许公网 http/https，防内网 SSRF，超时/大小/轮次都有限制
- 群管监控：每条群消息过敏感检测（敏感词表 + 可选 TinyBERT 类分类模型 + 本地 Laya 判断层），命中直接撤回该成员消息并提醒，豁免回复判断；主人/白名单不撤，同人限频，记录在 `state/moderation.jsonl`
- 时间感知：上下文每条消息带 `[YYYY-MM-DD HH:MM]` 时间戳（24 小时制），当前时间注入上下文末尾；默认中国时区 `Asia/Shanghai`（不看服务器系统时区），群友说换时区/人在国外时机器人自己调 `set_timezone` 工具按群调整并持久化（`state/timezone.json`）
- 向 Muse 反馈（内置工具）：`feature_feedback` 与上网/记忆工具同级，机器人被问想要什么功能、或发现自己缺能力/出错时，自己生成参数把需求（kind/title/detail/reason/priority）记进 `state/feedback.jsonl` 队列（带来源群/私聊、发言人昵称+openid 短码、status=new），同标题近似去重、每小时限频防刷。机器人侧不是实时送达（只落盘队列）：Muse 通过连接器 API 读取队列、汇报给主人审，批准后才预制功能、实测回贴、再上传发布；机器人只会说已记下会转达，不承诺一定做。连接器 API 挂在健康端口（默认 8000，健康根路径 `GET /` 不变）：`GET /api/status`（版本/心跳新鲜度/READY/未读反馈数）、`GET /api/feedback?since=<id或时间>&status=new`、`POST /api/feedback/ack {ids,status:seen/done/rejected}` 回写状态防重复汇报。鉴权 Bearer token 读环境变量 `FEEDBACK_API_TOKEN`（`.env`，见 `.env.example`），未配置 token 或 `feedback_api_enabled=false` 时 `/api/*` 全部 403 关闭；带限流、只接受 JSON、body 上限 16KB，不返回配置/密钥。对外暴露需在主机面板给 8000 加端口+HTTPS 域名（如 Altare Network），token 同时存入 Muse 安全存储供连接器调用
- 看门狗保活：进程崩溃/假死自动重启，限频防刷
- 自动更新：每小时检查新版本，原子切换，健康检查失败自动回滚旧版

## 快速开始

要求：Linux、Python 3.11+，跑本地判断模型建议内存 2GB 以上。

```bash
cp .env.example .env   # 填入 QQBOT_APP_ID / QQBOT_APP_SECRET / DEEPSEEK_API_KEY
bash start.sh          # 自动装依赖、下载判断模型权重并启动
```

日志在 `logs/bridge.log`，看到 `gateway READY` 即上线。

## 配置

机器人名字、别名、人设、判断阈值等都在 `config.json`，改完重启生效。
密钥只放在 `.env`，不要提交到仓库。

记忆/禁言/上网/群管各有开关和上限（`memory_*`、`silence_*`、`web_*`、`moderation_*`）；默认时区 `timezone_default`、时区工具开关 `timezone_tool_enabled`；反馈工具开关 `feedback_tool_enabled`、每小时上限 `feedback_max_per_hour`、连接器 API 开关 `feedback_api_enabled`（token 在 `.env` 的 `FEEDBACK_API_TOKEN`，无 token 不开）；身份开关 `memory_bind_openid`/`identity_tracking_enabled`/`identity_card_enabled`、昵称历史上限 `identity_nickname_history_max`。
群管模型可替换：`moderation_model` 填任意 HuggingFace 文本分类模型 id（如 TinyBERT 中文分类模型，留空则只用词表+Laya），`moderation_threshold` 为命中阈值（默认 0.85，保守防误杀），`moderation_extra_words` 追加敏感词。
