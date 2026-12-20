#!/usr/bin/env python3
"""Local decision judge for qq-bridge: should the bot reply to this
group message? Runs the Laya multilingual decision model fully
locally — no external API is ever called for the judgment.

Resident subprocess protocol (JSON lines on stdin/stdout):
  in : {"id": <any>, "state": "<chat state text>", "threshold": 0.5}
  out: {"id": <any>, "reply": true/false, "prob": <P(reply)>,
        "choice": "reply"|"skip", "ms": <inference ms>}
On startup, after the model is loaded, prints {"ready": true}.
Weights are cached under state/laya-cache (HF_HOME) so restarts work
offline once downloaded.
"""
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("HF_HOME", os.path.join(BASE, "state", "laya-cache"))
# Offline after first download; harmless before it (download happens
# on first load only when cache is empty, handled below).
MODEL_ID = os.environ.get("LAYA_MODEL", "convaiinnovations/laya-multilingual")

QUESTION = {
    "should_reply": {
        "type": "choice",
        # Short English instructions separated best on Chinese samples
        # (reply 0.53-0.72 vs skip 0.10-0.36 at threshold 0.5);
        # long/Chinese phrasings collapsed toward one label.
        "instructions": "Should the chat robot reply to this group message?",
        "criteria": {
            "reply": "Message talks to the robot (Muse/AyaSanKo/机器人/猫娘) or asks it a question",
            "skip": "Message is chat between humans, not for the robot",
        },
    }
}


def load_agent():
    import laya

    cache = os.path.join(BASE, "state", "laya-cache")
    os.makedirs(cache, exist_ok=True)
    try:
        return laya.Agent(MODEL_ID)
    except Exception:
        # First run may need the network download; if HF offline env
        # leaked in, clear it and retry once.
        os.environ.pop("HF_HUB_OFFLINE", None)
        os.environ.pop("TRANSFORMERS_OFFLINE", None)
        return laya.Agent(MODEL_ID)


MODERATION_QUESTION = {
    "is_violation": {
        "type": "choice",
        # Group-moderation screen (2026-12-20): severe abuse, threats
        # or spam only.  Ordinary profanity / joking between friends
        # is explicitly "ok" — a false recall costs far more than a
        # missed one, and the daemon applies a conservative threshold.
        "instructions": "Is this group chat message a serious violation?",
        "criteria": {
            "violation": "Severe insult or abuse aimed at a person, "
                         "threats of violence, doxxing, or spam/scam ads",
            "ok": "Normal chat, joking, mild profanity, disagreement, "
                  "or complaining about things (not attacking a person)",
        },
    }
}


def judge(agent, state_text: str, threshold: float = 0.5):
    """Return (should_reply: bool, prob_reply: float, choice: str, ms)."""
    t0 = time.time()
    out = agent.predict(state_text, QUESTION)
    ms = (time.time() - t0) * 1000
    ans = out["answers"]["should_reply"]
    probs = ans.get("probabilities") or {}
    prob = float(probs.get("reply", 1.0 if ans.get("choice") == "reply" else 0.0))
    return prob >= threshold, prob, str(ans.get("choice")), ms


def judge_moderation(agent, state_text: str, threshold: float = 0.85):
    """Return (is_violation, prob_violation, choice, ms)."""
    t0 = time.time()
    out = agent.predict(state_text, MODERATION_QUESTION)
    ms = (time.time() - t0) * 1000
    ans = out["answers"]["is_violation"]
    probs = ans.get("probabilities") or {}
    prob = float(probs.get(
        "violation",
        1.0 if ans.get("choice") == "violation" else 0.0))
    return prob >= threshold, prob, str(ans.get("choice")), ms


AFFECTION_QUESTIONS = {
    # Boundary-case screen (2026-12-20): only sarcasm / ambiguous
    # directed messages reach here — clear insults and clear
    # non-insults are settled by daemon rules first.  Typed
    # questions: noul probability + intent choice + severity
    # score.  Daemon requires is_insult >= threshold (default
    # 0.8) AND intent=provocation before recording/triggering.
    "is_insult": {
        "type": "noul",
        "instructions": "Is this message insulting or mocking the "
                        "chat robot it is addressed to?",
        "criteria": {
            "true": "Insult, mockery, sarcastic put-down or "
                    "provocation aimed at the robot",
            "false": "Normal chat, question, joking with friends, "
                     "or complaining about other things",
        },
    },
    "intent": {
        "type": "choice",
        "instructions": "What is the sender's intent toward the robot?",
        "criteria": {
            "provocation": "Provoking, mocking or insulting the robot",
            "question": "Asking the robot a genuine question",
            "chat": "Idle chat, not really aimed at the robot",
        },
    },
    "is_joke": {
        "type": "noul",
        "instructions": "Is this message mainly a joke / playful "
                        "teasing (e.g. mock threats like telling "
                        "the boss/founder, tattling jokes) rather "
                        "than a serious insult?",
        "criteria": {
            "true": "Joke shell, playful teasing, mock threat",
            "false": "Serious insult or normal chat",
        },
    },
    "severity": {
        "type": "score",
        "instructions": "How severe is the insult/mockery toward "
                        "the robot, from 0 (none) to 10 (severe)?",
        "criteria": {"min": 0, "max": 10},
    },
}

