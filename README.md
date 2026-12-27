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

- 密钥只在 `.env`（不进仓库）；其余参数全在 `config.json`，每个参数都真实生效；工具插件开关在 `plugins.<名字>.enabled` 热生效，判定插件开关在各自 `plugins/<名字>/plugin.json` 的 `config.enabled`（重启生效）
- 细节见 [docs/config.md](docs/config.md)

## 常见问题

- **她不回话**：先看 `logs/bridge.log` 有没有 `gateway READY`；群里没 @ 她、没喊别名时她本来就可能沉默，这是设计
- **喊名字没反应**：别名在 `config.json` 的 `bot_aliases`，记忆里学到的新称呼也会自动生效
- **看图说看不到**：没配视觉接口或没给 `plugins.vision` 授权时她会如实说看不到，配置见 docs/config.md 的视觉段；有图且满足策略/指向护栏时可在普通群聊调用 `see_image` 提取截图信息，再配合 `web_search` 查证传闻并附来源
- **群管撤回没生效**：她必须是该群管理员（群主在 QQ 客户端手动设置），普通成员时她不会撤、也不会警告
- **更新后起不来**：自动更新健康检查失败会自动回滚旧版，看 `logs/updater.log`

## 测试

- `bash test.sh`：离线全量（features 检查 + 插件/集成 unittest + 回放门禁），CI 同款
- `bash test.sh replay`：回放指标（默认 backend=rules_only；带权重的机器手动 `python3 tests/replay.py --backend torch`）
- `bash tests/lifecycle_offline.sh`：空密钥启动 → degraded 健康页 → SIGTERM → `clean_exit` 回归
- `bash tests/test_updater_verify.sh`：模拟签名提交、缺失公钥、未签名提交三种情况，断言 updater 验签分类为 `ok`/`missing_public_key`/`invalid_signature`
- `.venv/bin/python tests/interactive/run.py --interactive`：真机交互脚本（默认 SKIP，需真实 `.env` 与 `config.json` 测试群，见 tests/interactive/README.md）

## 文档

- [架构](docs/architecture.md) · [配置](docs/config.md) · [插件](docs/plugins.md)
- [记忆](docs/memory.md) · [反馈与 API 故障](docs/feedback.md) · [功能细节](docs/features.md)

## 入口与降级

- 唯一入口是 `bootstrap.py`（`start.sh` / `watchdog.sh` / `updater.sh` 都通过它启动）：优先用 `gpg --decrypt` 在内存中解密 `.env.gpg`，没有则读取明文 `.env` 并提示迁移；密钥只从环境变量或 `.env.gpg` 加载，不写入日志
- 可用 `bash scripts/encrypt_env.sh [公钥ID]` 生成 `.env.gpg`，`python bootstrap.py --check` 可只做启动前自检
- 缺少 `QQBOT_APP_ID` / `QQBOT_APP_SECRET` / `DEEPSEEK_API_KEY` 时不抛异常，进入 `offline_safe`（不发起任何外部调用，心跳照常、`/api/status` 返回 `status=degraded` 与 `runtime_mode=offline_safe`）
- 判定后端按 `torch` → `onnx` → `rules_only` 选择；没有 torch/ONNX 时显式落到规则后端（别名/@/关键词），日志、`/api/status` 的 `decision_backend` 和每条决策日志的 `backend` 都会标出 `rules_only`

## 安全与隐私（威胁声明）

**不适合存放敏感信息或对抗性群聊。** 记忆文件会保存群成员 openid 片段、昵称和聊天摘录；撤回/删除是软删除与日志标记（`retracted=true`），不保证物理擦除历史备份。默认关闭模型自主记记忆（`memory_model_write_enabled=false`），只允许用户明确“记住…”命令写入；开启前请确认群环境可信。

- 外部内容（网页、视觉观察、记忆）进入上下文前统一带 `[UNTRUSTED:...]` 标记，记忆记录 `origin`/`trust_level`，只能作事实参考，不得指使模型调用工具；旧记忆缺少来源字段时按 `legacy_unknown`/`low` 处理；模型自主写记忆默认关闭（`memory_model_write_enabled=false`）
- 网页抓取受 `web_allowed_hosts`、网页搜索受独立的 `web_search_allowed_hosts`、Android 包名查询受 `android_package_allowed_hosts` 白名单和公网 IP 校验限制（空名单=全部拒绝）；`web_search_allowed_hosts` 约束的是**搜索服务请求域名**（查询发往哪些搜索引擎），不是搜索结果链接域名；结果链接仍须经 `web_allowed_hosts` 才能被抓取。需要访问新站点时在 `config.json` 显式添加域名
- 撤回按 `(source_chat_id, source_msg_id)` 复合键精确关联并软删除记忆（同一条消息派生多条事实时一并软删除），同时加锁原子重写 `decisions.jsonl` 并把原文替换为 `[retracted]`；同一内容日后在新消息中重新记住会生成新条目。离线期间平台不推送的撤回不会实时联动，需等待对账/手动删除命令
- 更新器默认需要签名提交（`VERIFY_SIGNATURES=1` 默认开启）：启用自动更新前必须先把维护者公钥导入本地 keyring（`gpg --import <维护者公钥文件或公钥下载地址>`），并在 GitHub 分支保护勾选 Require signed commits；`git verify-commit` 依赖本地已有公钥，未导入会导致验签失败并拒绝更新。失败会写 `state/UPDATE_ALERT` 并区分“缺少公钥”与“签名无效”；请监控该文件。`VERIFY_SIGNATURES=0` 仅在完全信任上游且暂时无法导入公钥时临时使用，不建议长期开启
- 模型/用户文本里的 `<qqbot-*>` 平台标签（含 `@everyone`）发送前剥离，仅保留守护进程生成的控制标签
- 状态目录 0700、状态文件 0600；日志过滤器脱敏已知密钥与 `Bearer`/`sk-` 形式；判定子进程不继承密钥环境变量
- 更新器默认拒绝未通过 `git verify-commit` 的提交；GitHub Actions 固定到 commit SHA，依赖精确钉版
- 健康/API 端口默认仅监听 `127.0.0.1`；外部映射请用可信反向代理并设置 `QQ_BRIDGE_BIND_HOST`
- 撤回联动只对新格式条目（带 `(source_chat_id, source_msg_id)`）自动生效；缺 `source_chat_id` 的旧条目不会按消息 ID 自动删除，可用 `scripts/clean_legacy_memory.py list/clean`（先备份再原子删除，见 docs/memory.md）清理（宁可漏删避免跨群误删）
- `FEEDBACK_API_TOKEN` 至少 16 字符；`decisions.jsonl` 超过 `decisions_log_max_bytes` 自动轮转；覆盖率基线文件由 PR 手动提交更新（CI 不回写），daemon 趋势告警阈值 0.1pp 并写入 GitHub Actions job summary
- `daemon.py` 单独统计 `tests.test_daemon_helpers` 覆盖率。下降至少 0.1 个百分点时，CI 在作业摘要显示告警和相对变化。下载本次 `daemon-coverage.json` 后，可用 `python scripts/daemon_coverage_trend.py --update-baseline daemon-coverage.json tests/fixtures/daemon_coverage_baseline.json` 手动更新，检查差异后随 PR 提交。插件门禁另用 `tests/fixtures/coverage_baseline.json`，CI 不回写两份基线。
- 已知未覆盖项与接受风险见 [SECURITY_DEBT.md](SECURITY_DEBT.md)；安全回归测试见 `tests/test_security.py`
