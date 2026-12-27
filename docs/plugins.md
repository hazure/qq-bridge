# 插件

功能是插件化的：加能力不用改 daemon/features 核心路径。现状：内置 13 个插件目录主要是注册壳，工具/判定实现仍集中在 features.py / plugins/judges_impl.py；插件接口已可用，新插件可以自带实现。

## 加一个工具插件

```
plugins/<名字>/
  plugin.json     # {name, priority, bridge_version, config}
  __init__.py     # register(registry)
```

`register(registry)` 里把 `plugin_core.Tool` 注册进共享注册表：

```python
from plugin_core import Tool

def register(registry):
    registry.register(Tool(
        name="my_tool", description="给模型看的说明",
        parameters={"type": "object", "properties": {}},
        run=lambda args, ctx: "结果文本",   # ctx: ToolContext
        requires_role=None,                  # None | "admin" | "owner"
        plugin="my_plugin", group_only=False))
```

- 加载：启动时 importlib 按 `priority` 扫描；坏插件记日志跳过、全坏回退内置工具，绝不无工具运行
- 兼容：`bridge_version` 与当前桥版本不兼容的插件跳过并警告（自动更新回滚时防版本错配）
- 开关分两套：工具插件看 `config.json` 的 `plugins.<名字>.enabled=false`（每轮生成工具列表时热生效；旧的 `Tool.config_keys` 仍逐个检查）；判定插件（`moderation` / `judges`）在加载时只看各自 `plugins/<名字>/plugin.json` 的 `config.enabled`，改它需要重启，`config.json` 的 `plugins.<判定插件名>.enabled` 当前不生效。密钥/角色相关配置重启生效，避免运行时被改坏
- 权限：注册不等于授权。`enabled=true`、非空 `allowFrom`、全部功能开关、当前发送者、单次 `/tool 名称 JSON` 和参数 schema 必须同时通过；`allowFrom: ["*"]` 仅对 `feedback` 全场景、`web` 群聊和 `vision` 群聊（且视觉工具仍受指向/相关性与限频硬门禁）生效，其余插件必须显式匹配发送者。`feedback` 的 `feature_feedback` 可在普通回复中自然调用并把问题/口述需求记入工作区 `Problem.md`（仍需插件启用、允许发送者与 schema 校验）；`web_search`、`android_package_lookup` 与满足视觉配置和 `plugins.vision` 策略的 `see_image` 也可按同样收窄规则在普通回复中自然提供。`requires_role` 同时检查发言者和机器人，不接受模型自报身份。例见 config.md。
- 失败隔离：工具抛异常由调度层记日志并返回失败文本，主流程继续；外部依赖（搜索等）超时是常态，handler 自己处理
- 工具裁剪：`definitions()` 按场景（群/私聊）、角色、开关生成，不全量灌给模型，控 token 与误调用

## 加一个判定环节

子类 `plugin_core.Judge`，声明 `name/priority/stage`（pre/post），`judge(ctx) -> JudgeVerdict`，在插件 `register(chain)` 里 `chain.register(...)`。顺序靠 priority 显式声明，不靠 import 顺序。注意：当前 daemon 只执行 stage="pre"；stage="post" 仅保留接口，尚未接入调度。

## 内置插件

web / memory / timezone / feedback / sticker / voice / card / vision / media / members / reminder（工具），moderation / judges（判定链）。当前实现仍在 features.py，插件层只负责注册契约；新插件可自带实现。
