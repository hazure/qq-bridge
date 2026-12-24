#!/usr/bin/env python3
"""L1: built-in tool-group contract tests (monolith, no plugins).

Run: bash test.sh [group]
"""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import features  # noqa: E402
from features import ToolContext, ToolResult, ToolTable  # noqa: E402

TOOL_GROUPS = ["web", "memory", "timezone", "feedback", "sticker",
               "voice", "card", "vision", "media", "members",
               "reminder"]


def declared():
    out = {}
    for defs, _h, group, _k, _r, _g in features._tool_handlers():
        out.setdefault(group, []).extend(
            d["function"]["name"] for d in defs)
    return out


class GroupContract:
    group = ""

    def table(self):
        tools = [t for t in features.build_tool_table().tools.values()
                 if t.group == self.group]
        return ToolTable(tools)

    def test_only_own_tools(self):
        self.assertEqual(sorted(self.table().tools),
                         sorted(declared()[self.group]))

    def test_disabled_group_hidden_and_refused(self):
        reg = self.table()
        cfg = {"tools": {self.group: {"enabled": False}}}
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
        reg = self.table()
        for name in reg.tools:
            ctx = ToolContext(cfg={}, scene="group", bot_role="admin")
            ctx.extras["_tool_name"] = name
            result = reg.run(name, {}, ctx)
            self.assertIsInstance(result, str, name)


for _name in TOOL_GROUPS:
    globals()[f"Test{_name.title()}Group"] = type(
        f"Test{_name.title()}Group", (GroupContract, unittest.TestCase),
        {"group": _name})


class TestMembersRoleGate(unittest.TestCase):
    def test_member_never_sees_admin_tool(self):
        reg = features.build_tool_table()
        names = [d["function"]["name"] for d in
                 reg.definitions({}, "member", "group")]
        self.assertNotIn("list_members", names)
        names = [d["function"]["name"] for d in
                 reg.definitions({}, "admin", "private")]
        self.assertNotIn("list_members", names)  # group_only


class TestMonolithShape(unittest.TestCase):
    def test_table_is_fixed_no_registration(self):
        reg = features.build_tool_table()
        self.assertEqual(len(reg.tools), 17)
        self.assertFalse(hasattr(reg, "register"))
        self.assertFalse(hasattr(reg, "register_definition"))

    def test_legacy_plugins_config_still_read(self):
        # Pre-monolith deployment configs keep working.
        cfg = {"web_tools_enabled": True,
               "plugins": {"web": {"enabled": True,
                                   "allowFrom": ["*"]}}}
        names = [d["function"]["name"] for d in
                 features.tool_definitions(cfg, "member", "group")]
        self.assertIn("web_search", names)
        # New tools section wins over the legacy one.
        cfg["tools"] = {"web": {"enabled": False, "allowFrom": ["*"]}}
        names = [d["function"]["name"] for d in
                 features.tool_definitions(cfg, "member", "group")]
        self.assertNotIn("web_search", names)


class TestWildcardAllowFrom(unittest.TestCase):
    def test_wildcard_matches_private_sender(self):
        reg = features.build_tool_table()
        cfg = {"web_tools_enabled": True,
               "tools": {"web": {"enabled": True, "allowFrom": ["*"]}}}
        ctx = ToolContext(cfg=cfg, scene="private", sender="anyone",
                          approval=("web_search", {"query": "x"}))
        # Gate must pass (handler may fail upstream, but not on permission).
        result = reg.run("web_search", {"query": "x"}, ctx)
        self.assertNotIn("无权限", str(result))


class TestPreJudges(unittest.TestCase):
    def test_fixed_sequence(self):
        # moderation signal surfaces, never blocks alone
        v = features.run_pre_judges({}, {}, [], moderation_hit=True)
        self.assertFalse(v.blocked)
        self.assertTrue(v.data["moderation_hit"])
        # @-others blocks before any threshold math
        v = features.run_pre_judges(
            {}, {}, [], mentions_others_blocked=True,
            moderation_hit=True)
        self.assertTrue(v.blocked)
        self.assertEqual(v.reason, "mentions_others_not_bot")
        self.assertEqual(v.path, "rule_skip")
        self.assertEqual(v.threshold_delta, 0)
        # plain chat passes with no delta
        v = features.run_pre_judges({}, {}, [])
        self.assertFalse(v.blocked)
        self.assertEqual(v.threshold_delta, 0)


if __name__ == "__main__":
    unittest.main(verbosity=1)
