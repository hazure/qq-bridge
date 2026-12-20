# 插件

功能是插件化的：加能力不用改 daemon/features 核心路径。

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
- 开关：`config.json` 的 `plugins.<名字>.enabled=false` 热生效（工具列表每轮重读）；密钥/角色相关配置重启生效，避免运行时被改坏
- 权限：`requires_role` 在调度层拦，见 architecture.md
- 失败隔离：工具抛异常由调度层记日志并返回失败文本，主流程继续；外部依赖（搜索等）超时是常态，handler 自己处理
- 工具裁剪：`definitions()` 按场景（群/私聊）、角色、开关生成，不全量灌给模型，控 token 与误调用

## 加一个判定环节

子类 `plugin_core.Judge`，声明 `name/priority/stage`（pre/post），`judge(ctx) -> JudgeVerdict`，在插件 `register(chain)` 里 `chain.register(...)`。顺序靠 priority 显式声明，不靠 import 顺序。

## 内置插件

web / memory / timezone / feedback / sticker / voice / card / vision / media / members / reminder（工具），moderation / judges（判定链）。实现暂在 features.py，插件层负责注册契约；新插件可自带实现。
