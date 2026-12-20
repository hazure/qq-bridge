# 记忆

机器人自己管记忆，不用群友提醒「记住」。

## 工具

- `memory_save(content, scope, tags, reason)`：自主存喜好/约定/日子/梗/关系，带人名+类别标签
- `memory_recall(query, tag, limit)`：忘了先查再答；结果带认人标注与「已更新，原来是…」
- `memory_update(match, content)`：记错被纠正时改旧条目，旧版保留为历史不再注入
- `memory_forget(match)`：软删除，文件里保留 status=deleted

兜底通道：回复里的 `[记住:...]` 标记、群友 @她说「记住xxx」、相关记忆自动注入（top-k 截断，不全塞）。

## 条目与排序

每条带来源/时间/置信度/标签/活跃度。置信度：群友命令与纠正 1.0、工具自记 0.85、标记自记 0.75。检索按关键词二元组+标签+时间+活跃度+置信度重排；常用优先、长期未用降权、命中续 TTL、重复巩固升权。公式就是这组加权排序，没有向量库——当前规模 JSON 足够，检索变慢时再升级嵌入/SQLite，条目结构不用改。

## 认人

记忆自动绑定发言者 openid（调度层注入，模型不填）并带 `oid-xxxxxx` 标签；同昵称不同人不串记。`state/identities.json` 长期观察昵称历史/发言次数/首次与最近出现，生成上下文带当前发言者身份卡；改昵称会提示用 update 修正称呼记忆。新人只见过一两次不下定论。

## 文件与指标

`state/memories.json` 即导出格式（按群/用户 scope）；`state/memory_stats.json` 记 recall 命中率与 save/update/forget 次数。开关与上限见 config.md 的 `memory_*`。

## 旧条目清理（缺少 source_chat_id）

撤回自动联动只对带 `(source_chat_id, source_msg_id)` 的新条目生效；缺少 `source_chat_id` 的旧条目不会被自动删除（避免跨群撞 ID 误删），但注入时仍带 `[UNTRUSTED:memory]`。手动清理：

1. 先停止看门狗和桥。`list` 可在线运行，`clean` 检查 PID 并申请独占维护锁。运行中或无法确认停服时拒绝清理，`--yes` 只跳过人工确认。桥和看门狗运行期间持有共享锁。清理期间启动会立即返回 75，维护结束后再启动。清理脚本替换前逐字节比较原文件，发现变更则中止。
2. 列出候选：
   `python3 scripts/clean_legacy_memory.py list --group <group_openid> --since-days 30`
3. 备份并删除确认的条目：
   `python3 scripts/clean_legacy_memory.py clean --group <group_openid> --id <id>`
4. 重启即可；备份位于 `state/memories.backup.<时间>.json`（0600），确认无误后可自行轮转删除。
