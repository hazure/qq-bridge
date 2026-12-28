# 生产部署与自动应用

QQ 桥的生产代码分支是 `production`，线上运行目录为 `/home/hazure/qq-bridge`。

## 自治维护到线上生效的完整链路

1. 自治巡检在独立的 OpenChamber 工作树中基于 `origin/production` 修复问题、补测试并提交。
2. 推送到 `ai-autopilot/<slug>-<timestamp>` 临时分支，使用 `gh` 创建目标分支为 `production` 的 PR。
3. 测试与 CI 通过、风险可控后合并 PR，并清理临时分支。
4. `qq-bridge-autodeploy.timer` 每分钟运行 `deploy.py`：
   - fetch `origin/production`；
   - 确认线上没有被修改的跟踪文件，且目标提交是当前 HEAD 的后代；
   - fast-forward 到最新 production；
   - 重启 `qq-bridge.service`；
   - 轮询验证 systemd active、心跳 PID/新鲜度、网关就绪和 `GET /` HTTP 200；
   - 成功则更新 `deploy_state.json` 与 `deploy_history.jsonl`；
   - 失败则 `git reset --hard` 回滚到上一提交、重启旧版本并验证，记录 `blocked_sha` 防止同一坏版本反复重试。
5. 自动部署失败后，巡检任务读取 `deploy_state.json` 优先修复并提交新的 PR。

## 安全边界

- 线上目录存在未提交的跟踪文件修改时拒绝自动部署，避免覆盖用户工作。
- 仅允许 fast-forward，不做破坏性覆盖；拒绝 force push。
- 只提交代码/文档/测试，不提交 `state/`、日志、`Problem.md`、`.env` 或本地技能目录。
- 自动部署的记录不包含用户消息、openid 或凭据。

## 网络连通性容错

GitHub 的 `github.com` 解析地址在当前网络可能不可达；`deploy.py` 会通过可达的 GitHub API 元数据发现并探测可用 HTTPS edge IP，缓存到 `github_edge_cache.json`。探测不再只看首页 `HEAD /`，而是按远端仓库路径请求 git smart-HTTP 的 `/<owner>/<repo>.git/info/refs?service=git-upload-pack`（200/401/403 视为可达，单次探测超时 2 秒），避免把首页可通但 git fetch 卡死的边缘 IP 选入缓存。未通过 git 探测的默认种子 IP 不会以“已验证”身份写入缓存；独立探测全失败时清空缓存，下一轮继续重新发现。

fetch 会按环境变量指定 IP、已验证缓存/新探测 IP、仓库本地与全局 git 配置中现有 `github.com` 解析 IP 的顺序去重尝试，使用 `git -c http.curloptResolve=...` 单次覆盖，因此缓存被清空时仍可回退到当前仍可用的已配置 IP。fetch 内部发现不会直接改写既有边缘缓存；只有 fetch 成功后才把可用 IP 提升到缓存首位并剔除失败过的 IP。全部候选失败时保留既有缓存/配置与 last-known-good 不回退，删除任何失败细节中的 IP 后只返回固定错误分类，并交由连续失败计数与告警阈值处理。

fetch 成功后，`refresh_resolve_config()` 会检查仓库本地与全局 `http.curloptResolve` 是否已指向本次可用 IP；仅当不存在活跃 `git` 进程且对应配置锁不存在时，才使用 `--replace-all` 刷新对应范围。活跃 `git` 进程检测同时匹配 `git` 与 `git-*` 辅助进程（如 `git-remote-http`/`git-remote-https`/`git-upload-pack`，内核截断后的 `comm` 及 `cmdline` 可执行文件名都会检查）。`git()` 在独立进程组中运行，超时时按进程组强制清理主进程与遗留 helper 子进程，避免孤儿 `git-remote-*` 进程干扰锁判断。存在活跃 `git` 进程、锁文件或更新失败时跳过/记录固定分类，不改写受保护配置（陈旧全局锁仍由下方显式清理流程处理）。该刷新结果以固定分类写入状态与历史，不包含 IP、路径或 git 输出。

为避免把偶发网络抖动与部署失败混在一起，`deploy_state.json` 额外记录脱敏的 fetch 健康字段：

