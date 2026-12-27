#!/usr/bin/env python3
"""L1: per-plugin contract tests.  Run: bash test.sh [plugin]"""
import asyncio
import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import features  # noqa: E402
import plugins as plugins_mod  # noqa: E402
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


class TestPluginFailureEvents(unittest.TestCase):
    def test_discover_isolates_bad_and_non_dict_manifests(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for name, payload in (
                ("broken", "{bad json"),
                ("arrayize", json.dumps(["SECRET_ITEM"])),
                ("valid", json.dumps({"name": "valid", "priority": 5})),
            ):
                folder = base / name
                folder.mkdir()
                (folder / "plugin.json").write_text(
                    payload, encoding="utf-8")
            with self.assertLogs(plugins_mod.logger,
                                 level="WARNING") as logs:
                found = discover(base)
            self.assertEqual([item["name"] for item in found], ["valid"])
            out = "\n".join(logs.output)
            self.assertIn("plugin_event stage=discover "
                          "category=manifest_invalid plugin=broken", out)
            self.assertIn("plugin_event stage=discover "
                          "category=manifest_invalid plugin=arrayize", out)
            self.assertNotIn("SECRET_ITEM", out)

    def test_load_plugin_failure_categories_and_fallbacks(self):
        saved = dict(plugins_mod._LOADED)
        metas = [
            {"name": "vision", "priority": 1, "bridge_version": ">=99"},
            {"name": "media", "priority": 2},
            {"name": "card", "priority": 3},
            {"name": "sticker", "priority": 4,
             "config": {"enabled": False}},
        ]
        secret = RuntimeError("SECRET_PLUGIN_EXC")

        def fake_import(module_name):
            if module_name == "plugins.media":
                raise secret
            if module_name == "plugins.card":
                def bad_register(_registry):
                    raise secret
                return types.SimpleNamespace(register=bad_register)
            if module_name == "plugins.sticker":
                return types.SimpleNamespace(
                    register=lambda _registry: None)
            raise secret

        try:
            with patch.object(plugins_mod, "discover", return_value=metas), \
                    patch.object(plugins_mod.importlib, "import_module",
                                 side_effect=fake_import):
                with self.assertLogs(plugins_mod.logger,
                                     level="WARNING") as logs:
                    load_plugins(force=True)
                report = plugins_mod.load_report()
            self.assertEqual(report, [
                ("vision", "incompatible"),
                ("media", "failed"),
                ("card", "failed"),
                ("sticker", "disabled"),
                ("_builtin", "fallback"),
            ])
            out = "\n".join(logs.output)
            self.assertIn("plugin_event stage=load "
                          "category=incompatible plugin=vision index=0", out)
            self.assertIn("plugin_event stage=load "
                          "category=import_failed plugin=media index=1", out)
            self.assertIn("plugin_event stage=load "
                          "category=register_failed plugin=card index=2", out)
            self.assertNotIn("SECRET_PLUGIN_EXC", out)
            self.assertNotIn(">=99", out)
        finally:
            plugins_mod._LOADED.clear()
            plugins_mod._LOADED.update(saved)

    def test_failure_event_helper_sanitizes_fallbacks(self):
        with self.assertLogs(plugins_mod.logger, level="WARNING") as logs:
            plugins_mod._log_plugin_failure(
                "bogus", "bogus_category", "Bad Name", "bad-index")
        out = "\n".join(logs.output)
        self.assertIn("plugin_event stage=load category=other "
                      "plugin=- index=0", out)
        self.assertNotIn("Bad Name", out)


if __name__ == "__main__":
    unittest.main(verbosity=1)
