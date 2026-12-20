#!/usr/bin/env python3
"""Judge-chain links (step 3): moderation signal, @-others block,
already-answered, silence streak.  Each is a priority-ordered
PreJudge returning PASS/BLOCK/DEFER; daemon keeps the Laya stages
as the DEFER target.  Behaviour/log fields match the old inline
code exactly."""
from __future__ import annotations

import features
from plugin_core import (Decision, Judge, JudgeChain,
                         JudgeContext, JudgeVerdict)


class ModerationJudge(Judge):
    name, priority, stage = "moderation", 10, "pre"

    def judge(self, ctx: JudgeContext) -> JudgeVerdict:
        # Daemon runs the recall/remind flow before judging; here we
        # only surface the signal so later links/logs can see it.
        hit = ctx.get("moderation_hit")
        return JudgeVerdict(data={"moderation_hit": bool(hit)})


class MentionsOthersJudge(Judge):
    name, priority, stage = "mentions_others", 20, "pre"

    def judge(self, ctx: JudgeContext) -> JudgeVerdict:
        if ctx.get("mentions_others_blocked"):
            return JudgeVerdict(Decision.BLOCK,
                                "mentions_others_not_bot",
                                path="rule_skip",
                                data={"rule": "mentions_others"})
        return JudgeVerdict()


class AlreadyAnsweredJudge(Judge):
    name, priority, stage = "already_answered", 30, "pre"

    def judge(self, ctx: JudgeContext) -> JudgeVerdict:
        record = dict(ctx.record)
        record["_recv_ts"] = ctx.get("recv_ts")
        answered = features.already_answered(
            record, ctx.recent, ctx.cfg)
        if not answered:
            return JudgeVerdict()
        if answered.get("strength") == "strong":
            return JudgeVerdict(Decision.BLOCK, "already_answered",
                                path="already_answered",
                                data={"already_answered": answered})
        return JudgeVerdict(
            threshold_delta=float(ctx.cfg.get(
                "decision_already_answered_penalty", 0.25)),
            data={"already_answered": answered})


class SilenceStreakJudge(Judge):
    name, priority, stage = "silence_streak", 40, "pre"

    def judge(self, ctx: JudgeContext) -> JudgeVerdict:
        streak = ctx.get("silence_streak")
        if streak is None:
            return JudgeVerdict()
        penalty = streak.penalty(
            ctx.get("chat_key", ""), ctx.cfg,
            directed=bool(ctx.get("directed")),
            now=ctx.get("recv_ts"))
        return JudgeVerdict(
            threshold_delta=penalty,
            data={"silence_streak": {
                "count": streak.count(ctx.get("chat_key", "")),
                "penalty": penalty}})


def register_moderation(chain: JudgeChain) -> None:
    chain.register(ModerationJudge())


def register_judges(chain: JudgeChain) -> None:
    chain.register(MentionsOthersJudge())
    chain.register(AlreadyAnsweredJudge())
    chain.register(SilenceStreakJudge())
