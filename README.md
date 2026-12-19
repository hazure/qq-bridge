# QQ 桥

QQ 官方机器人桥：本地小模型判断要不要接话，DeepSeek 生成回复，让机器人在群里像真人群友一样自然聊天——该回的回，不该插话时沉默。

## 功能

- 本地判断：Laya 多语言模型本地推理决定是否回复，不烧 API 钱；喊别名、疑问句直接回复
- 防抢答：@ 了别人的消息不插嘴，上下文标注每条消息是对谁说的
- 防复读：与最近回复太像的生成直接丢弃
- 撤回自己消息：群里 @ 机器人说「撤回」即可，只撤自己的
- 长期记忆：机器人自己记事（回复带 `[记住:...]` 标记自动存），群友也可以 @ 它说「记住xxx」；按群/用户存 `state/memories.json`，去重、限量、过期清理，回复时自动带上相关记忆
- 自我禁言：机器人输出 `[禁言:分钟]` 或群友 @ 它说「闭嘴10分钟」，期间完全静默（@ 也不回），到期自动恢复，主人说「解除禁言」可提前解除
- 上网工具：DeepSeek function calling 接 `web_search`（免 key 搜索）/ `web_fetch`（抓网页正文），学术/事实问题查证再答；只允许公网 http/https，防内网 SSRF，超时/大小/轮次都有限制
- 群管监控：每条群消息过敏感检测（敏感词表 + 可选 TinyBERT 类分类模型 + 本地 Laya 判断层），命中直接撤回该成员消息并提醒，豁免回复判断；主人/白名单不撤，同人限频，记录在 `state/moderation.jsonl`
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

记忆/禁言/上网/群管各有开关和上限（`memory_*`、`silence_*`、`web_*`、`moderation_*`）。
群管模型可替换：`moderation_model` 填任意 HuggingFace 文本分类模型 id（如 TinyBERT 中文分类模型，留空则只用词表+Laya），`moderation_threshold` 为命中阈值（默认 0.85，保守防误杀），`moderation_extra_words` 追加敏感词。
