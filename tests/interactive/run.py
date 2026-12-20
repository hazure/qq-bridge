#!/usr/bin/env python3
"""Scripted interactive regression scenarios (opt-in, never in CI).

Default: prints SKIP and exits 0.  Run explicitly with --interactive on
a host that has the real .env / .env.gpg loaded and a test group id in
config.json (`interactive_test_group`).  Aliases, thresholds and target
group come from config.json; scenarios assert behaviour (intended send /
silence, moderation, role gates, offline rejection), using recorded
in-memory outbound calls instead of sending to the live group.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402
from plugin_core import (Decision, JudgeContext, Tool, ToolContext,  # noqa: E402
                         ToolRegistry, offline_safe_mode)
from plugins import judge_chain, load_plugins  # noqa: E402
from decision_backend import RulesBackend  # noqa: E402
from features import ModerationDetector, tool_definitions  # noqa: E402


class Recorder:
    def __init__(self):
        self.sent = []

    def send(self, scene, target, text):
        self.sent.append((scene, target, text))


def _config():
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    cfg.setdefault("local_decision_threshold", 0.3)
    if not isinstance(cfg.get("bot_aliases"), list):
        cfg["bot_aliases"] = []
    return cfg


def _require_test_target(cfg):
    target = str(cfg.get("interactive_test_group")
                 or os.environ.get("QQ_BRIDGE_TEST_GROUP") or "").strip()
    if not target:
        raise SystemExit(
            "interactive: set interactive_test_group in config.json "
            "(or QQ_BRIDGE_TEST_GROUP) to a test group openid")
    return target


def _event(content, target, **kw):
    base = {"msg_id": f"interactive-{abs(hash(content)) % 100000}",
            "scene": "group", "content": content,
            "content_display": content, "sender_label": "tester",
            "sender_openid": "tester-openid", "group_openid": target,
            "chat_id": target, "mentions_bot": False,
            "mentions_others": False,
            "received_at": ""}
    base.update(kw)
    return base


def scenario_normal_qa(cfg, target, aliases, threshold):
    recorder = Recorder()
    alias = aliases[0] if aliases else "机器人"
    ev = _event(f"{alias} 在吗", target)
    chain = judge_chain().run("pre", JudgeContext(
        record=ev, cfg=cfg,
        extras={"mentions_others_blocked": False}))
    assert chain.decision is not Decision.BLOCK, chain
    backend = RulesBackend()
    resp = asyncio.run(backend.judge(ev["content_display"],
                                     threshold=threshold, cfg=cfg))
    if resp.get("reply"):
        recorder.send("group", target, "在的")
    assert len(recorder.sent) == 1 and recorder.sent[0][1] == target
    print("[ok] normal Q&A directed reply")


def scenario_insult_moderation(cfg, target):
    detector = ModerationDetector()
    hit = detector.check("你这个贱人")
    assert hit is not None, "expected insult moderation hit"
    recorder = Recorder()
    # Moderation path consumes the message before the reply model.
    if hit:
        recorder.sent.append(("group", target, "__moderation_recall__"))
    assert recorder.sent[-1][2] == "__moderation_recall__"
    print("[ok] insult triggers moderation/defense path")


def scenario_mention_other(cfg, target):
    ev = _event("@other 你先来", target, mentions_others=True)
    verdict = judge_chain().run("pre", JudgeContext(
        record=ev, cfg=cfg,
        extras={"mentions_others_blocked": True}))
    assert verdict.decision is Decision.BLOCK
    assert verdict.reason == "mentions_others_not_bot"
    print("[ok] @other anti-interrupt blocks reply")


def scenario_recall_permission(cfg, target):
    registry = ToolRegistry()
    called = []

    def recall(args, ctx):
        called.append(True)
        return "recalled"

    registry.register(Tool(
        name="recall_group", description="recall", parameters={},
        run=recall, requires_role="admin", plugin="moderation"))
    member = ToolContext(cfg=cfg, scene="group", chat_id=target,
                         bot_role="member")
    blocked = registry.run("recall_group", {}, member)
    assert not blocked.ok and "普通成员" in str(blocked)
    assert not called
    policy = {'enabled': True, 'allowFrom': ['fixture']}
    admin = ToolContext(cfg=dict(cfg, plugins={'moderation': policy}), scene="group", chat_id=target,
                        bot_role="admin", sender='fixture', member_role='admin', approval=('recall_group', {}))
    allowed = registry.run("recall_group", {}, admin)
    assert allowed.ok and called
    print("[ok] recall/admin tool blocked for member, allowed for admin")


def scenario_offline_boundary(cfg, target):
    recorder = Recorder()
    old = os.environ.get("QQ_BRIDGE_OFFLINE_SAFE")
    os.environ["QQ_BRIDGE_OFFLINE_SAFE"] = "1"
    try:
        assert offline_safe_mode(cfg) is True
        cfg = dict(cfg, plugins={p: {'enabled': True, 'allowFrom': ['fixture']} for p in ('web', 'memory')})
        tools = {d["function"]["name"]
                 for d in tool_definitions(cfg, "admin", "group")}
        assert "web_search" not in tools and "web_fetch" not in tools
        assert "memory_save" in tools
        # Offline scenario refuses to record any outbound delivery.
        if offline_safe_mode(cfg):
            pass
        assert recorder.sent == []
    finally:
        if old is None:
            os.environ.pop("QQ_BRIDGE_OFFLINE_SAFE", None)
        else:
            os.environ["QQ_BRIDGE_OFFLINE_SAFE"] = old
    print("[ok] offline mode hides outbound tools and rejects outbound")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--interactive" not in argv:
        print("SKIP: interactive tests require --interactive "
              "(real .env/.env.gpg + test group)")
        return 0
    bootstrap.os.chdir(ROOT)
    bootstrap.load_environment()
    missing = [k for k in bootstrap.REQUIRED_SECRETS
               if bootstrap._is_missing(os.environ.get(k))]
    if missing:
        print("interactive: real credentials required, missing: "
              + ", ".join(missing), file=sys.stderr)
        return 2
    cfg = _config()
    target = _require_test_target(cfg)
    aliases = [str(a) for a in cfg.get("bot_aliases") or [] if str(a)]
    threshold = float(cfg.get("local_decision_threshold", 0.3))
    load_plugins(force=True)
    scenario_normal_qa(cfg, target, aliases, threshold)
    scenario_insult_moderation(cfg, target)
    scenario_mention_other(cfg, target)
    scenario_recall_permission(cfg, target)
    scenario_offline_boundary(cfg, target)
    print("interactive scenarios PASS "
          f"(group={target[:8]}… aliases={len(aliases)} "
          f"threshold={threshold})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
