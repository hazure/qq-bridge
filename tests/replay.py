#!/usr/bin/env python3
"""Offline replay: desensitized group-chat fixture -> metrics.

Prob replay (default, CI-safe): fixture carries the recorded Laya
prob, only rules+thresholds re-run, deterministic and fast.  Real
Laya replay belongs on the host with the weights; export fixtures
from decisions.jsonl joined with inbox records, scrubbing openids
to u1/u2 (same person, same code) and dropping URLs/tokens.

Usage: python3 tests/replay.py [fixture.jsonl] [--sweep]
Reports FP/FN rates by scenario and reply-length stats; --sweep
scans local_decision_threshold.  Never edits config: parameter
changes still go through real-test + owner confirmation.
"""
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import features  # noqa: E402

ALIASES = ["诺喵莉", "诺喵", "喵莉", "aya", "机器人", "猫娘"]


def decide(row, cfg):
    if row.get("mentions_others") and not row.get("mentions_bot"):
        return False, "rule_skip"
    social = features.assess_social(
        row["content"], aliases=ALIASES,
        mentions_bot=row.get("mentions_bot", False), cfg=cfg)
    threshold = features.effective_threshold(
        cfg.get("local_decision_threshold", 0.3), social, cfg)
    action, path, _reason = features.decide_prob(
        row["prob"], threshold, cfg)
    return action == "reply", f"{social['scenario']}/{path}"


def run(rows, cfg):
    tp = fp = fn = tn = 0
    by_bucket = {}
    lengths = []
    for row in rows:
        if row.get("label") not in ("reply", "skip"):
            continue
        reply, bucket = decide(row, cfg)
        want = row["label"] == "reply"
        cell = by_bucket.setdefault(bucket, [0, 0, 0, 0])
        idx = (0 if reply and want else 1 if reply else
               2 if want else 3)
        cell[idx] += 1
        tp, fp, fn, tn = (tp + (idx == 0), fp + (idx == 1),
                          fn + (idx == 2), tn + (idx == 3))
        if reply and row.get("bot_reply_len"):
            lengths.append(row["bot_reply_len"])
    return tp, fp, fn, tn, by_bucket, lengths


def report(rows, cfg):
    tp, fp, fn, tn, by_bucket, lengths = run(rows, cfg)
    n = tp + fp + fn + tn
    print(f"n={n} TP={tp} FP={fp} FN={fn} TN={tn}")
    print(f"误触发率 FP/(FP+TN)={fp/(fp+tn):.3f}" if fp + tn else "误触发率 -")
    print(f"漏回率 FN/(FN+TP)={fn/(fn+tp):.3f}" if fn + tp else "漏回率 -")
    for bucket, (a, b, c, d) in sorted(by_bucket.items()):
        print(f"  {bucket}: TP={a} FP={b} FN={c} TN={d}")
    if lengths:
        print(f"回复长度 mean={statistics.mean(lengths):.0f} "
              f"p95={sorted(lengths)[max(0,int(len(lengths)*0.95)-1)]} "
              f"max={max(lengths)}")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    path = Path(args[0]) if args else Path(__file__).parent / \
        "fixtures/replay_sample.jsonl"
    rows = [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]
    cfg = {"local_decision_threshold": 0.3}
    report(rows, cfg)
    if "--sweep" in sys.argv:
        print("\nthreshold sweep (误触发/漏回):")
        for t in [0.20, 0.25, 0.30, 0.35, 0.40, 0.50, 0.60]:
            tp, fp, fn, tn, _b, _l = run(
                rows, {"local_decision_threshold": t})
            print(f"  {t:.2f}: FP={fp} FN={fn}")


if __name__ == "__main__":
    main()
