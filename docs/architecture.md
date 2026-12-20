# 架构

## 一条群消息的流程

```
QQ 事件 → 解析成 event(record) → 判定链 pre_judge → 决策 → 生成 → 发送/后处理
```

1. **事件解析**（daemon `on_message_event`）：SDK 事件归一成 record dict：scene/content/mentions/author.member_role/引用关系。输入是原始事件，输出 record；bot 自己发的、重复 msg_id、非白名单私聊在这里丢弃。
2. **判定链 pre_judge**（`plugin_core.JudgeChain`，priority 升序）：群管信号(10) → @别人防抢答(20) → 已有人接(30) → 连续沉默(40)。每环返回 `JudgeVerdict`：PASS 继续、BLOCK 沉默（带 decision_path 写日志）、DEFER 交给概率判断。阈值增量累加。
3. **决策**：@她/喊别名/指向性疑问直接回；其余走本地 Laya 三阶段概率判断，与分桶阈值（directed/question/generic/chat/rhetorical）+ 社交属性 + 判定链增量比较，不确定带默认沉默。决策写 `state/decisions.jsonl`（decision_path/scenario/threshold）。
4. **生成**：DeepSeek function calling，工具列表由注册表按场景/角色/开关动态生成；固定前缀保缓存，动态后缀放身份卡/记忆/当前消息/时间。
5. **发送/后处理**：分段、打字延迟、引用气泡、markdown 降级、表情包/语音等富媒体。当前没有发送后钩子（post_send 尚未实现）。

## 钩子：能挂哪、不能挂哪

当前真正接入调度的挂点只有以下两个：

| 钩子 | 位置 | 用途 |
|---|---|---|
| `pre_judge` | 判定链，Laya 之前 | 规则拦截、阈值调整（Judge 子类，声明 priority） |
| `tool` | ToolRegistry | 模型可调用能力（Tool：name/description/parameters/requires_role/run） |

预留但未接入：`post_judge` 只有 `Judge.stage = "post"` 的数据结构和 `JudgeChain.run(stage)` 接口，daemon 当前从不调用 `run("post")`，也没有内置实现。`post_send` 尚未实现，代码里没有发送后钩子；统计/存档等副作用请走现有主流程，不要假装能挂插件。新增挂点前先改本文档再改代码。

不支持：改事件解析、绕过判定链直接发消息、插件间直接调用对方内部状态。

## 权限在调度层，不在 prompt

工具的 `requires_role` 由 `ToolRegistry._gate` 在调用前拦，`definitions()` 生成时也按角色/场景裁剪——普通成员时群管工具根本不出现在工具列表里。prompt 里写「只有管理员才能…」只是说明，不是防线；模型幻觉出调用也会被调度层拒绝。机器人角色来自事件 `member_role` + 成员接口探测缓存（`state/bot_roles.json`），unknown 时不宣称管理员。

## 状态归属

- 核心：`state/identities.json`（身份）、`state/memories.json`（记忆）、`state/bot_roles.json`、`state/decisions.jsonl`
- 插件：反馈队列 `state/feedback.jsonl`、API 故障 `state/api_issues.jsonl`（与反馈分流，永不混队列）、提醒/禁言/好感度/存档等各自文件
- 规则：插件只写自己的状态；跨插件读走公开接口（如记忆工具）。状态写统一 per-file 锁 + 原子替换，防并发写坏 JSON。
- 状态格式兼容：当前没有自动兼容性校验。改动状态结构时须保证旧版能读新版写的数据（回滚路径），并在本地验证；updater 切换前备份 state 只作最后兜底。

## 保活与更新（不属于业务逻辑）

看门狗（指数退避+上限告警）、自动更新（原子切换+健康检查+回滚）独立于插件系统，插件不得依赖或干预。健康端口与连接器 API 共用 8000，ThreadingHTTPServer 隔离慢请求，看门狗只看心跳文件。

## 工程约束

- 注释写为什么，不写是什么；命名统一 event/ctx/ToolResult；公开边界（插件/工具/API）带类型注解
- 运维会改的阈值/频率/开关/别名/敏感词/提示词进 config，代码只留默认值；只出现一次的常量不抽配置
- 插件失败隔离：加载/调用异常记日志降级跳过，不拖垮回复链
- 改判定/工具先跑 `bash test.sh` 与回放（tests/replay.py），误触发率不涨才合并
