# QQ 桥

让 QQ 官方机器人在群里像真人群友一样聊天：该回的回，不该插话时沉默。

## 做什么

- 自然接话：本地小模型判断该不该接话（不烧 API 钱），DeepSeek 生成回复；喊名字、@她会回，别人聊得正热闹时不抢话、不抢答 @ 别人的消息
- 记得事：群友的喜好、约定、梗都记得住，记错了能改，同昵称不同人不会串记
- 上网查证、看图、发表情包/语音/卡片、定时提醒、引用回复
- 群管：是管理员时撤回不当发言并提醒；不是管理员绝不装管理员，私聊不提管理员
- 自我反馈：缺功能或出错时自己记下来转达主人；API 故障单独落日志

## 快速开始

1. 在 QQ 开放平台创建机器人，拿到 AppID / AppSecret；准备 DeepSeek API key
2. 复制 `.env.example` 为 `.env` 填密钥，按需改 `config.json`（人设、别名、开关）
3. 运行 `bash start.sh`，日志出现 `gateway READY` 即上线（看门狗保活、自动更新回滚开箱即用）

要求：Linux、Python 3.11+，本地判断模型建议内存 2GB 以上。

## 配置在哪

- 密钥只在 `.env`（不进仓库）；其余参数全在 `config.json`，每个参数都真实生效，插件开关在 `plugins.<名字>.enabled`
- 细节见 [docs/config.md](docs/config.md)

## 常见问题

- **她不回话**：先看 `logs/bridge.log` 有没有 `gateway READY`；群里没 @ 她、没喊别名时她本来就可能沉默，这是设计
- **喊名字没反应**：别名在 `config.json` 的 `bot_aliases`，记忆里学到的新称呼也会自动生效
- **看图说看不到**：没配视觉接口时她会如实说看不到，配置见 docs/config.md 的视觉段
- **群管撤回没生效**：她必须是该群管理员（群主在 QQ 客户端手动设置），普通成员时她不会撤、也不会警告
- **更新后起不来**：自动更新健康检查失败会自动回滚旧版，看 `logs/updater.log`

## 文档

- [架构](docs/architecture.md) · [配置](docs/config.md) · [插件](docs/plugins.md)
- [记忆](docs/memory.md) · [反馈与 API 故障](docs/feedback.md) · [功能细节](docs/features.md)
