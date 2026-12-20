#!/usr/bin/env python3
"""Offline replay: desensitized group-chat fixture -> metrics.

Prob replay (default, CI-safe): fixture carries the recorded Laya
prob, only rules+thresholds re-run, deterministic and fast.  Real
Laya replay belongs on the host with the weights; export fixtures
from decisions.jsonl joined with inbox records, scrubbing openids
to u1/u2 (same person, same code) and dropping URLs/tokens.

Aliases and thresholds come from config.json (QQ_BRIDGE_CONFIG
overrides the path).  The metrics are compared against
tests/fixtures/replay_baseline.json: false-positive / false-negative
regressions exit non-zero so the replay is a merge gate.

Backend: default rules_only (CI-safe gate).  The baseline file is
partitioned by backend; torch replay must be run manually on a host
with weights via `--backend torch` (no torch baseline is committed).

Usage: python3 tests/replay.py [fixture.jsonl] [--backend NAME] [--sweep] [--no-gate]
Never edits config: parameter changes still go through real-test +
owner confirmation.
"""
import json
import os
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
BASELINE = FIXTURES / "replay_baseline.json"

sys.path.insert(0, str(ROOT))
import features  # noqa: E402


def load_config():
    override = os.environ.get("QQ_BRIDGE_CONFIG")
    path = Path(override) if override else ROOT / "config.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"replay: cannot read config {path}: {exc}")
    if not isinstance(cfg, dict):
        raise SystemExit(f"replay: config {path} is not a JSON object")
    if not isinstance(cfg.get("bot_aliases"), list):
        cfg["bot_aliases"] = []
    cfg.setdefault("local_decision_threshold", 0.3)
    return cfg


def decide(row, cfg):
    if row.get("mentions_others") and not row.get("mentions_bot"):
        return False, "rule_skip"
    social = features.assess_social(
        row["content"], aliases=cfg.get("bot_aliases") or [],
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


def metrics(rows, cfg):
    tp, fp, fn, tn, _buckets, _lengths = run(rows, cfg)
    n = tp + fp + fn + tn
    return {
        "n": n,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "fp_rate": round(fp / (fp + tn), 6) if fp + tn else 0.0,
        "fn_rate": round(fn / (fn + tp), 6) if fn + tp else 0.0,
    }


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


def check_baseline(rows, cfg, backend="rules_only"):
    try:
        all_baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"replay gate FAIL: cannot read baseline {BASELINE}: {exc}",
              file=sys.stderr)
        return False
    if isinstance(all_baseline.get("backends"), dict):
        baseline = all_baseline["backends"].get(backend)
    elif all_baseline.get("backend") == backend:
        baseline = all_baseline
    else:
        baseline = None
    if not isinstance(baseline, dict):
        print(f"replay gate FAIL: no baseline for backend={backend} in "
              f"{BASELINE} (run manually with --backend {backend} and add one)",
              file=sys.stderr)
        return False
    current = metrics(rows, cfg)
    failures = []
    if current["n"] != baseline.get("n"):
        failures.append(
            f"fixture size changed: n={current['n']} vs baseline n={baseline.get('n')}")
    if current["fp"] > int(baseline.get("fp", 0)):
        failures.append(
            f"false positives regressed: {current['fp']} > {baseline.get('fp')}")
    if current["fp_rate"] > float(baseline.get("fp_rate", 0.0)) + 1e-9:
        failures.append(
            f"false-positive rate regressed: {current['fp_rate']:.3f} > "
            f"{float(baseline.get('fp_rate', 0.0)):.3f}")
    if current["fn_rate"] > float(baseline.get("fn_rate", 0.0)) + 1e-9:
        failures.append(
            f"false-negative rate regressed: {current['fn_rate']:.3f} > "
            f"{float(baseline.get('fn_rate', 0.0)):.3f}")
    if failures:
        print("replay gate FAIL:", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return False
    print(f"replay backend={backend}")
    print("replay gate PASS (baseline: "
          f"FP={baseline.get('fp')} FN={baseline.get('fn')} "
          f"threshold={baseline.get('threshold')})")
    return True


def main():
    argv = sys.argv[1:]
    backend = "rules_only"
    positional = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--backend" and i + 1 < len(argv):
            backend = argv[i + 1]
            i += 2
            continue
        if not arg.startswith("--"):
            positional.append(arg)
        i += 1
    backend = os.environ.get("QQ_BRIDGE_REPLAY_BACKEND", "").strip() or backend
    path = Path(positional[0]) if positional else FIXTURES / "replay_sample.jsonl"
    rows = [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]
    cfg = load_config()
    print(f"replay backend={backend}")
    report(rows, cfg)
    if "--sweep" in sys.argv:
        print("\nthreshold sweep (误触发/漏回):")
        for t in [0.20, 0.25, 0.30, 0.35, 0.40, 0.50, 0.60]:
            swept = dict(cfg, local_decision_threshold=t)
            _tp, fp, fn, _tn, _b, _l = run(rows, swept)
            print(f"  {t:.2f}: FP={fp} FN={fn}")
    if "--no-gate" not in sys.argv and not check_baseline(rows, cfg, backend):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