- `consecutive_fetch_failures`：连续 fetch 失败次数，任一成功 fetch 清零；
- `last_success_check_at`：最近一次成功 fetch 的时间戳；
- `last_error`：仅保存固定分类（如 `timeout`、`network`、`dns`、`auth`、`tls`、`not_found`、`missing_remote_ref`、`fetch_failed`），不保存原始边缘 IP、URL 或 stderr 细节；
- `fetch_alert`：`state` 在 `ok`/`watching`/`alerted`/`recovered` 之间流转，连续失败达到阈值（默认 3 次）时进入 `alerted` 且仅在首次升级时写 `alerted_at`，后续失败只累加计数；成功 fetch 后清零并记录 `recovered_at`/`recovered_from`，下一次新失败重新开始计数。告警状态会出现在自治巡检简报的自动部署状态中，`deploy_history.jsonl` 也记录脱敏后的 `fetch_failures` 与 `fetch_alert` 状态；
- `fetch_edge`：仅白名单计数/布尔/固定分类（`attempts`、`failed_attempts`、`configured_candidates`、`fresh_discovery`、`cache_preserved`、`resolve_refresh`、`resolve_refresh_reason`、`resolve_local`、`resolve_global`、`error_kind`、`api_requests`、`api_objects`、`api_fallback_used`、`fetch_source`、`api_result`），`deploy_history.jsonl` 同样附带该脱敏摘要，不含任何 IP、URL、token 或配置值。

当普通 git fetch 连续失败且下一次失败将达到告警阈值（默认 3 次）时，`deploy_once()` 会在远端为 `https://github.com/<owner>/<repo>` 的情况下尝试只读 GitHub API 兜底，阈值之前不会发起任何 API 请求，现有 fetch 正常路径不变。兜底使用 `api.github.com`：读取目标分支 ref 的真实 SHA，通过 compare 接口校验当前 HEAD 到目标提交为 fast-forward（`identical`/`ahead`，`merge_base` 等于当前 HEAD），限制提交数与对象大小，再通过 Git Data API 递归重建缺失的 blob/tree/commit 对象；签名提交优先按 `verification.payload` + `signature` 精确还原 gpgsig 头，未签名提交按 API 字段重建，每个对象写入前都用本地 SHA-1 校验并与 API 声明 SHA 比对，失败时立即拒绝且不更新任何 ref 或工作树。全部对象与祖先关系校验通过后仅更新 `refs/remotes/<remote>/<branch>`，后续仍走原有的脏工作区拒绝、`--ff-only`、重启验证与失败回滚/`blocked_sha` 流程；若 API 返回目标 SHA 与本地已部署提交一致，则记录 `api_result=ref_unchanged` 并清除连续失败计数与告警。API token 依次取 `GH_TOKEN`、`GITHUB_TOKEN` 或 `gh auth token`，只用于请求头，不写入状态、历史或日志；请求错误与对象校验失败只保存固定 `api_result` 分类（如 `timeout`/`network`/`auth`/`not_found`/`rate_limit`/`object_mismatch`/`not_fast_forward`/`history_mismatch`/`ref_update_failed`），不保存原始 URL、响应内容、token 或用户数据，兜底失败时保留原有 fetch 错误分类且不触碰线上目录。

## Git 配置陈旧锁与解析缓存只读自检

`deploy.py` 在每次检查时运行 `git_config_health()`（也可用 `python3 ops/deploy.py --diagnose-git-config` 手动查看），只读检查全局 `~/.gitconfig` / `$XDG_CONFIG_HOME/git/config` 与线上仓库 `.git/config` 是否存在遗留锁文件、`http.curloptResolve` 条目数量及是否指向 `github.com`、配置 IP 是否与 `github_edge_cache.json` 中已验证缓存一致、缓存条目数与年龄，以及当前是否有活跃 `git` 进程。诊断绝不删除锁文件、不重写任何 git 配置，也不输出原始 IP、配置值或其他主机名，仅保存计数、布尔值、固定归类警告与以下固定处理建议：

- `stale_global_gitconfig_lock` / `stale_local_gitconfig_lock`：锁文件存在，且未发现活跃 `git` 进程，或锁年龄已达清理阈值（600 秒）——即使此刻有自动部署 fetch 的瞬时 `git` 进程，陈旧锁仍稳定归类为 `stale_*`，避免告警码在 `stale_*` 与 `active_*` 间反复切换；
- `active_global_gitconfig_lock` / `active_local_gitconfig_lock`：锁存在、锁年龄小于 600 秒且当前有活跃 `git`（含 `git-*` 辅助进程），需等待其结束；
- `resolve_update_blocked_by_lock`：存在陈旧锁（或锁仍处于年轻活跃状态）且已有解析条目，受控解析配置刷新会被锁阻塞；`recommended_action=verify_no_git_process_then_remove_lock` 仅在未发现活跃 `git` 进程时给出，提示人工确认无活跃 git 进程后删除锁文件并重跑部署自检；
- `global_resolve_unexpected_host` / `local_resolve_unexpected_host`：存在条目但不含 `github.com`；
- `resolve_ip_not_in_edge_cache`：配置里的 `github.com` IP 不在已验证边缘缓存中。

