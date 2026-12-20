#!/usr/bin/env python3
"""Non-gating daemon.py coverage trend warning.

Usage: scripts/daemon_coverage_trend.py daemon-coverage.json baseline.json
The trend check warns without blocking merges. Use --update-baseline
only for a reviewed local baseline change.
"""
import argparse
import json
import os
from decimal import Decimal
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('coverage', type=Path)
    parser.add_argument('baseline', type=Path)
    parser.add_argument('--update-baseline', action='store_true')
    args = parser.parse_args()
    try:
        cov = json.loads(args.coverage.read_text(encoding='utf-8'))
        base = json.loads(args.baseline.read_text(encoding='utf-8'))
        cur = Decimal(str(cov['files']['daemon.py']['summary']['percent_covered']))
        ref = Decimal(str(base['percent']))
        threshold = Decimal(str(base.get('warn_drop_percent', 0.1)))
        if not (0 <= cur <= 100 and 0 <= ref <= 100 and threshold > 0):
            raise ValueError('invalid percentages')
    except Exception as exc:
        print(f"daemon coverage trend: unable to compare ({exc})")
        return 2 if args.update_baseline else 0
    delta = cur - ref
    relative = f'{delta * 100 / ref:+.2f}%' if ref else 'N/A'
    warning = delta <= -threshold
    msg = (f"{'WARNING' if warning else 'OK'} daemon.py {ref:.2f}% → {cur:.2f}% "
           f"({delta:+.2f} pp, relative {relative}, warning at -{threshold} pp)")
    print(('::warning::' if warning else '') + msg)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    for module, target in base.get('modules', {}).items():
        pct = cov['files'][module]['summary']['percent_covered']
        line = f'{module}: {pct:.2f}% (target {target}%)'
        print(('::warning::' if pct < target else '') + line)
        msg += '\n\n' + line
    if summary:
        try:
            with open(summary, 'a', encoding='utf-8') as fh:
                fh.write(f'### daemon.py coverage trend\n\n{msg}\n')
        except OSError as exc:
            print(f'Unable to append summary: {exc}')
    if args.update_baseline:
        base['percent'] = float(cur)
        args.baseline.write_text(json.dumps(base, indent=2) + '\n', encoding='utf-8')
        print(f'Updated {args.baseline}')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
