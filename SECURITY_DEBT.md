# Security debt / accepted gaps

This file records known, intentionally deferred defenses (OWASP LLM Top 10
2026 / agent-security hardening). Do not treat the bridge as safe for
sensitive or adversarial groups; see README “安全与隐私” for the threat model.

## Implemented in this pass

- Uniform `[UNTRUSTED:...]` tags for web, vision and memory content; memory
  entries record `origin` (`user_command` / `model_self` / `external_tool`)
  and `trust_level`; model-autonomous `memory_save` is off by default
  (`memory_model_write_enabled=false`).
- QQ platform tags (`<qqbot-...>`, including `<qqbot-at-everyone />`) stripped
  from model/user text before send; only daemon-generated `at-user` survives.
- State dirs 0700 / files 0600, startup permission enforcement + `umask 077`;
  logging redaction filter for secret values and bearer/`sk-` shapes;
  decision-backend subprocess env scrubbed of secret env vars.
- DuckDuckGo endpoints are allowlisted. Explicit user fetches may reach public targets.
- Health/API server binds `127.0.0.1` by default; set `QQ_BRIDGE_BIND_HOST`
  (e.g. `0.0.0.0`) only for a trusted reverse-proxy deployment.
- Updater refuses unsigned commits (`git verify-commit`), CI Actions pinned
  to commit SHAs, dependencies pinned. Interactive tests are opt-in only.
- Legacy memories missing `origin`/`trust_level` load as `legacy_unknown` /
  `low` (never trusted); each entry carries its enclosing `scope`. Memory
  recall/injection tags `[UNTRUSTED:memory]`, caps low-trust slots, and role
  gates ignore memory text. Model-autonomous memory writes are off by default;
  explicit “记住…” commands write `user_command`/`trusted`.
- Existing retraction helpers can scrub decision text and soft-delete memories
  by chat and source message ID. Deleted entries are excluded from injection;
  saving identical text from another message can create a new active entry.
  M2 covers self-recall, moderation and queued actions with mock QQ.
- Platform-tag sanitizer covers all outbound paths (text, stream, media, card,
  wakeup), strips partial `<qqbot-...` fragments and control chars, and logs
  only the removed character count.
- Secret redaction uses exact registered secret values plus JSON/base64 forms
  and known credential shapes; long hashes are not rewritten. Filter errors
  are swallowed with a one-time stderr notice.
- `web_fetch_allowed_hosts` (legacy `web_allowed_hosts`) and `web_search_allowed_hosts`
  control Fake-IP exceptions. Unknown cross-site redirects default to verification.
  In `offline_safe`, connector `/api/feedback*` GET/POST return 403;
  `/api/status` remains local read-only. State permission enforcement is
  recursive (existing dirs 0700/files 0600).

## Local Web smoke, 2026-12-21

On Termux with proxy DNS, the authorized group-member dispatch returned
parseable JSON for all four samples. `柚子社`, `萌娘百科 柚子社 角色列表`
and `ゆずソフト` each returned `ok`, five Lite results, no fallback.
`qq-bridge github` returned `blocked`, zero results, HTML fallback used.
The historical six empty responses have no per-request evidence here.
Moegirl's 柚子社 page, www.yuzu-soft.com and github.com/hazure/qq-bridge
returned HTTP 200 with text. Wikipedia's Internet article returned 200
but exceeded the byte limit. A simulated 429 stopped after one request.
These samples do not measure production reliability or QQ delivery.

## Deferred / accepted

- System DNS answers are filtered and pinned per hop. DoH is deferred. Public
  address substitution remains possible. Fake-IP requires a trusted proxy.
- Search results are text only. Opening a result requires a new explicit
  command. Similarity warnings are heuristic. QQ link rendering and the
  visibility of warnings still require manual verification on a real device.

- Track daemon.py separately and exercise its call sites.
  1. M1 extracted `outbound_sender`. Mock transport tests cover stream, text,
     quote, Markdown fallback, media, cards, reminders and proactive messages.
  2. M2 `retract_handler`: offline acceptance below. Compare daemon against
     M1 (12.96%) and handler against 60% in the CI summary.
  3. Extract `reply_generator` with 10 tests for DeepSeek responses, tool dispatch,
     role checks, timeouts and streaming fallback. Target 18% daemon coverage.
  These are planning targets. The CI trend warning remains non-gating.

### M2 retraction boundary — offline regression suite