诊断结果写入 `deploy_state.json` 的 `git_config` 字段，历史行只附带 `git_config_warnings` 警告码列表，自治巡检简报的自动部署状态中同步展示同一脱敏摘要。实际 fetch 仍通过 `git -c http.curloptResolve=...` 逐次覆盖，并在成功后通过受控刷新更新未被锁定的解析配置，避免受陈旧全局锁/旧 IP 影响。

`self_heal.py` 会读取 `deploy_state.json` 中的 `git_config.warnings`，对上述锁相关白名单警告码（`stale_*`、`active_*`、`resolve_update_blocked_by_lock`）做去重告警与恢复通知：首次出现时在 `latest.json` 的 `warnings` 追加一条固定文案，持续存在不重复告警；警告消失后追加一条恢复提示并清零，之后再次出现重新告警。未知警告码不会进入状态/日志；`deploy_state.json` 暂时缺失或旧版不含 `git_config` 时保持既有告警状态、不误报恢复。告警状态只保存固定警告码列表与时间戳。

自治巡检简报中的自动部署摘要同样按白名单精简：`last_result`/`fetch_alert.state`/`ops_sync.state`/`error_kind` 仅接受固定枚举，`recommended_action` 仅接受固定动作码，`git_config.warnings` 仅保留固定警告码并去重限幅，`deployed_sha`/`previous_sha`/`blocked_sha` 与 `ops_sync` digest 仅接受十六进制（SHA 截断为 12 位，非法为空串），计数/时间戳限幅且拒绝布尔/非法类型，`last_error`/`ops_sync.error` 去除换行并截断 160 字符；缺失或畸形字段返回固定空值/零值，不抛异常、不倒出额外字段。

`self_heal.py` 每次非 dry-run 运行还会清理状态目录内超过 1 小时、文件名严格匹配已知运维状态文件前缀与数字 PID 的原子写入遗留临时文件（`.<latest.json|guardian_state.json|work_orders_index.json|evolution_state.json|dispatch_state.json|deploy_state.json>.<pid>.tmp`）；跳过当前进程、未超龄文件、符号链接、目录及任何其他文件，绝不触碰业务 state/logs。清理结果仅以固定计数字段写入报告 `tmp_cleanup`（`removed`/`kept_recent`/`kept_current`/`failed`/`error`，不含文件名或 PID）。

守护状态写入默认采用“临时文件 + flush + 原子替换”，不执行阻塞式 `fsync`：状态目录位于 btrfs 且与自动部署 fetch/timer 并发时，`fsync` 可能阻塞十余秒，叠加守护查询超时后会使 systemd `TimeoutStartSec=45` 杀掉进程并留下陈旧临时文件；如需显式持久化屏障，可在守护环境设置 `QQ_BRIDGE_OPS_FSYNC=1` 恢复每次写入调用 `fsync`。非 dry-run 的持久化顺序固定为 `guardian_state.json` → `latest.json` → 追加 `history.jsonl`，确保进程被终止时不会出现报告已更新而日志偏移/趋势/告警去重状态回退导致重复计数。守护只读查询使用有界的短超时（`systemctl show`/`journalctl` 各 4 秒、本机 HTTP 探测单次 1.5 秒），查询超时或命令不可用只以固定错误码降级（如 `_unit` 返回 `state=unavailable`、`error=systemctl_timeout` 或 `systemctl_unavailable`，`_scan_journal` 返回全零计数）；修复命令超时同样收敛为有界失败记录（`rc=-1`、`proof=command_timeout` 或 `command_unavailable`），不会让整轮守护异常退出。

如需人工清理陈旧锁，可在确认当前无活跃 `git` 进程后显式执行（默认拒绝，必须再次加 `--confirm-cleanup`）：

```bash
python3 /home/hazure/qq-bridge/ops/deploy.py --cleanup-stale-git-locks --confirm-cleanup
```

该命令再次运行只读自检：仅在无活跃 `git` 进程、所有锁文件年龄均不小于 600 秒时才删除锁文件，绝不改写 `gitconfig`/仓库配置；清理后复检锁已消失且阻塞警告解除，返回固定状态（`cleaned`/`noop`/`refused`/`failed`）与脱敏原因码（如 `confirmation_required`、`active_git_process`、`lock_too_young`、`delete_failed`），不输出路径、IP 或配置值。

自动部署的每次只读检查还会对**长期废弃**的 git 配置锁做有界自愈：仅当 `git_config_health()` 报告陈旧锁、当前无活跃 `git` 进程（含 `git-*` 辅助进程），且所有锁文件年龄都不小于 `GIT_LOCK_AUTO_CLEANUP_MIN_AGE_SECONDS=86400`（24 小时）时，才复用上述安全清理流程删除锁文件并立刻复检 `git_config`，随后正常 fetch 可重新刷新解析配置。年轻锁（如 1 小时）或无陈旧锁时绝不删除，仅记录 `refused/lock_too_young` 或 `noop/no_stale_lock`；活跃 git 进程存在时记录 `refused/active_git_process`。结果写入 `deploy_state.json` 和 `deploy_history.jsonl` 的 `git_config_cleanup` 字段（仅固定 `state`/`reason`/`removed`/`min_age_s`，不含路径、IP 或配置值），失败时沿用既有告警，不阻塞部署。人工 CLI 仍保持默认拒绝并要求 `--confirm-cleanup`。

