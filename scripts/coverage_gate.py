#!/usr/bin/env python3
"""Coverage no-drop gate: compare coverage.py JSON total against a committed baseline.

Usage: python scripts/coverage_gate.py coverage.json tests/fixtures/coverage_baseline.json
"""
import json
import sys
from pathlib import Path


def main():
    if len(sys.argv) < 3:
        print("usage: coverage_gate.py coverage.json baseline.json",
              file=sys.stderr)
        return 2
    cov = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    baseline = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
    current = float(cov["totals"]["percent_covered"])
    required = float(baseline["percent"])
    print(f"coverage current={current:.2f}% baseline={required:.2f}% "
          f"delta={current - required:+.2f}%")
    if current + 1e-6 < required:
        print(f"coverage gate FAIL: dropped below baseline "
              f"({required:.2f}%)", file=sys.stderr)
        return 1
    print("coverage gate PASS (no drop)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