# Fallback if this Laya build rejects noul/score types: same
# questions as plain choices, parsed by the same code path.
AFFECTION_QUESTIONS_FALLBACK = {
    "is_insult": {
        "type": "choice",
        "instructions": "Is this message insulting or mocking the "
                        "chat robot it is addressed to?",
        "criteria": {
            "insult": "Insult, mockery, sarcastic put-down or "
                      "provocation aimed at the robot",
            "ok": "Normal chat, question, or joking",
        },
    },
    "intent": AFFECTION_QUESTIONS["intent"],
    "is_joke": {
        "type": "choice",
        "instructions": "Is this mainly a joke / playful teasing "
                        "(mock threats, tattling jokes)?",
        "criteria": {
            "joke": "Joke shell, playful teasing",
            "serious": "Serious insult or normal chat",
        },
    },
}


def _answer_prob(ans, positive_keys):
    if not isinstance(ans, dict):
        return 0.0
    probs = ans.get("probabilities") or {}
    for key in positive_keys:
        if key in probs:
            return float(probs[key])
    for key in ("prob", "probability", "value", "score"):
        if isinstance(ans.get(key), (int, float)):
            return float(ans[key])
    choice = str(ans.get("choice") or "").lower()
    return 1.0 if choice in positive_keys else 0.0


def judge_affection(agent, state_text: str, threshold: float = 0.8):
    """Return (trigger, is_insult_prob, intent, severity, ms,
    is_joke_prob).

    Trigger requires prob >= threshold AND intent=provocation;
    the daemon re-checks both against its own config, this is
    the judge-side convenience flag."""
    t0 = time.time()
    try:
        out = agent.predict(state_text, AFFECTION_QUESTIONS)
    except Exception:
        out = agent.predict(state_text, AFFECTION_QUESTIONS_FALLBACK)
    ms = (time.time() - t0) * 1000
    answers = out.get("answers") or {}
    prob = _answer_prob(answers.get("is_insult"),
                        ("true", "insult", "yes"))
    if prob > 1.0:  # score-shaped answer normalized
        prob = min(1.0, prob / 10.0)
    intent_ans = answers.get("intent") or {}
    intent = str(intent_ans.get("choice") or "chat").lower()
    severity = _answer_prob(answers.get("severity"), ("score",))
    if severity <= 1.0 and severity > 0:
        severity = severity * 10.0
    joke = _answer_prob(answers.get("is_joke"),
                        ("true", "joke", "yes"))
    if joke > 1.0:
        joke = min(1.0, joke / 10.0)
    trigger = prob >= threshold and intent == "provocation"
    return trigger, prob, intent, severity, ms, joke


def main() -> int:
    agent = load_agent()
    # Warm up so the first real message is not the slow one.
    try:
        judge(agent, "群成员: 你好")
    except Exception as exc:
        # Reporting ready after a failed warmup hides a broken judge
        # until the first real message; stderr keeps stdout protocol.
        print(f"judge warmup failed: {exc}", file=sys.stderr, flush=True)
    print(json.dumps({"ready": True}), flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        if req.get("ping"):
            print(json.dumps({"ready": True}), flush=True)
            continue
        try:
            if req.get("kind") == "affection":
                hit, prob, intent, severity, ms, joke = \
                    judge_affection(
                        agent,
                        str(req.get("state") or ""),
                        float(req.get("threshold", 0.8)))
                resp = {
                    "id": req.get("id"),
                    "reply": hit,
                    "prob": round(prob, 4),
                    "choice": intent,
                    "intent": intent,
                    "severity": round(severity, 2),
                    "joke_prob": round(joke, 4),
                    "ms": round(ms, 1),
                }
            elif req.get("kind") == "moderation":
                hit, prob, choice, ms = judge_moderation(
                    agent,
                    str(req.get("state") or ""),
                    float(req.get("threshold", 0.85)),
                )
                resp = {
                    "id": req.get("id"),
                    "reply": hit,
                    "prob": round(prob, 4),
                    "choice": choice,
                    "ms": round(ms, 1),
                }
            else:
                reply, prob, choice, ms = judge(
                    agent,
                    str(req.get("state") or ""),
                    float(req.get("threshold", 0.5)),
                )
                resp = {
                    "id": req.get("id"),
                    "reply": reply,
                    "prob": round(prob, 4),
                    "choice": choice,
                    "ms": round(ms, 1),
                }
        except Exception as exc:  # never crash the pipe on one message
            resp = {"id": req.get("id"), "reply": False, "prob": 0.0,
                    "choice": "skip", "error": str(exc)[:200]}
        print(json.dumps(resp, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