## ops 运行副本自同步与漂移收敛

systemd 的 `qq-bridge-autodeploy.service`、`qq-bridge-guardian.service` 与 `qq-bridge-autonomy.service` 执行 `/home/hazure/.local/lib/qq-bridge-ops/*.py`，该副本不会随 `/home/hazure/qq-bridge` 的 fast-forward 自动变化。`deploy.py` 在每次成功 fetch 后的 `idle`、`baseline_synced` 与 `deployed` 路径都会调用 `sync_ops_runtime()`：

- 从线上仓库 `ops/{deploy,self_heal,autonomy_check,autonomy_dispatch}.py` 读取源码，逐个做内存语法编译校验；
- 与安装副本按文件比对，同时检查必须是普通文件（拒绝沿用符号链接）且权限为 `0755`；全部一致才记录 `ops_sync.state=synced`、`verified=true`、`mode_ok=true`，不写磁盘；
- 若存在缺失、内容哈希漂移、非普通文件或权限漂移，则临时文件 + `fsync` + 原子替换写入，显式 `fchmod` 为 `0755`，写后重新读取校验字节与权限，记录 `state=updated`、`changed` 数量、`verified`/`mode_ok` 与脱敏摘要 `source_digest`/`installed_digest`（不含文件内容或原始路径）；
- 任一写入/校验失败会从内存备份回滚全部文件，记录 `state=rolled_back` 与固定 `error` 分类（`write_failed`/`verify_failed`），不会把部署本身判为失败，但会出现在 `deploy_state.json`、`deploy_history.jsonl` 与自治巡检简报的 `ops_sync` 字段中供后续巡检发现；
- `ops_sync.state=missing_source` 或 `sync_failed` 同样不会阻断业务部署。

### 首次引导与全新安装检查清单

旧版安装副本里的 `deploy.py` 无法自行同步新版本，或运行副本整体丢失、新主机首次安装 systemd 单元时，必须显式执行一次引导。建议使用 `--bootstrap-ops`（只读源码仓库里的 `ops/deploy.py`）：

```bash
python3 /home/hazure/qq-bridge/ops/deploy.py --bootstrap-ops
```

该模式只持有部署锁，把 4 个 ops 文件同步为普通文件且权限 `0755`，随后只读复核并写入脱敏摘要，不会 fetch/合并业务代码、修改线上业务文件或重启 `qq-bridge.service`；`ops_sync` 与 `ops_bootstrap` 只包含状态、计数、布尔值和 digest。满足 `state` 为 `updated`/`synced` 且 `verified=true` 时退出 0，否则退出 1；重复执行幂等（第二次为 `synced`、`changed=0`），可安全重跑。

全新 / 缺失运行副本环境按以下顺序执行并自检：

1. 以线上仓库或已 fast-forward 的 `/home/hazure/qq-bridge` 为源码，运行上述 `--bootstrap-ops`，确认输出 `files=4`、`verified=true`、`mode_ok=true`、`source_digest == installed_digest`；
2. 再次运行同一命令，确认 `state=synced`、`changed=0`（幂等，不触发重启）；
3. 需要显式 systemd 步骤时，可复制 `ops/qq-bridge-ops-bootstrap.service` 到 `/etc/systemd/system/`，`systemctl daemon-reload` 后手动 `systemctl start qq-bridge-ops-bootstrap.service`；它是独立 oneshot 模板，不启用开机自启、不带 timer，也不修改现有三个 timer 的行为；
4. 核对 `/home/hazure/.local/lib/qq-bridge-ops/` 下 4 个文件均为普通文件、权限 `0755`，并与 `production` 的 `ops/` 哈希一致；`deploy_state.json` 中 `ops_sync.verified` 与 `ops_bootstrap.verified` 应为 `true`。

已有部署只读核对仍可使用 `--sync-ops-only`（不写入 `ops_bootstrap`）：同样只持有部署锁、同步 ops 副本并更新 `deploy_state.json` 的 `ops_sync`，不修改线上业务文件或重启服务；`updated`/`synced` 退出 0，其他状态退出 1。

## 守护工单生命周期与闭环收敛

`self_heal.py` 对不可自动修复的问题（如 `runtime_traceback`）生成工单并按签名（`service:code`）跟踪生命周期，避免历史工单永久停留：

