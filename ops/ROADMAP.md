# QQ 桥自愈守护与持续改进路线

## 已部署的守护原则

- 每分钟由 systemd timer 执行 `qq-bridge-guardian.service`。
- 只读检查：systemd 服务状态、进程 PID、心跳新鲜度、网关就绪、本机 HTTP 健康端点、增量日志计数、OpenChamber 服务与 HTTP、系统日志新增 warning 计数。
- 报告落在持久盘 `/home/hazure/.local/state/qq-bridge-ops/`：`latest.json`、`history.jsonl`、按需生成的 `work_orders.jsonl`；不保存原始消息、openid 或凭据。
- 自动修补仅执行 systemd 重启/启动：单服务冷却 120 秒、每小时最多 10 次、连续 2 次失败暂停 600 秒，写回滚说明和事后心跳/HTTP 验证。不改业务代码，不改 state/inbox/outbox 内容。
- 日志 traceback、API/发送/队列异常只生成待复核工单，不会因单条日志直接杀进程。
- 旧自动更新器 `updater.sh` / `watchdog.sh` 受持久禁用开关拦截；本机 `qq-bridge.service` 直接运行 `bootstrap.py`，无定时拉取服务。升级需人工确认后开启。

## 自治巡检与自动触发

- 计划任务 `qq-bridge roadmap autopilot` 使用 `cron = */30 * * * *`，每 30 分钟运行一次模型自治巡检（手动/异常触发仍由同一检查脚本处理）。
- `qq-bridge-autonomy.timer` 每分钟调用 `autonomy_check.py --peek` 做轻量门禁兜底（不产生界面跳过提示、不消耗冷却）。
- 门禁冷却与周期均为 30 分钟（`INCIDENT_COOLDOWN=1800`、`PROBLEM_COOLDOWN=1800`、`AUTONOMY_REVIEW_INTERVAL` 默认 1800 秒），仅在计划任务缺失或超过 30 分钟未巡检时补触发隔离工作树中的模型任务。
- 模型每次触发必须自行只读检查 `logs/daemon.log`、`state/crash.log`、守护报告和代码，自主思考未来该加什么、修什么、补什么；将建议写入持久 `BACKLOG.md`、处理记录写入 `ROADMAP_PROGRESS.md`、改动补丁保存到 `patches/`。禁止外泄用户标识、消息正文和凭据，禁止直接修改线上目录/状态/服务。

## 自治维护授权与自动部署

- 用户已明确授予自治维护全权：自维护任务可在隔离工作树本地提交、推送远程临时分支、创建 PR、核对 CI 后合并 PR 及清理临时分支。
- 自维护代码基线为远端 `production` 分支；`qq-bridge-autodeploy.timer` 每分钟检查 `origin/production`，有变更时自动 fast-forward 线上 `/home/hazure/qq-bridge`、重启 `qq-bridge.service` 并验证心跳、网关就绪与 HTTP；失败自动回滚并记录 `deploy_state.json` / `blocked_sha`，后续不重复部署同一失败 SHA。
- 边界：拒绝在线上工作区有跟踪文件修改时覆盖；禁止 force push main/production；禁止提交敏感数据/原始日志/凭据；合并前必须有测试证据；失败/风险高时保留 PR/补丁，不强行合并。

## 持续改进队列（初始种子，可被模型 BACKLOG 扩展）

1. 自动修复工单执行器：在隔离 worktree 中让独立编码 agent 复现工单、先写测试、提交签名修复并产出评审记录；不得直接编辑线上运存盘工作区。
2. 将 `latest.json` 的分钟级健康趋势接入轻量状态页或通知消费者，告警去重。
3. 增加端到端回复经 QQ 字符集/脱敏回归，以及检索/识图失败场景的自愈测试。
4. 维护 personas 与群聊记忆机制的后续校准（以真实群聊反馈驱动）。
5. 每次发布前运行完整 `bash test.sh` 与回放门禁，并保留 Termux/Linux CI 证据。

项目维护约定：用户要求持续前进时，每轮优先解决最新未闭环的健康工单，其次推进本队列，不重复已完成的发布记录。所有代码修改必须在干净隔离分支验证；禁止自合并和未脱敏日志输出。
