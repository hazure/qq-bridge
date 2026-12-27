#!/usr/bin/env python3
"""Trigger the paused OpenChamber improvement task only when work is due.

OpenChamber's own scheduler is kept paused so its minute-by-minute skipped
check does not leave "The check found nothing to do" in the task UI.  This
systemd-timer driven dispatcher peeks at ``autonomy_check.py --peek`` and calls
``openchamber schedule run`` for the configured task only when due.  Worktree
isolation, the check's cooldown update and prompting stay in OpenChamber.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

OPS = Path(os.environ.get("QQ_BRIDGE_OPS_DIR", "/home/hazure/.local/state/qq-bridge-ops"))
STATE = OPS / "dispatch_state.json"
LOCK = OPS / "dispatch.lock"
CHECK = Path(os.environ.get(
    "QQ_BRIDGE_AUTONOMY_CHECK",
    "/home/hazure/.local/lib/qq-bridge-ops/autonomy_check.py",
))
OPENCHAMBER = os.environ.get("QQ_BRIDGE_OPENCHAMBER", "/home/hazure/.local/bin/openchamber")
PROJECT = os.environ.get("QQ_BRIDGE_PROJECT_DIR", "/home/hazure/qq-bridge")
TASK_ID = os.environ.get("QQ_BRIDGE_AUTONOMY_TASK_ID", "433fb7fd-75d8-4f4a-b506-e2a28ed609e5")
RETRY_GAP = int(os.environ.get("QQ_BRIDGE_DISPATCH_RETRY_GAP", "300"))
CHECK_TIMEOUT = 30
RUN_TIMEOUT = 90


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def atomic(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def classify_failure(rc: int, output: str) -> str:
    lowered = output.lower()
    if "already running" in lowered:
        return "already_running"
    if "already queued" in lowered:
        return "already_queued"
    if "timed out" in lowered or "timeout" in lowered:
        return "timeout"
    if "unauthorized" in lowered or "authentication" in lowered:
        return "auth_failed"
    if "connection refused" in lowered or "connection error" in lowered:
        return "connection_failed"
    if "not found" in lowered or "disabled" in lowered:
        return "task_unavailable"
    return f"command_failed_rc_{rc}"


def run_peek() -> int:
    result = subprocess.run(
        [sys.executable, str(CHECK), "--peek"],
        capture_output=True,
        text=True,
        timeout=CHECK_TIMEOUT,
        check=False,
    )
    return result.returncode


def task_state() -> dict:
    """Read the scheduled task's latest state from OpenChamber."""
    try:
        result = subprocess.run(
            [OPENCHAMBER, "schedule", "list", "--dir", PROJECT, "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if result.returncode != 0:
            return {}
        tasks = json.loads(result.stdout).get("tasks")
        if not isinstance(tasks, list):
            return {}
        task = next((item for item in tasks if isinstance(item, dict) and item.get("id") == TASK_ID), None)
        state = task.get("state") if isinstance(task, dict) else None
        return state if isinstance(state, dict) else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}


def task_started_since(attempt_ms: int) -> tuple[bool, str]:
    for delay in (0, 1):
        if delay:
            time.sleep(delay)
        state = task_state()
        last_run = state.get("lastRunAt")
        status = state.get("lastStatus")
        if isinstance(last_run, (int, float)) and last_run >= attempt_ms - 3000 and status in {"sent", "queued", "running"}:
            session_id = state.get("lastSessionId")
            return True, session_id if isinstance(session_id, str) else ""
    return False, ""


def trigger_task() -> tuple[bool, str, int, str]:
    command = [
        OPENCHAMBER,
        "schedule",
        "run",
        "--dir",
        PROJECT,
        "--task",
        TASK_ID,
        "--json",
    ]
    attempt_ms = int(time.time() * 1000)
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=RUN_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        started, session_id = task_started_since(attempt_ms)
        if started:
            return True, "dispatched", 0, session_id
        return False, "timeout", 124, ""
    except OSError as exc:
        return False, f"launch_failed_{type(exc).__name__}", 127, ""
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    if result.returncode != 0:
        reason = classify_failure(result.returncode, output)
        busy = reason in {"already_running", "already_queued"}
        if busy:
            return True, reason, result.returncode, ""
        started, session_id = task_started_since(attempt_ms)
        if started and reason == "timeout":
            # The CLI control request has a short internal timeout; the task
            # can still have started successfully on the server.
            return True, "dispatched", 0, session_id
        return False, reason, result.returncode, ""
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return False, "invalid_response", result.returncode, ""
    if isinstance(payload, dict) and payload.get("sessionId"):
        sid = payload.get("sessionId")
        return True, "dispatched", 0, sid if isinstance(sid, str) else ""
    skipped = payload.get("skipped") if isinstance(payload, dict) else None
    if isinstance(skipped, str):
        lowered = skipped.lower()
        if "already running" in lowered or "already queued" in lowered:
            return True, "already_running", 0, ""
        # A race or an earlier consumed slot: the next peek will decide.
        return True, "skipped_by_check", 0, ""
    return False, "unexpected_response", 0, ""


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    dry_run = "--dry-run" in args
    OPS.mkdir(parents=True, exist_ok=True, mode=0o700)
    with LOCK.open("a+", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        try:
            peek_rc = run_peek()
        except (OSError, subprocess.TimeoutExpired) as exc:
            if dry_run:
                print("check_error")
                return 0
            state = read_json(STATE)
            now = time.time()
            state.update({
                "last_check_error_at": now,
                "last_check_error": type(exc).__name__,
                "updated_at": now,
            })
            atomic(STATE, state)
            print("autonomy dispatch: check error")
            return 0
        if peek_rc == 1:
            if dry_run:
                print("idle")
            return 0
        if peek_rc != 0:
            if dry_run:
                print(f"check_error_{peek_rc}")
                return 0
            state = read_json(STATE)
            now = time.time()
            state.update({
                "last_check_error_at": now,
                "last_check_error": f"check_rc_{peek_rc}",
                "updated_at": now,
            })
            atomic(STATE, state)
            print(f"autonomy dispatch: check failure rc={peek_rc}")
            return 0
        if dry_run:
            print("due")
            return 0
        state = read_json(STATE)
        now = time.time()
        last_failure = float(state.get("last_failure_at", 0) or 0)
        if last_failure and now - last_failure < RETRY_GAP:
            return 0
        ok, reason, rc, session_id = trigger_task()
        now = time.time()
        state.update({
            "last_result": reason,
            "last_rc": rc,
            "updated_at": now,
        })
        if session_id:
            state["last_session_id"] = session_id
        if ok:
            state["last_dispatch_at"] = now
            state["last_failure_at"] = 0
            state["consecutive_failures"] = 0
            state.pop("last_error", None)
            atomic(STATE, state)
            print(f"autonomy dispatch: {reason}")
            return 0
        failures = int(state.get("consecutive_failures", 0) or 0) + 1
        state.update({
            "last_failure_at": now,
            "last_error": reason,
            "consecutive_failures": failures,
        })
        atomic(STATE, state)
        print(f"autonomy dispatch: {reason}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