- 首次检测到问题或间隔超过去重窗口（300 秒）时追加一条 `status=open`、`event=opened` 的 `work_orders.jsonl` 记录，同一窗口内不重复通知；
- 问题消失后进入 `pending_resolution`（首次健康采样写入一次状态迁移记录），连续 `3` 次健康采样未复发后转为 `resolved` 并追加一次 `event=resolved` 归档记录，后续健康采样不再重复通知；
- 已归档工单在保留期（7 天）后从 `guardian_state.json` 清理；归档后问题再次出现会重新打开并重置确认计数；
- 生命周期元数据存放在 `guardian_state.json` 的 `work_order_lifecycle`，同时保留旧版 `work_orders`（签名 -> 最近发出时间戳）映射，便于回滚到旧版守护时继续读取；旧版仅含时间戳的工单会自动迁移为 `open` 状态；
- 守护报告新增 `work_order_summary`（`counts`、`unresolved`、`unresolved_signatures`、`file`），其中 `unresolved` 与 `work_orders.jsonl` 中各签名最后状态统计一致；自治巡检简报在 `工单状态` 字段展示相同脱敏摘要，并以白名单精简字段 `file`（`rotated`/`rotation_count`/`index_signatures`/`archive_present`）透出工单轮转与索引元数据，缺失时返回固定零值，不透出 `detail` 或原始路径；`unresolved_signatures` 仅接受 `qq-bridge`/`openchamber` 服务前缀且匹配 `service:code` 字符集的签名，去重并限幅 64 个；计数与 `file` 数值限幅 `0..1_000_000`，非法/布尔/非数字回退 0，布尔字段严格 `is True`；
- 状态只保存固定状态、严重级别、时间戳与计数，工单记录只保留脱敏的 `service`/`code`/`detail` 等既有字段，不写入原始日志行、用户标识或消息正文。
- `work_orders.jsonl` 追加前按大小（默认 `1_000_000` 字节）或文件年龄（默认 `7` 天）轮转，将上一份事件文件原子移动到 `work_orders.jsonl.1`（只保留一份归档）；当前文件只追加本次事件，不重写归档内容。
- 每次写入同目录下的紧凑索引 `work_orders_index.json`（0600）：仅保存 `version`、`updated_at`、`rotation_count`、`last_rotated_at` 与每个合法签名的 `status`/`event`/`at`/`severity`，不保存 `detail`、`suggested_plan`、原始日志或标识；索引缺失或损坏时从 `work_orders.jsonl.1` 与 `work_orders.jsonl` 重建最新状态。报告 `work_order_summary.file` 提供 `rotated`、`rotation_count`、`index_signatures`、`archive_present`，用于与轮转后的文件核对，`unresolved` 仍与归档+当前文件的每签名最后状态一致。

守护最新脱敏摘要的通用白名单与容错口径：`issues` 仅接受 `qq-bridge`/`openchamber` 服务前缀与合法错误码并去重限幅 64 个；`warnings` 仅接受字符串或 `code` 字段，去除 `\r`/`\n` 并截断 160 字符、最多 64 条；`日志计数`/`journal计数` 仅输出固定键并限幅 `0..1_000_000`；状态/模式等枚举仅接受固定字符集，未知值回退 `unknown`；布尔字段严格 `is True`，数字字段拒绝布尔/NaN/非数字并回退 0，畸形或缺失字段不导致简报生成失败，也不透出原始日志、路径、用户标识或消息正文。

## Problem.md 完成项与 production 落地一致性

自治巡检简报在待处理条目后输出 `Problem.md 完成项与 production 落地一致性` 摘要（JSON 仅含 `available`/`ref`/`total`/`consistent`/`gaps`/`unmerged`/`missing_patch`/`unverified`/`error` 与条目编号，不含标题、补丁路径或原始日志）：

- 解析 `Problem.md` 中 `[x]` 或状态为 `done`/`rejected`/`fixed`/`resolved`/`closed` 的条目，提取编号、`*.patch` 文件名、commit SHA 与 `PR #N` 证据（仅保留文件名/编号，不回显标题正文）；
- 在当前 `origin/production` 上核验落地：SHA 为 ref 祖先或 PR 编号出现在 production 提交主题即视为已落地；否则读取存在的补丁新增行（长度 ≥20、去重）与 production 对应文件比对，覆盖率达到 60%（且至少 2 行）视为已落地；
- 未落地条目归类为 `unmerged`（补丁存在但新增行未进入 production）、`missing_patch`（引用的补丁文件缺失）或 `unverified`（无可核验证据）；git 或 ref 不可用时返回 `available=false` 与固定错误码 `git_unavailable`/`ref_unavailable`，不抛异常；
- `python3 ops/autonomy_check.py --problem-consistency` 可单独输出该脱敏 JSON 摘要，便于人工与巡检核对；该检查只读，不改动业务状态或线上文件。

## 搜索源健康窗口聚合

