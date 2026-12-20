#!/usr/bin/env python3
"""L3: fake QQ events through the judge chain + tool dispatch.

No SDK, no network: events are plain record dicts, the Laya prob is
injected, generation is asserted as call/no-call.  This is the
regression net for 分错人/抢答 behaviour.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import features  # noqa: E402
from plugin_core import JudgeContext, Decision  # noqa: E402
from plugins import judge_chain, load_plugins  # noqa: E402

CFG = {"local_decision_threshold": 0.3,
       "decision_already_answered_penalty": 0.25}


def event(content, **kw):
    base = {"msg_id": "m1", "scene": "group", "content": content,
            "content_display": content, "sender_label": "u1",
            "user_openid": "u1", "group_openid": "g1",
            "mentions_bot": False, "mentions_others": False}
    base.update(kw)
    return base


def chain_verdict(ev, recent=None, **extras):
    ctx = JudgeContext(record=ev, cfg=CFG, recent=recent or [],
                       extras=extras)
    return judge_chain().run("pre", ctx)


class TestFakeEvents(unittest.TestCase):
    def test_mentions_others_blocked(self):
        v = chain_verdict(event("@u2 你看", mentions_others=True),
                          mentions_others_blocked=True)
        self.assertEqual(v.decision, Decision.BLOCK)
        self.assertEqual(v.path, "rule_skip")

    def test_plain_chat_passes_chain_to_prob_judge(self):
        v = chain_verdict(event("今天火锅好吃"))
        self.assertEqual(v.decision, Decision.PASS)

    def test_prob_decision_by_scenario(self):
        # Same prob, different bucket: directed replies, generic skips.
        for text, prob, want in [
                ("诺喵莉这个怎么弄", 0.42, True),
                ("有人知道这个怎么弄吗", 0.42, False),
                ("难道你不知道吗", 0.42, False)]:
            social = features.assess_social(
                text, aliases=["诺喵莉", "喵莉"], cfg=CFG)
            threshold = features.effective_threshold(0.3, social, CFG)
            action, _path, _r = features.decide_prob(prob, threshold, CFG)
            self.assertEqual(action == "reply", want,
                             (text, social, threshold))

    def test_tool_dispatch_role_gate(self):
        from plugin_core import ToolContext
        reg = load_plugins(force=True)
        ctx = ToolContext(cfg={}, scene="group", bot_role="member")
        result = reg.run("list_members", {}, ctx)
        self.assertFalse(result.ok)
        self.assertIn("普通成员", result)


if __name__ == "__main__":
    unittest.main(verbosity=1)
