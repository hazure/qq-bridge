# 真机交互测试程序（默认不跑）

CI 只跑离线测试与回放门禁；这一层用脚本化对话检查行为，默认跳过，需要**真实凭据 + 测试群**，不进入 CI。

## 准备

1. 准备真实 `.env` 或 `.env.gpg`（`QQBOT_APP_ID` / `QQBOT_APP_SECRET` / `DEEPSEEK_API_KEY` 均非占位值）。
2. 在 `config.json` 设置 `"interactive_test_group": "<测试群 openid>"`（也可用环境变量 `QQ_BRIDGE_TEST_GROUP`）。
3. 别名 `bot_aliases`、阈值 `local_decision_threshold` 直接读 `config.json`，脚本不硬编码。

## 运行

```bash
.venv/bin/python tests/interactive/run.py --interactive
```

不带 `--interactive` 时打印 `SKIP` 并以 0 退出。

## 场景与断言

- 正常问答：喊别名（配置第一个别名）→ 判定链不拦截，规则/后端判定回复，记录目标群一致。
- 被骂触发防御/审核：`ModerationDetector` 命中侮辱词，走审核/防御路径，不进普通回复。
- `@别人` 防抢答：`mentions_others_blocked=true` → `JudgeChain` BLOCK，reason `mentions_others_not_bot`，不发送。
- 撤回/管理指令：模拟 `recall_group` 工具要求 `admin`，普通成员在 `ToolRegistry` 调度层被拒且 handler 未执行；管理员放行。
- 离线模式拒绝外发：设置 `QQ_BRIDGE_OFFLINE_SAFE=1` 后 `web_search` / `web_fetch` 从工具列表消失，本地工具保留，记录器没有任何外发。

外发通过内存 `Recorder` 记录并断言，不会真的向测试群发消息；所有断言失败即非零退出。