`self_heal.py` 从新增的 `daemon.log` 行中解析固定的 `web_search sources=... returned=... reasons=...` 与 `web_search failed sources=... reasons=...` 模板，在 900 秒滑动窗口内按固定源名（`moegirl`、`wikipedia`、`cnbing`、`bing_rss`、`baidu`、`sogou`、`duckduckgo`、`mwmbl`）统计成功/失败次数、连续失败次数和最近错误码。部分源失败但整体有结果时，`INFO` 行同样附带脱敏后的固定错误码 `reasons={...}`；旧格式缺少 `reasons` 时仍兼容回退为 `error -> other`、`0 -> empty`。错误码只接受白名单固定分类（如 `timeout`、`fake_ip_denied`、`http_503`、`anti_bot`、`empty`、`other`），未知值归一为 `other`；状态、守护报告和告警只保存源名、错误码、计数与判定，不保存查询词、URL、结果正文或原始异常文本。
- 反爬波动、解析失败与本地策略故障分开观测：搜索页返回 HTTP 200 但无结果且命中常见验证码/安全验证页标记时记为固定错误 `anti_bot`（而不是 `empty`）；HTTP 302/403/429 与 `anti_bot` 归入反爬类，`parse_error` 单独归入解析失败类，本地授权/DNS 拒绝类固定错误码（`fake_ip_denied`、`allowlist`、`non_public`、`dns_resolve_failed`）归入本地策略故障类，用于把本地白名单/Fake-IP/SSRF/DNS 配置问题与上游反爬波动或解析故障区分开。窗口和 24 小时趋势分别为每个来源累计 `anti_bot`/`parse_error`/`local_fault` 计数，并输出 `anti_bot_sources`、`parse_error_sources`、`local_fault_sources`、`trend_anti_bot_sources`、`trend_parse_error_sources`、`trend_local_fault_sources`；某源间歇成功（`last_error` 被清空）后，24 小时趋势中的反爬/解析/本地故障次数仍保留，便于区分偶发反爬、持续解析故障与本地可达性配置问题。

- 同一源在窗口内连续失败达到阈值（默认 3 次）时只首次告警一次，持续失败不重复告警；该源恢复成功或窗口过期后清除连续失败并发出恢复提示，之后再次达到阈值会重新告警。
- 最近一次调用七个源全部失败时发出一次全源失败告警；恢复为至少一个源成功或窗口过期后发出恢复提示并清除全源告警状态。
- 聚合指标写入守护报告 `observed.logs.web_search`（`calls`、`sources`、`healthy_sources`、`failed_sources`、`full_failures`、`full_failure_active`、`alerted_sources`、`full_alerted`、`alerted`），其中 `healthy_sources` 为窗口内至少成功一次且最近一次成功的固定源名。
- 另维护 24 小时（`trend_window_seconds=86400`、最多保留 2000 条事件）滚动可用率趋势：`trend_calls`、`trend_sources`（每固定源 `ok/failed/last_error`）、`trend_healthy_sources`（24 小时内至少成功一次）、`trend_healthy_providers`（健康源映射到固定上游提供商并按固定顺序去重，`cnbing` 与 `bing_rss` 共用 `bing`）、`trend_degraded_sources`（失败过但从未成功）、`trend_unstable_sources`（既有成功又有失败，提示间歇反爬/超时/解析波动）、`trend_single_source_dependency`（仅剩 1 个健康源且存在降级源时提示单点依赖风险）、`trend_single_provider_dependency`（仅剩 1 个健康上游提供商且存在降级源时提示单提供商依赖风险，覆盖同主机多端点的伪冗余）。提供商维度同时给出 `trend_stable_providers`（窗口内成功且零失败）、`trend_unstable_providers`（既有成功又有失败）与 `trend_degraded_providers`（失败过但从未成功）；`trend_single_stable_provider_dependency` 在仅剩 1 个稳定提供商且存在降级或波动提供商时为真，用于把带反爬波动的提供商从“稳定冗余”中剔除。另有 `trend_truncated`（曾因容量上限丢弃未过期事件）。长期趋势在 900 秒窗口过期与守护/桥接重启后仍保留（仅存源名、固定错误码、计数与时间戳），不保存查询词、URL 或原始异常。
- 自治巡检 JSON 简报在 `搜索源窗口` 字段中展示精简摘要（窗口 `calls`/`healthy_sources`/`failed_sources`/`anti_bot_sources`/`parse_error_sources`/`local_fault_sources`/`full_failures`/`alerted` + 24 小时 `trend_*` 字段，含 `trend_healthy_providers`/`trend_unstable_sources`/`trend_stable_providers`/`trend_unstable_providers`/`trend_degraded_providers`/`trend_anti_bot_sources`/`trend_parse_error_sources`/`trend_local_fault_sources`/`trend_single_provider_dependency`/`trend_single_stable_provider_dependency`，所有来源/提供商列表（包括 `failed_sources`、`anti_bot_sources`、`parse_error_sources`、`local_fault_sources`）仅接受固定白名单交集并按固定顺序去重，窗口与趋势计数均限幅 `0..1_000_000`/秒数 `0..86400`；布尔字段严格 `is True`），便于判断是否出现单一搜索源、单一上游提供商或单一稳定提供商依赖、反爬波动、解析故障与本地策略/DNS 可达性变化。