Previously Bridge consumed the target before QQ confirmed; retries could
hit an older reply. M2 moves execution, tracking,
retry/deduplication and decision persistence into `retract_handler.py`;
M1 delivery and authorization stay upstream. See [interfaces and AST
rules](docs/architecture.md) and [data contract](docs/config.md#m2-撤回数据约定).

Acceptance requires offline tests with temporary state and mock QQ:

1. Same ID in two chats: scrub only the source pair across current and all
   retained generations and soft-delete every linked memory across scopes.
2. Preserve missing provenance, unrelated IDs, malformed log lines and legacy
   tracking/quote reads; check 0600 and absence of private previews in logs.
3. Fail QQ once, send a notice, retry the same target; no premature cleanup.
4. Replay concurrently and after restart with two candidates; no second
   withdrawal. Inject a local write failure and resume cleanup only.
5. Exercise moderation and all four recall actions, disabled/offline gates,
   AST prohibitions and M1 non-recall delivery regression tests.
6. Verify patched `daemon.STATE`, rotation/latency and old-reader compatibility;
   `tests/test_retract_handler.py` covers these cases and six concurrent
   writers (600 numbered records), rotation and retraction in `bash test.sh`.

Residual: a crash between QQ success and durable local confirmation leaves
the platform outcome unknown. Reconcile with QQ before retrying that target.
Unconfirmed requests are isolated for operator review; confirmed receipts
resume via heartbeat. Completed bindings and source tombstones have a 30-day
minimum window. Before high-volume use, measure write latency and journal size.
Manual L10 (not run): check QQ rendering with zero-width, combining, RTL,
fullwidth and long unterminated tags; retract a remembered test message and
inspect both stores. Record client/version/date here before enabling new renderers.

Rollback: stop the single writer, reconcile pending targets against QQ,
then redeploy the pre-M2 M1 code as a unit with the existing state files.
Verify old tracking reads, quotes and decision appends before resuming.
Older code lacks replay protection; hold duplicate commands during rollback.
Do not restore scrubbed text from backups or assume QQ recalls are reversible.

### Other deferred risks

- ONNX backend is probe-only; its `judge()` raises until a model/tokenizer
  export is wired. `rules_only` remains the explicit no-torch fallback.
- Torch/Laya backend on Linux x86_64 is not exercised in Termux CI; replay
  baseline is partitioned per backend and CI locks `rules_only`.
- Web/search and public media use `public_transport.py` to revalidate all
  addresses and connect to a numeric sockaddr with the original TLS host.
  Before adding any new downloader, require the same redirect and DNS
  check-then-use regression tests, including the actual socket destination.
  This does not constrain third-party SDK internals or OS-level routing.
- State locking is in-process only (`_state_lock` + `AsyncJsonlWriter` share
  the same per-file lock inside one process). Trigger: multi-instance robots
  or horizontal scaling. Plan/status: currently supports single instance only;
  if multi-instance/horizontal scaling is ever introduced, the state directory
  must move to shared storage + cross-process file locks (`fcntl`/flock) or a
  single-writer queue/SQLite WAL, otherwise data-loss risk is real.
- Withdrawal/retraction platform limit: QQ does not push a recall/撤回 event
  to a bot that is offline, so memories/decisions created while offline are
  not linked in real time. Trigger: offline periods or external deletions.
  Plan/status: cleanup relies on next reconciliation pass or manual
  `memory_forget` commands; no event-driven guarantee exists.
- Subprocess permissions: state/ is 0700 and files 0600; Laya/decision
  subprocesses and updater run as the same uid. If operators run a helper as a
  different user it cannot read state/ — keep subprocesses same-uid.
- Legacy memory migration / withdrawal: old entries without provenance become
  `legacy_unknown`/`low` and inherit the enclosing scope; entries lacking
  `source_chat_id` are NOT auto-linked by `msg_id` during retraction (QQ ids
  are per-chat, so skipping avoids cross-group false deletion). Trigger:
  legacy entries still active. Plan/status: cleanup is `scripts/clean_legacy_memory.py`
  (list by group/time window, backup then atomic remove; see docs/memory.md);
  un-cleaned entries still inject as `[UNTRUSTED:memory]` but are not linked
  by automatic retraction. Add a versioned migration test before changing the
  memory schema.
- Streaming markup. NFKC and NFKD can restore ASCII brackets from fullwidth
  input. The bridge normalizes candidates and removes the opening delimiter
  on overflow or timeout. Each stream checks its own timer on incoming data.
  Tests normalize captured outgoing bodies again. Client rendering on real QQ
  devices remains unverified. Recheck it before enabling any new rich renderer.
- Decision retention. Active and numbered logs use 0600. Default retention is
  two rotations, with no clock-based TTL. Idle files can persist indefinitely.
  Retraction rewrites matching scoped rows in all retained generations. Old
  unscoped rows, manual exports and backups may still contain original text.
  Before a time-bound privacy commitment, add expiry to each storage tier.
- Secret redaction residual: exact known-secret variants (raw/JSON/URL/hex/
  base64/urlsafe) and reversible token decoding cover common logs; gzip+base64
  or encrypted blobs are not precomputed/decompressed. Trigger: logging
  compressed secrets. Plan/status: keep secrets out of logs; avoid arbitrary
  high-entropy rewriting to prevent false positives on hashes.
- GPG `.env.gpg` permissions and signing key custody are operator duties;
  bootstrap decrypts in memory and never prints secret values.
- Tool dispatch requires the sender's explicit one-call `/tool` grant plus
  schema and role checks. Before adding shell or code execution, require a
  separate approval service and sandbox. No execution plugin is approved.
- Signed-commit supply chain: updater defaults `VERIFY_SIGNATURES=1` and runs
  `git verify-commit` on the exact fetched `REMOTE` commit before switching;
  failure writes `state/UPDATE_ALERT` and exits. Trigger/setup: before enabling
  auto-updates, configure commit signing and enable GitHub branch protection
  “Require signed commits” + force-push protection. If upstream cannot sign
  yet, `VERIFY_SIGNATURES=0` is an explicit temporary escape hatch (document
  it and monitor `state/UPDATE_ALERT`). Plan/status: branch protection must be
  set manually in GitHub settings; wire UPDATE_ALERT to owner notification if
  the deployment needs push alerts.
- Retraction/withdrawal is not physical erasure: decisions/memories are
  scrubbed/marked in live files atomically, but historical backups/logs may
  retain prior records. Backup TTL is the effective deletion time: until old
  backups expire/are rotated, withdrawn content still exists in them. Trigger:
  privacy-sensitive deployment. Plan: rotate/encrypt logs and backups and set
  a short backup TTL.

## 外部 CVE 追踪

下表按公开记录映射同类风险，不表示本仓库依赖受影响产品。复查原文：`https://www.cve.org/CVERecord?id=编号`。已验指本项目模拟行为通过，不代表复现上游漏洞或真机验证。回归入口 `bash test.sh`；函数在 `tests/test_security.py`。高危授权、执行和泄漏缺口阻断合并，中危先关功能或要求独立批准，低危登记跟踪。

每周一 04:16 UTC 或发布前手动运行 **CVE watch**。NVD、GitHub Advisory 检索近 14 天更新；OWASP GenAI ASI01/02/03/05/06 页只提取明确列出的编号，没有完整映射保证。来源失败显示不完整，须人工补查。下载 `cve-review`，审查 `cve.patch` 后用 `git apply --check` 检查，再在签名 PR 中追加。每条候选需确认受影响路径、严重度和最小行为用例；现有五组回归并发跑，不能代替新用例。`python scripts/cve_watch.py --check` 对待验/待修行缺测试发出警告，不代替人工分级。记忆跨会话持久化，只有来源双键完整才自动清理；旧记录按 `docs/memory.md` 手工处理。

| 编号 | 是否影响 qq-bridge | 验证状态 | 修补状态 | 测试函数 | 失败处置 |
|---|---|---|---|---|---|
| CVE-2025-47948 | 同类 QQ 出口 | 已验 | 已修 | test_cve_tags | 捕获 SDK 实参，归一化后仍含控制标签则停用该出口 |
| CVE-2026-53833 | 同类流式分派 | 已验 | 已修 | test_cve_dispatch | 异步与同步共用拒绝门禁 |
| CVE-2026-53834 | 同类命令前置 | 已验 | 已修 | test_cve_dispatch | 只授权当前事件明确指定的调用 |
| CVE-2026-35630 | 无按钮审批，类比群管 | 已验 | 已修 | test_cve_dispatch | 校验发言者和机器人双角色 |
| CVE-2026-62217 | 缺配置放行 | 已验 | 已修 | test_cve_dispatch | enabled 和 allowFrom 缺失均拒绝 |
| CVE-2026-41914 | 同类图片下载 | 已验 | 已修 | test_cve_network | 独立媒体域名表，禁止隐式跳转 |
| CVE-2026-44117 | 同类文件转发 | 已验 | 已修 | test_cve_network | 逐跳校验，禁止 URL 直传，内容散列命名 |
| CVE-2026-62216 | 同类 DNS 风险 | 已验 | 已修 | test_cve_network | 连接时复验并固定公网地址 |
| CVE-2026-102697 | 无 Bash 工具，类比参数追加 | 已验 | 已修 | test_cve_injection | 结构化参数精确绑定，不按前缀批准 |
| CVE-2026-37003 | 无执行插件，类比工具注入 | 已验 | 已修 | test_cve_injection | 禁用动态执行，检查每个工具的拒绝路径 |
| CVE-2026-52394 | 同类模型越权 | 已验 | 已修 | test_cve_dispatch | 拒绝模型自报身份、额外权限字段 |
| CVE-2025-54136 | 无 Cursor MCP，类比 ASI06 | 已验 | 已修 | test_cve_memory | 跨会话持久化按双键撤回，旧无来源条目手工清理 |
