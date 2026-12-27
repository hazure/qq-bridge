#!/usr/bin/env python3
"""Plugin core: unified Tool contract, registry, judge chain.

No bridge imports here — plugins depend on this module, never the
other way round, so a new capability is a new plugins/<name>/
directory instead of another edit to features.py/daemon.py.
"""
from __future__ import annotations

import inspect
import json
import math
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

ROLE_RANK = {"member": 0, "admin": 1, "owner": 2}


def approved_call(text):
    """Parse only the original sender's complete, explicit request."""
    parts = str(text or '').split(maxsplit=2)
    if len(parts) != 3 or parts[0] != '/tool':
        return None
    try:
        args = json.loads(parts[2])
    except (ValueError, RecursionError):
        return None
    return (parts[1], args) if isinstance(args, dict) else None


def valid_arguments(value, schema):
    kind = schema.get('type', 'object')
    if kind == 'object':
        props = schema.get('properties', {})
        return (isinstance(value, dict) and value.keys() <= props.keys()
                and set(schema.get('required', ())) <= value.keys()
                and all(valid_arguments(v, props[k]) for k, v in value.items()))
    if kind == 'array':
        return isinstance(value, list) and all(valid_arguments(v, schema['items']) for v in value)
    if kind in ('number', 'integer'):
        if type(value) is not int and not (kind == 'number' and type(value) is float and math.isfinite(value)):
            return False
        if not schema.get('minimum', value) <= value <= schema.get('maximum', value):
            return False
    elif kind == 'string':
        if not isinstance(value, str) or not schema.get('minLength', 0) <= len(value) <= schema.get('maxLength', len(value)):
            return False
    elif kind != 'boolean' or type(value) is not bool:
        return False
    return 'enum' not in schema or value in schema['enum']

# Tools in these plugins perform network/QQ outbound I/O and must not
# even appear in the model tool list while offline_safe is active.
OFFLINE_BLOCKED_PLUGINS = frozenset({
    "web", "vision", "voice", "media", "members",
})


def offline_safe_mode(cfg: dict = None) -> bool:
    if os.environ.get("QQ_BRIDGE_OFFLINE_SAFE") == "1":
        return True
    cfg = cfg or {}
    return (str(cfg.get("runtime_mode") or cfg.get("mode") or "")
            == "offline_safe") or cfg.get("offline_safe") is True


class ToolResult(str):
    """Tool output.  Str subclass so legacy callers that treat the
    result as reply text keep working; ``ok``/``tool`` let dispatch
    tell a refusal apart from content without parsing Chinese."""

    ok: bool
    tool: str

    def __new__(cls, text: str, ok: bool = True, tool: str = ""):
        obj = super().__new__(cls, text)
        obj.ok, obj.tool = ok, tool
        return obj


@dataclass
class ToolContext:
    """Everything a tool run may need, injected by dispatch.

    The model only supplies ``args``; identity, scene, stores and
    the bot's group role come from here and cannot be forged.
    """
    cfg: dict = field(default_factory=dict)
    scene: str = "private"          # group | private
    chat_id: str = ""
    bot_role: str = "unknown"       # member|admin|owner|unknown
    trace_id: str = ""              # QQ msg_id, joins DS/QQ ids
    sender: str = ''
    member_role: str = 'unknown'
    approval: Optional[tuple] = None
    extras: dict = field(default_factory=dict)

    def get(self, key: str, default: Any = None) -> Any:
        return self.extras.get(key, default)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict                # JSON Schema
    run: Callable                   # (args, ctx) -> str | awaitable
    requires_role: Optional[str] = None   # None | admin | owner
    plugin: str = ""
    config_keys: tuple = ()         # legacy cfg switches, all must pass
    group_only: bool = False

    def definition(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description,
            "parameters": self.parameters}}

    def role_allowed(self, bot_role: str) -> bool:
        if not self.requires_role:
            return True
        if bot_role not in ROLE_RANK or self.requires_role not in ROLE_RANK:
            return False
        return ROLE_RANK[bot_role] >= ROLE_RANK[self.requires_role]


def plugin_config(cfg: dict, plugin: str) -> dict:
    plugins = (cfg or {}).get("plugins")
    if isinstance(plugins, dict):
        sub = plugins.get(plugin)
        if isinstance(sub, dict):
            return sub
    return {}


