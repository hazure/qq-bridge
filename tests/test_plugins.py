#!/usr/bin/env python3
"""L1: per-plugin contract tests.  Run: bash test.sh [plugin]"""
import asyncio
import importlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import features  # noqa: E402
from plugin_core import ToolContext, ToolRegistry, ToolResult  # noqa: E402
from plugins import discover, load_plugins, judge_chain  # noqa: E402

TOOL_PLUGINS = ["web", "memory", "timezone", "feedback", "sticker",
                "voice", "card", "vision", "media", "members",
                "reminder"]


def declared():
    out = {}
    for defs, _h, plugin, _k, _r, _g in features._tool_handlers():
        out.setdefault(plugin, []).extend(
            d["function"]["name"] for d in defs)
    return out


class PluginContract:
    plugin = ""

    def registry(self):
        reg = ToolRegistry()
        importlib.import_module(f"plugins.{self.plugin}").register(reg)
        return reg

    def test_registers_only_own_tools(self):
        self.assertEqual(sorted(self.registry().tools),
                         sorted(declared()[self.plugin]))

    def test_disabled_plugin_hidden_and_refused(self):
        reg = self.registry()
        cfg = {"plugins": {self.plugin: {"enabled": False}}}
        self.assertEqual(reg.definitions(cfg, "admin", "group"), [])
        name = next(iter(reg.tools))
        ctx = ToolContext(cfg=cfg, scene="group", bot_role="admin")
        result = reg.run(name, {}, ctx)
        self.assertIsInstance(result, ToolResult)
        self.assertFalse(result.ok)
        # async path must gate too (regression: it once skipped _enabled)
        result = asyncio.run(reg.run_async(name, {}, ctx))
        self.assertFalse(result.ok)

    def test_missing_extras_fail_in_words_not_exceptions(self):
        reg = self.registry()
        for name in reg.tools:
            ctx = ToolContext(cfg={}, scene="group", bot_role="admin")
            ctx.extras["_tool_name"] = name
            result = reg.run(name, {}, ctx)
            self.assertIsInstance(result, str, name)


for _name in TOOL_PLUGINS:
    globals()[f"Test{_name.title()}Plugin"] = type(
        f"Test{_name.title()}Plugin", (PluginContract, unittest.TestCase),
        {"plugin": _name})


class TestMembersRoleGate(unittest.TestCase):
    def test_member_never_sees_admin_tool(self):
        reg = load_plugins(force=True)
        names = [d["function"]["name"] for d in
                 reg.definitions({}, "member", "group")]
        self.assertNotIn("list_members", names)
        names = [d["function"]["name"] for d in
                 reg.definitions({}, "admin", "private")]
        self.assertNotIn("list_members", names)  # group_only


class TestJudgePlugins(unittest.TestCase):
    def test_discover_and_chain_order(self):
        self.assertEqual(len(discover()), 13)
        chain = judge_chain()
        self.assertEqual([j.name for j in chain.judges],
                         ["moderation", "mentions_others",
                          "already_answered", "silence_streak"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
