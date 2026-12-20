#!/usr/bin/env python3
"""List/clean legacy memories missing source_chat_id.

Usage:
  scripts/clean_legacy_memory.py list [--state-dir DIR] [--group ID]
                                      [--since-days N] [--before-days N]
  scripts/clean_legacy_memory.py clean --id ID [--id ID ...] [--yes]
                                      [--state-dir DIR]

"list" prints candidate legacy entries (missing source_chat_id) optionally
filtered by group scope substring and time window (entry 'at' epoch).
"clean" backs up state/memories.json to memories.backup.<timestamp>.json
(mode 0600) before removing the selected ids atomically.
"""
from __future__ import annotations

import argparse
import json
import os
import fcntl
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import features  # noqa: E402


def _state_default() -> Path:
    home = Path(os.environ.get("QQ_BRIDGE_HOME", ROOT))
    return home / "state"


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def cmd_list(args) -> int:
    path = Path(args.state_dir) / "memories.json"
    data = _load(path)
    now = time.time()
    rows = []
    for scope, entries in data.items():
        if not isinstance(entries, list):
            continue
        if args.group and scope != f"group:{args.group}":
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("source_chat_id"):
                continue
            if entry.get("status") not in (None, "active"):
                continue
            at = float(entry.get("at") or 0)
            if args.since_days and at < now - args.since_days * 86400:
                continue
            if args.before_days and at > now - args.before_days * 86400:
                continue
            rows.append((scope, entry))
    for scope, e in rows:
        print(f"{e.get('id')}\t{scope}\tat={float(e.get('at') or 0):.0f}"
              f"\tsource_msg_id={e.get('source_msg_id') or '-'}"
              f"\ttext={str(e.get('text') or '')[:60]!r}")
    print(f"candidates={len(rows)}; they still inject as [UNTRUSTED:memory] "
          "but are not linked by automatic retraction; confirm before clean")
    return 0


def cmd_clean(args) -> int:
    state = Path(args.state_dir)
    with (state / '.maintenance.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for name in ('watchdog.pid', 'bridge.pid'):
                try:
                    pid = int((state / name).read_text().strip())
                    if pid <= 0:
                        raise ValueError(name)
                    os.kill(pid, 0)
                except (FileNotFoundError, ProcessLookupError):
                    continue
                raise BlockingIOError(name)
        except (OSError, ValueError):
            print('无法确认已停服，请先停止 watchdog 和 bridge 并检查 PID 文件', file=sys.stderr)
            return 2
        return _clean_locked(args, state)


def _clean_locked(args, state):
    path = state / "memories.json"
    if path.is_symlink():
        return 2
    original = path.read_bytes()
    data = _load(path)
    wanted = set(args.id or [])
    if not wanted:
        print("clean: at least one --id is required", file=sys.stderr)
        return 2
    found = []
    for scope, entries in data.items():
        if args.group and scope != f"group:{args.group}":
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if (isinstance(entry, dict)
                    and str(entry.get("id") or "") in wanted
                    and entry.get('status') in (None, 'active')
                    and not entry.get("source_chat_id")):
                found.append((scope, entry))
    if len(found) != len({e['id'] for _, e in found}):
        print('重复 ID，请指定 --group 并核对候选', file=sys.stderr)
        return 2
    if not found:
        print("clean: no matching legacy entries found")
        return 1
    for scope, e in found:
        print(f"will remove {e.get('id')} ({scope}) "
              f"{str(e.get('text') or '')[:60]!r}")
    if not args.yes:
        ans = input("type YES to confirm removal: ").strip()
        if ans != "YES":
            print("clean: aborted")
            return 1
    if path.read_bytes() != original:
        print('记忆已变更，请重新列出候选', file=sys.stderr)
        return 2
    stamp = time.time_ns()
    backup = state / f"memories.backup.{stamp}.json"
    with backup.open('xb') as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(original)
        fh.flush()
        os.fsync(fh.fileno())
    for scope, e in found:
        data[scope].remove(e)
    features._write_json_atomic(path, data)
    print(f"clean: removed {len(found)} legacy entr(y/ies); backup={backup}")
    return 0


def main() -> int:
    os.umask(0o077)
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=("list", "clean"))
    ap.add_argument("--state-dir", default=str(_state_default()))
    ap.add_argument("--group", default="")
    ap.add_argument("--since-days", type=float, default=0)
    ap.add_argument("--before-days", type=float, default=0)
    ap.add_argument("--id", action="append", default=[])
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()
    return cmd_list(args) if args.command == "list" else cmd_clean(args)


if __name__ == "__main__":
    sys.exit(main())