class ToolRegistry:
    """dict[str, Tool] + dynamic definitions + pre-call role gate."""

    def __init__(self):
        self.tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> Tool:
        if tool.name in self.tools:
            raise ValueError(f"duplicate tool: {tool.name}")
        self.tools[tool.name] = tool
        return tool

    def register_definition(self, definition: dict, run: Callable,
                            **kw) -> Tool:
        fn = definition["function"]
        return self.register(Tool(
            name=fn["name"], description=fn.get("description", ""),
            parameters=fn.get("parameters") or {}, run=run, **kw))

    def get(self, name: str) -> Optional[Tool]:
        return self.tools.get(name)

    def _enabled(self, tool: Tool, cfg: dict) -> bool:
        if offline_safe_mode(cfg) and tool.plugin in OFFLINE_BLOCKED_PLUGINS:
            return False
        policy = plugin_config(cfg, tool.plugin)
        if policy.get('enabled') is not True or not isinstance(policy.get('allowFrom'), list) or not policy['allowFrom']:
            return False
        return all(cfg.get(k) is True for k in tool.config_keys)

    def available(self, cfg: dict, bot_role: str = "unknown",
                  scene: str = "private") -> list:
        return [t for t in self.tools.values()
                if self._enabled(t, cfg or {})
                and t.role_allowed(bot_role)
                and not (t.group_only and scene != "group")]

    def definitions(self, cfg: dict, bot_role: str = "unknown",
                    scene: str = "private") -> list:
        return [t.definition()
                for t in self.available(cfg, bot_role, scene)]

    def _gate(self, name: str, args: dict, ctx: ToolContext) -> Optional[ToolResult]:
        # Permission lives in dispatch, not the prompt: the model can
        # hallucinate a call, so role/enabled are re-checked here.
        tool = self.tools.get(name)
        if tool is None:
            return ToolResult(f"未知工具：{name}", ok=False, tool=name)
        if not tool.role_allowed(ctx.bot_role) or not tool.role_allowed(ctx.member_role):
            return ToolResult(
                f"没调：{name} 需要{tool.requires_role}权限，"
                "我在这个群只是普通成员，做不了。",
                ok=False, tool=name)
        if (not self._enabled(tool, ctx.cfg or {}) or not ctx.sender
                or (tool.group_only and ctx.scene != 'group')):
            return ToolResult(f"工具调用失败：{name} 未启用。",
                              ok=False, tool=name)
        allowed = plugin_config(ctx.cfg, tool.plugin)['allowFrom']
        # '*' is narrowly scoped: feedback may record local Problem.md notes
        # from any sender; web tools and vision keep the existing group-only
        # open mode (vision still has its directed/relevance hard gate).
        # Other plugins still require an explicit sender match.
        wildcard_ok = ('*' in allowed and (
            tool.plugin == 'feedback'
            or (ctx.scene == 'group' and (
                (tool.plugin == 'web'
                 and name in ('web_fetch', 'web_search',
                              'android_package_lookup'))
                or (tool.plugin == 'vision' and name == 'see_image')))))
        if not wildcard_ok and ctx.sender not in allowed:
            return ToolResult(f"工具调用失败：{name} 无权限。", ok=False, tool=name)
        if (not valid_arguments(args, tool.parameters) or ctx.approval != (name, args)
                or not valid_arguments(ctx.approval[1], tool.parameters)):
            return ToolResult('工具参数或本轮授权不匹配。', ok=False, tool=name)
        ctx.approval = None
        return None

    def run(self, name: str, args: dict, ctx: ToolContext) -> ToolResult:
        blocked = self._gate(name, args, ctx)
        if blocked is not None:
            return blocked
        result = self.tools[name].run(args or {}, ctx)
        if inspect.isawaitable(result):
            raise TypeError(f"tool {name} is async; use run_async")
        return ToolResult(str(result), tool=name)

    async def run_async(self, name: str, args: dict,
                        ctx: ToolContext) -> ToolResult:
        blocked = self._gate(name, args, ctx)
        if blocked is not None:
            return blocked
        result = self.tools[name].run(args or {}, ctx)
        if inspect.isawaitable(result):
            result = await result
        return ToolResult(str(result), tool=name)


# ── judge chain ───────────────────────────────────────────────────

class Decision(Enum):
    PASS = "pass"       # no opinion / let it through
    BLOCK = "block"     # stop: do not reply (reason attached)
    DEFER = "defer"     # hand to the next stage (e.g. Laya judge)


@dataclass
class JudgeVerdict:
    decision: Decision = Decision.PASS
    reason: str = ""
    path: str = ""              # decision_path for the log
    threshold_delta: float = 0.0
    data: dict = field(default_factory=dict)


@dataclass
class JudgeContext:
    # ``event`` is the parsed QQ message record; the field keeps its
    # historical name because daemon/judges already pass record=.
    record: dict = field(default_factory=dict)

    @property
    def event(self) -> dict:
        return self.record
    cfg: dict = field(default_factory=dict)
    recent: list = field(default_factory=list)
    extras: dict = field(default_factory=dict)

    def get(self, key: str, default: Any = None) -> Any:
        return self.extras.get(key, default)


class Judge:
    """One link in the chain. Subclasses set name/priority/stage."""
    name = "judge"
    priority = 100
    stage = "pre"               # pre | post

    def judge(self, ctx: JudgeContext) -> JudgeVerdict:
        return JudgeVerdict()


class JudgeChain:
    """Priority-ordered PreJudge/PostJudge chain.

    First BLOCK wins; DEFER stops the chain and hands over to the
    probabilistic judge; threshold deltas accumulate for decide_prob.
    """

    def __init__(self):
        self.judges: list = []

    def register(self, judge: Judge) -> Judge:
        self.judges.append(judge)
        self.judges.sort(key=lambda j: j.priority)
        return judge

    def run(self, stage: str, ctx: JudgeContext) -> JudgeVerdict:
        total = JudgeVerdict()
        for judge in self.judges:
            if judge.stage != stage:
                continue
            verdict = judge.judge(ctx)
            total.threshold_delta += verdict.threshold_delta
            total.data.update(verdict.data)
            if verdict.decision in (Decision.BLOCK, Decision.DEFER):
                verdict.threshold_delta = total.threshold_delta
                verdict.data = {**total.data, **verdict.data}
                return verdict
        return total