## 插件发现/加载失败事件窗口观测

插件加载器（`plugins/__init__.py`）在清单解析失败、清单非对象、版本不兼容、导入失败或注册失败时只输出固定事件模板：

```text
plugin_event stage=<discover|load> category=<manifest_invalid|incompatible|import_failed|register_failed> plugin=<白名单插件名或-> index=<序号>
```

事件不含原始目录/文件路径、异常消息、URL 或未通过白名单字符集的插件名；不安全名称回退为 `plugin=-` 并使用序号定位。`discover()` 对非对象 `plugin.json` 也隔离为 `manifest_invalid`，避免单个畸形清单中断整个发现流程。

`self_heal.py` 从新增 `daemon.log` 行解析该模板，在 900 秒滑动窗口内按固定失败分类统计次数，并将安全插件名（不合法时用 `idx-<序号>`）聚合到 `failed_plugins`。同一分类窗口内失败达到阈值（默认 3 次）只首次告警一次，持续失败不重复告警；窗口过期清零后发出恢复提示，之后再次达到阈值会重新告警。状态只保存时间戳、固定分类与白名单插件键，不保存原始日志行或异常内容。

- 聚合指标写入守护报告 `observed.logs.plugins`（`window_seconds`、`events`、`categories`、`failed_plugins`、`alerted_categories`、`alerted`），自治巡检 JSON 简报在 `插件失败窗口` 字段中展示精简摘要（`events`、`categories`、`failed_plugins`、`alerted`）：`categories` 仅保留固定失败分类并限幅 `0..1_000_000`，`failed_plugins` 仅接受 `_PLUGIN_KEY_RE` 安全插件键（或 `idx-<序号>`）并去重限幅 64 个，`events` 限幅 `0..1_000_000`，`alerted` 严格 `is True`，额外字段与不安全插件名不会进入简报。

## 视觉接口失败事件窗口观测

视觉调用失败（传输异常、HTTP 非 2xx、响应非法 JSON、响应结构异常、空内容）以及识图结果解析失败/低质量丢弃时，`features.py` 只输出固定脱敏事件模板：

```text
vision_event stage=<call|parse> category=<http_4xx|http_5xx|timeout|invalid_json|bad_structure|empty_result|low_quality|connection|other>
```

事件仅含阶段与白名单分类，不记录视觉端点 URL、`VISION_API_KEY`、用户问题文本、图片 URL、响应体或原始异常消息；未知分类归一为 `other`。`self_heal.py` 从新增 `daemon.log` 行解析该模板，在 900 秒滑动窗口内按固定分类计数。同一分类窗口内失败达到阈值（默认 3 次）只首次告警一次，持续失败不重复告警；窗口过期清零后发出恢复提示，之后再次达到阈值会重新告警。状态只保存时间戳与固定分类。

- 聚合指标写入守护报告 `observed.logs.vision`（`window_seconds`、`events`、`categories`、`alerted_categories`、`alerted`），自治巡检 JSON 简报在 `视觉接口窗口` 字段中展示精简摘要（`events`、`categories`、`alerted`）：`categories` 仅保留固定分类（`http_4xx`/`http_5xx`/`timeout`/`invalid_json`/`bad_structure`/`empty_result`/`low_quality`/`connection`/`other`）且计数限幅 `0..1_000_000`，`events` 同样限幅，`alerted` 严格 `is True`，未知分类与额外字段不会进入简报。

## 反馈修复通知合并/限速观测

`daemon.py` 的修复提醒循环每轮都会通过 `FeedbackStore.record_notify_observability()` 将白名单计数及递增 `runs`/UTC `updated_at` 写入私有 `state/feedback_notify.json` 的 `observability` 字段；空闲轮次计数全零且不输出汇总日志，有活动（含仅跳过无接收方条目）时输出脱敏汇总日志 `feedback_notify summary messages=... merged_messages=... merged_entries=... delayed=... delayed_per_message=... delayed_rate_limit=... chats_sent=... chats_failed=... entries_sent=... entries_failed=... skipped_no_recipient=...`（仅固定计数，不含目标、标题或正文）；任意额外键或字符串（例如目标标识、标题、正文）都会被忽略。

