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

GitHub 的 `github.com` 解析地址在当前网络可能不可达；`deploy.py` 会通过可达的 GitHub API 元数据发现并探测可用 HTTPS edge IP，缓存到 `github_edge_cache.json`，并在 fetch 成功时同步更新仓库/全局 git 的 `http.curloptResolve`，供后续 git push/fetch 复用。若缓存失效会自动重新探测，单次 fetch 失败会记录到 `deploy_state.json` 而不阻塞下一次定时检查。