`self_heal.py` 仅以白名单数值读取该文件并写入报告 `observed.feedback_notify`（`available`、`updated_at`、`updated_ts`、`runs`、`last`），UTC 时间格式不合法时清空、缺失或损坏文件返回可用性 `false` 与全零计数；自治巡检 JSON 简报在 `反馈通知观测` 字段展示同一白名单摘要，不读取 `notified`/`attempts`/`chat_sends` 或任何文本字段。日常核对口径：`merged_messages`/`merged_entries` 为实际发送的合并消息数与其包含条目数，`delayed_per_message`/`delayed_rate_limit` 为因单消息上限/每会话每小时上限被延迟的去重反馈数（`delayed_entries` 为两者并集），延迟条目保留待发并在恢复窗口后发送，不消耗失败重试次数。

## SDK 预期权限探测计数观测

`daemon.py` 在群角色探测（`get_bot_role`）与成员昵称回填（`_learn_member_name`）中，对每次实际 API 探测按固定来源与固定分类做进程内累计计数：来源仅 `bot_role`/`member_info`，分类仅 `ok`/`permission_denied`/`http_4xx`/`http_5xx`/`timeout`/`connection`/`other`（单个计数上限 `1_000_000`）。预期 `403`/`11253`/`permission denied`/`Forbidden`/无接口访问权限归入 `permission_denied`，`400`/`404` 归入 `http_4xx`（视为预期探测噪声，不计入 `permission_denied`），意外 `5xx` 归入 `http_5xx` 且不会计入预期权限类；quiet 上下文中预期失败（400/403/404，含成员探测 `[400]`，及 11253/permission denied）的 SDK 错误日志在过滤器内直接抑制、不输出 traceback，不触发守护 `runtime_traceback` 工单，意外 `5xx` 仍保持脱敏 ERROR 输出，SDK 日志脱敏行为不变。计数只有整数，不记录群/成员标识、请求路径、异常文本或原始日志行；累计快照通过心跳 `state/heartbeat.json` 的 `probe_stats` 字段暴露。

`self_heal.py` 对相邻心跳的累计计数求差（心跳缺失/非法时 `available=false` 与全零；守护看到 daemon PID 变化或任一计数回退时只重置基线、不产生负增量），在 900 秒滑动窗口内按固定分类聚合，写入报告 `observed.probes`（`available`、`counts`、`window_counts`、`window_seconds`、`threshold`、`events`、`alerted`）。`permission_denied` 窗口计数达到阈值 `5` 时只首次追加一条固定文案告警，持续超阈值不重复；窗口过期回落后追加一次恢复提示，再次超阈值重新告警。告警状态仅保存时间戳、固定分类/来源和整数计数。自治巡检 JSON 简报在 `预期权限探测` 字段展示同口径白名单摘要（`available`、`alerted`、`window_seconds`、`threshold`、`events`、`counts`、`window_counts`），额外键或字符串（如标识、标题、正文、路径）会被忽略，不进入状态或报告。

## 健康趋势窗口与告警去重

`self_heal.py` 在每次守护运行结束后，将本次结果按固定白名单枚举（`healthy`、`repaired`、`degraded`、`repair_failed`）追加到 `guardian_state.json` 的 `health_trend`：只保存时间戳与固定状态，不保存原始日志、错误详情、用户/群标识或消息正文；读取时丢弃非法条目并最多保留最近 `120` 条。

- 900 秒滑动窗口内聚合当前与历史运行：统计各状态次数、异常次数、末尾连续异常次数、异常片段数、漏跑次数与最大/最近运行间隔。
- 持续异常（末尾连续非 `healthy` 达到 `3` 次）或抖动（窗口内异常片段达到 `3` 段）只首次追加一条固定中文告警；条件解除后追加一次恢复提示，之后再次满足才重新告警。窗口内旧条目滑出后重新计算，避免重复刷屏。
- 相邻两次成功报告间隔超过 `100` 秒视为疑似漏跑（例如 guardian 因 I/O 阻塞被 systemd 超时终止），首次出现追加间隔告警并估算漏跑次数，恢复正常间隔后追加一次恢复提示；再次超时重新告警。
- 指标写入守护报告 `observed.trend`（`window_seconds`、`runs`、`healthy`、`repaired`、`degraded`、`repair_failed`、`abnormal`、`consecutive_abnormal`、`abnormal_episodes`、`missed_runs`、`max_gap_s`、`last_gap_s`、`degraded_alerted`、`gap_alerted`、`alerted`），`--dry-run` 只读计算快照，不修改状态也不追加告警。
- 自治巡检 JSON 简报在 `健康趋势` 字段展示同口径白名单摘要；整数限幅 `0..1_000_000`，间隔秒数限幅 `0..86400`，布尔字段仅接受 JSON `true`，字符串或额外键被忽略，缺失时默认 `0`/`false`。
