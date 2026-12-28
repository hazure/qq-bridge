#!/usr/bin/env python3
"""Minute-level guardian for the local QQ bridge deployment.

Only observes, writes redacted operational reports, and performs bounded
systemd restarts for proven service failures. It never edits bridge state
files, messages, code, or credentials. A non-empty work order is emitted for
conditions that need a human or an isolated coding worker.
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import json
import math
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

VERSION = 1
DEFAULT_PROJECT = Path("/home/hazure/qq-bridge")
DEFAULT_STATE = Path("/home/hazure/.local/state/qq-bridge-ops")
MAX_REPAIRS_PER_HOUR = 10  # same ceiling as OpenChamber's documented retry budget
MIN_REPAIR_GAP = 120
PAUSE_AFTER_FAILURES = 2
PAUSE_SECONDS = 600
WORK_ORDER_DEDUPE_SECONDS = 300
WORK_ORDER_RESOLVE_CONFIRMATIONS = 3
WORK_ORDER_RETENTION_SECONDS = 7 * 86400
WORK_ORDER_FILE = "work_orders.jsonl"
WORK_ORDER_ARCHIVE_FILE = "work_orders.jsonl.1"
WORK_ORDER_INDEX_FILE = "work_orders_index.json"
WORK_ORDER_ROTATE_BYTES = 1_000_000
WORK_ORDER_ROTATE_MAX_AGE_SECONDS = 7 * 86400
_WORK_ORDER_STATUSES = frozenset({"open", "pending_resolution", "resolved"})
_WORK_ORDER_EVENTS = frozenset({
    "opened", "reopened", "pending_resolution", "resolved",
})
_WORK_ORDER_INDEX_ENTRY_KEYS = frozenset({
    "status", "event", "at", "severity",
})
_WORK_ORDER_ENTRY_KEYS = frozenset({
    "status", "first_seen_at", "last_seen_at", "last_emitted_at",
    "healthy_samples", "resolved_at", "severity",
})
_WORK_ORDER_SUGGESTED_PLAN = (
    "在隔离工作树复现并补回归测试；通过后由评审决定合并，禁止直接改线上状态"
)
_WORK_ORDER_SIGNATURE_RE = re.compile(
    r"^[a-z0-9][a-z0-9_-]{0,39}:[a-z0-9_]{1,60}$"
)
HTTP_ATTEMPTS = 3
HTTP_TIMEOUT = 1.5
SYSTEMCTL_QUERY_TIMEOUT = 4
JOURNAL_QUERY_TIMEOUT = 4
OPS_FSYNC_ENV = "QQ_BRIDGE_OPS_FSYNC"
STARTUP_GRACE = 90

LOG_PATTERNS = {
    "traceback": re.compile(r"Traceback \(most recent call last\)"),
    "critical": re.compile(r"\b(?:CRITICAL|FATAL)\b"),
    "api_error": re.compile(r"deepseek reply failed|deepseek http [45]\d\d|API\b.*\bstatus=4\d\d\b", re.I),
    "send_failure": re.compile(r"send failed|failed to send|API POST .*status=5\d\d", re.I),
    "queue_corrupt": re.compile(r"\.corrupt\b|record .* corrupt|INVALID\b", re.I),
    "gateway": re.compile(r"gateway (?:down|disconnected|stalled|timed out)|immediate gateway reconnect", re.I),
}
JOURNAL_PATTERNS = {
    "error": re.compile(r"\b(?:error|exception|failed|fatal|unavailable|timed? out)\b", re.I),
    "retry": re.compile(r"\bretry(?:ing)?\b", re.I),
}
GATEWAY_WINDOW_SECONDS = 900
GATEWAY_SLOW_RECOVERY_SECONDS = 20
GATEWAY_REPEAT_THRESHOLD = 3
GATEWAY_DISCONNECT_RE = re.compile(
    r"gateway disconnected|immediate gateway reconnect|gateway (?:down|stalled|timed out)|\b4009\b",
    re.I,
)
GATEWAY_RECOVERED_RE = re.compile(r"\bgateway connected\b", re.I)
SEARCH_WINDOW_SECONDS = 900
SEARCH_TREND_WINDOW_SECONDS = 86400
SEARCH_TREND_MAX_EVENTS = 2000
SEARCH_SOURCE_STREAK_THRESHOLD = 3
SEARCH_SOURCES = (
    "moegirl", "wikipedia", "cnbing", "bing_rss", "baidu", "sogou",
    "duckduckgo", "mwmbl",
)
SEARCH_SOURCE_PROVIDERS = {
    "moegirl": "moegirl",
    "wikipedia": "wikipedia",
    "cnbing": "bing",
    "bing_rss": "bing",
    "baidu": "baidu",
    "sogou": "sogou",
    "duckduckgo": "duckduckgo",
    "mwmbl": "mwmbl",
}
SEARCH_PROVIDERS = (
    "moegirl", "wikipedia", "bing", "baidu", "sogou", "duckduckgo",
    "mwmbl",
)
_SEARCH_SOURCES = frozenset(SEARCH_SOURCES)
_SEARCH_ERROR_RE = re.compile(
    r"^(?:http_[1-5]\d\d|http_error|timeout|fake_ip_denied|allowlist|"
    r"dns_resolve_failed|non_public|redirect_limit|connection_failed|"
    r"anti_bot|parse_error|empty|other)$"
)
_SEARCH_ANTI_BOT_CODES = frozenset({
    "anti_bot", "http_302", "http_403", "http_429",
})
_SEARCH_PARSE_ERROR_CODES = frozenset({"parse_error"})
# Local SSRF/policy/DNS refusals are actionable config/resolver faults,
# distinct from upstream anti-bot responses and HTML parse failures.
_SEARCH_LOCAL_FAULT_CODES = frozenset({
    "fake_ip_denied", "allowlist", "non_public", "dns_resolve_failed",
})
_SEARCH_PAIR_RE = re.compile(
    r"(['\"])([a-z0-9_]+)\1\s*:\s*(?:(\d+)|(['\"])([a-z0-9_]+)\4)"
)
_SEARCH_INFO_RE = re.compile(
    r"\bweb_search sources=(\{[^{}]*\}) returned=(\d+)"
    r"(?: reasons=(\{[^{}]*\}))?"
)
_SEARCH_FAILED_RE = re.compile(
    r"\bweb_search failed sources=(\{[^{}]*\}) reasons=(\{[^{}]*\})"
)
PLUGIN_WINDOW_SECONDS = 900
PLUGIN_FAILURE_THRESHOLD = 3
PLUGIN_FAILURE_CATEGORIES = (
    "manifest_invalid", "incompatible", "import_failed",
    "register_failed", "other",
)
_PLUGIN_FAILURE_CATEGORIES = frozenset(PLUGIN_FAILURE_CATEGORIES)
_PLUGIN_EVENT_RE = re.compile(
    r"\bplugin_event stage=(discover|load) "
    r"category=([a-z_]{1,32}) plugin=([a-z][a-z0-9_]{0,31}|-) "
    r"index=(\d{1,6})\b"
)
_PLUGIN_KEY_RE = re.compile(r"^(?:[a-z][a-z0-9_]{0,31}|idx-\d{1,6})$")
VISION_WINDOW_SECONDS = 900
VISION_FAILURE_THRESHOLD = 3
VISION_FAILURE_CATEGORIES = (
    "http_4xx", "http_5xx", "timeout", "invalid_json",
    "bad_structure", "empty_result", "low_quality",
    "connection", "other",
)
_VISION_FAILURE_CATEGORIES = frozenset(VISION_FAILURE_CATEGORIES)
_VISION_EVENT_RE = re.compile(
    r"\bvision_event stage=(?:call|parse) "
    r"category=([a-z0-9_]{1,32})\b"
)
PROBE_SOURCES = ("bot_role", "member_info")
PROBE_CATEGORIES = (
    "ok", "permission_denied", "http_4xx", "http_5xx",
    "timeout", "connection", "other",
)
PROBE_WINDOW_SECONDS = 900
PROBE_ALERT_THRESHOLD = 5
TREND_WINDOW_SECONDS = 900
TREND_SUSTAINED_THRESHOLD = 3
TREND_FLAP_EPISODES_THRESHOLD = 3
TREND_GAP_SECONDS = 100
TREND_STATUSES = ("healthy", "repaired", "degraded", "repair_failed")
_TREND_STATUSES = frozenset(TREND_STATUSES)
TREND_MAX_ENTRIES = 120
GIT_CONFIG_ALERT_CODES = (
    "stale_global_gitconfig_lock",
    "stale_local_gitconfig_lock",
    "resolve_update_blocked_by_lock",
    "active_global_gitconfig_lock",
    "active_local_gitconfig_lock",
)
_GIT_CONFIG_ALERT_CODES = frozenset(GIT_CONFIG_ALERT_CODES)
LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
STATE_TMP_MAX_AGE_SECONDS = 3600
_STATE_TMP_RE = re.compile(
    r"^\.(?:latest\.json|guardian_state\.json|work_orders_index\.json|"
    r"evolution_state\.json|dispatch_state\.json|deploy_state\.json)\."
    r"(\d+)\.tmp$"
)


def _http_open(url: str, timeout: float = HTTP_TIMEOUT) -> tuple[int, bytes]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as response:
        return int(response.status), response.read(256)


def _safe_read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            if os.environ.get(OPS_FSYNC_ENV) == "1":
                os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _cleanup_stale_state_tmp(state_dir: Path, now: float,
                             max_age: float = STATE_TMP_MAX_AGE_SECONDS,
                             current_pid: int | None = None) -> dict:
    """Remove only old atomic-write leftovers for known ops state files."""
    active_pid = os.getpid() if current_pid is None else current_pid
    result = {
        "removed": 0, "kept_recent": 0, "kept_current": 0,
        "failed": 0, "error": "",
    }
    try:
        entries = list(os.scandir(state_dir))
    except OSError:
        result["error"] = "scan_failed"
        return result
    for entry in entries:
        match = _STATE_TMP_RE.match(entry.name)
        if not match:
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            if int(match.group(1)) == active_pid:
                result["kept_current"] += 1
                continue
            mtime = entry.stat(follow_symlinks=False).st_mtime
        except (OSError, ValueError):
            result["failed"] += 1
            continue
        if now - mtime < max_age:
            result["kept_recent"] += 1
            continue
        try:
            os.unlink(entry.path)
            result["removed"] += 1
        except FileNotFoundError:
            continue
        except OSError:
            result["failed"] += 1
    return result


def _run(cmd: list[str], timeout: float = 15) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def _root_systemctl(args: list[str], timeout: float = 25) -> subprocess.CompletedProcess:
    cmd = ["systemctl", *args] if os.geteuid() == 0 else ["sudo", "-n", "systemctl", *args]
    return _run(cmd, timeout=timeout)


def _monotonic() -> float:
    try:
        return float(Path("/proc/uptime").read_text(encoding="ascii").split()[0])
    except (OSError, ValueError, IndexError):
        return time.monotonic()


def _unit(service: str) -> dict:
    props = "ActiveState,SubState,MainPID,NRestarts,ActiveEnterTimestampMonotonic,ExecMainStatus"
    data = {"service": service, "active": False, "state": "unavailable", "substate": "", "pid": 0,
            "uptime_s": 0.0, "restarts": 0, "error": ""}
    try:
        result = _run(["systemctl", "show", service, f"--property={props}", "--no-pager"],
                      timeout=SYSTEMCTL_QUERY_TIMEOUT)
    except subprocess.TimeoutExpired:
        data["error"] = "systemctl_timeout"
        return data
    except OSError:
        data["error"] = "systemctl_unavailable"
        return data
    if result.returncode != 0:
        data["error"] = "systemctl_unavailable"
        return data
    parsed = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            parsed[key.strip()] = value.strip()
    data.update(state=parsed.get("ActiveState", "unknown"), substate=parsed.get("SubState", ""),
                restarts=int(parsed.get("NRestarts", "0") or 0))
    try:
        data["pid"] = int(parsed.get("MainPID", "0") or 0)
    except ValueError:
        data["pid"] = 0
    data["active"] = data["state"] == "active" and data["pid"] > 0 and Path(f"/proc/{data['pid']}").is_dir()
    try:
        entered = int(parsed.get("ActiveEnterTimestampMonotonic", "0") or 0) / 1_000_000
        if entered > 0:
            data["uptime_s"] = max(0.0, _monotonic() - entered)
    except (ValueError, OSError):
        pass
    return data


def _port_for(service: str, pid: int, fallback: int) -> int:
    if pid <= 0:
        return fallback
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        for index, item in enumerate(argv):
            if item == b"--port" and index + 1 < len(argv):
                value = int(argv[index + 1].decode("ascii", "ignore"))
                if 0 < value < 65536:
                    return value
    except (OSError, ValueError):
        pass
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        for item in environ:
            if item.startswith(b"PORT="):
                value = int(item.split(b"=", 1)[1].decode("ascii", "ignore"))
                if 0 < value < 65536:
                    return value
    except (OSError, ValueError):
        pass
    return fallback


def _probe_http(url: str, expected: bytes | None = None) -> dict:
    last = "unreachable"
    for attempt in range(1, HTTP_ATTEMPTS + 1):
        try:
            status, body = _http_open(url)
            if status == 200 and (expected is None or expected in body):
                return {"ok": True, "attempts": attempt, "http_status": status}
            last = f"unexpected_status_{status}"
        except urllib.error.HTTPError as exc:
            last = f"http_{exc.code}"
        except Exception as exc:
            last = type(exc).__name__
        if attempt < HTTP_ATTEMPTS:
            time.sleep(0.35)
    return {"ok": False, "attempts": HTTP_ATTEMPTS, "error": last}


def _read_heartbeat(project: Path) -> tuple[dict | None, str]:
    value = _safe_read_json(project / "state" / "heartbeat.json")
    if not isinstance(value, dict):
        return None, "unreadable"
    try:
        float(value["ts"])
        int(value["pid"])
    except (KeyError, TypeError, ValueError):
        return None, "invalid_shape"
    return value, ""


def _line_timestamp(line: str, fallback: float) -> float:
    match = LOG_TS_RE.match(line)
    if not match:
        return fallback
    try:
        return time.mktime(time.strptime(match.group(1), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return fallback


def _gateway_window(state: dict) -> dict:
    gateway = state.get("gateway_window")
    if not isinstance(gateway, dict):
        gateway = {}
        state["gateway_window"] = gateway
    events = gateway.get("events")
    if not isinstance(events, list):
        events = []
        gateway["events"] = events
    if not isinstance(gateway.get("pending_since"), (int, float)):
        gateway["pending_since"] = None
    if not isinstance(gateway.get("alerted"), bool):
        gateway["alerted"] = False
    return gateway


def _record_gateway_line(state: dict, line: str, fallback_ts: float) -> None:
    disconnect = bool(GATEWAY_DISCONNECT_RE.search(line))
    recovered = bool(GATEWAY_RECOVERED_RE.search(line))
    if not disconnect and not recovered:
        return
    gateway = _gateway_window(state)
    ts = _line_timestamp(line, fallback_ts)
    pending = gateway.get("pending_since")
    if disconnect and pending is None:
        # The SDK often emits the 4009 close warning next to the daemon
        # disconnect warning for the same outage; keep only the first start.
        gateway["pending_since"] = float(ts)
    elif recovered and pending is not None:
        recovery = max(0.0, float(ts) - float(pending))
        gateway["events"].append({
            "at": float(pending),
            "recovery_s": round(recovery, 1),
        })
        gateway["pending_since"] = None


def _update_gateway_window(state: dict, now: float) -> tuple[dict, bool]:
    gateway = _gateway_window(state)
    pending = gateway.get("pending_since")
    if pending is not None and now - float(pending) > GATEWAY_SLOW_RECOVERY_SECONDS:
        gateway["events"].append({"at": float(pending), "recovery_s": None})
        gateway["pending_since"] = None
        pending = None
    cutoff = now - GATEWAY_WINDOW_SECONDS
    events = [item for item in gateway["events"]
              if isinstance(item, dict) and float(item.get("at", 0)) >= cutoff]
    gateway["events"] = events
    recoveries = [item.get("recovery_s") for item in events]
    slow = sum(1 for value in recoveries
               if value is None or float(value) > GATEWAY_SLOW_RECOVERY_SECONDS)
    timed = [float(value) for value in recoveries if isinstance(value, (int, float))]
    metrics = {
        "window_seconds": GATEWAY_WINDOW_SECONDS,
        "reconnects": len(events),
        "slow_recoveries": slow,
        "max_recovery_s": round(max(timed), 1) if timed else None,
        "pending": pending is not None,
        "alerted": bool(gateway.get("alerted")),
    }
    active = len(events) >= GATEWAY_REPEAT_THRESHOLD or slow > 0
    newly_alerted = active and not gateway.get("alerted")
    gateway["alerted"] = bool(active)
    metrics["alerted"] = bool(active)
    gateway["metrics"] = metrics
    gateway["updated_at"] = now
    return metrics, newly_alerted


def _search_window(state: dict) -> dict:
    window = state.get("search_window")
    if not isinstance(window, dict):
        window = {}
        state["search_window"] = window
    events = window.get("events")
    if not isinstance(events, list):
        events = []
        window["events"] = events
    trend_events = window.get("trend_events")
    if not isinstance(trend_events, list):
        trend_events = []
        window["trend_events"] = trend_events
    if not isinstance(window.get("trend_truncated"), bool):
        window["trend_truncated"] = False
    alerted = window.get("alerted_sources")
    if not isinstance(alerted, list):
        alerted = []
    window["alerted_sources"] = list(dict.fromkeys(
        name for name in alerted if name in _SEARCH_SOURCES))
    if not isinstance(window.get("full_alerted"), bool):
        window["full_alerted"] = False
    return window


def _normalize_search_error(value: object) -> str:
    code = str(value or "").strip().lower()
    return code if _SEARCH_ERROR_RE.match(code) else "other"


def _parse_search_counts(text: str) -> dict[str, int | str]:
    result: dict[str, int | str] = {}
    for match in _SEARCH_PAIR_RE.finditer(text):
        name = match.group(2)
        if name not in _SEARCH_SOURCES:
            continue
        if match.group(3) is not None:
            try:
                result[name] = int(match.group(3))
            except ValueError:
                continue
        elif match.group(5) == "error":
            result[name] = "error"
    return result


def _parse_search_reasons(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for match in _SEARCH_PAIR_RE.finditer(text):
        name = match.group(2)
        if name not in _SEARCH_SOURCES or match.group(3) is not None:
            continue
        result[name] = _normalize_search_error(match.group(5))
    return result


def _search_sources_from_counts(counts: dict[str, int | str]) -> dict[str, str]:
    sources: dict[str, str] = {}
    for name, value in counts.items():
        if name not in _SEARCH_SOURCES:
            continue
        if isinstance(value, int) and value > 0:
            sources[name] = "ok"
        elif value == 0:
            sources[name] = "empty"
        else:
            sources[name] = "other"
    return sources


def _search_failure_sources(counts: dict[str, int | str],
                            reasons: dict[str, str]) -> dict[str, str]:
    failures: dict[str, str] = {}
    for name in sorted(set(counts) | set(reasons)):
        if name not in _SEARCH_SOURCES:
            continue
        if name in reasons:
            failures[name] = _normalize_search_error(reasons[name])
            continue
        value = counts.get(name)
        if isinstance(value, int) and value > 0:
            continue
        failures[name] = "empty" if value == 0 else "other"
    return failures


def _normalize_search_event(item: object) -> dict | None:
    if not isinstance(item, dict):
        return None
    at = item.get("at")
    raw_sources = item.get("sources")
    if not isinstance(at, (int, float)) or not isinstance(raw_sources, dict):
        return None
    sources: dict[str, str] = {}
    for name, value in raw_sources.items():
        if name not in _SEARCH_SOURCES:
            continue
        sources[name] = "ok" if value == "ok" else _normalize_search_error(value)
    if not sources:
        return None
    return {"at": float(at), "sources": sources}


def _append_search_event(window: dict, key: str, ts: float,
                         sources: dict[str, str]) -> None:
    events = window.get(key)
    if not isinstance(events, list):
        events = []
        window[key] = events
    last = events[-1] if events else None
    if (isinstance(last, dict)
            and isinstance(last.get("at"), (int, float))
            and isinstance(last.get("sources"), dict)
            and 0 <= float(ts) - float(last["at"]) <= 2):
        last["sources"].update(sources)
    else:
        events.append({"at": float(ts), "sources": dict(sources)})


def _record_search_line(state: dict, line: str, fallback_ts: float) -> None:
    info = _SEARCH_INFO_RE.search(line)
    failed = None if info else _SEARCH_FAILED_RE.search(line)
    if not info and not failed:
        return
    ts = _line_timestamp(line, fallback_ts)
    window = _search_window(state)
    if info:
        counts = _parse_search_counts(info.group(1))
        sources = _search_sources_from_counts(counts)
        if info.group(3):
            reasons = _parse_search_reasons(info.group(3))
            if reasons:
                sources.update(_search_failure_sources(counts, reasons))
        if sources:
            _append_search_event(window, "events", ts, sources)
            _append_search_event(window, "trend_events", ts, sources)
        return
    counts = _parse_search_counts(failed.group(1))
    reasons = _parse_search_reasons(failed.group(2))
    failures = _search_failure_sources(counts, reasons)
    if not failures:
        return
    _append_search_event(window, "events", ts, failures)
    _append_search_event(window, "trend_events", ts, failures)


def _update_search_window(state: dict, now: float) -> tuple[dict, list[dict]]:
    window = _search_window(state)
    cutoff = now - SEARCH_WINDOW_SECONDS
    events = []
    for item in window["events"]:
        event = _normalize_search_event(item)
        if event is not None and event["at"] >= cutoff:
            events.append(event)
    events.sort(key=lambda item: item["at"])
    window["events"] = events
    trend_cutoff = now - SEARCH_TREND_WINDOW_SECONDS
    trend_events = []
    for item in window["trend_events"]:
        event = _normalize_search_event(item)
        if event is not None and event["at"] >= trend_cutoff:
            trend_events.append(event)
    trend_events.sort(key=lambda item: item["at"])
    if len(trend_events) > SEARCH_TREND_MAX_EVENTS:
        trend_events = trend_events[-SEARCH_TREND_MAX_EVENTS:]
        window["trend_truncated"] = True
    if not trend_events:
        window["trend_truncated"] = False
    window["trend_events"] = trend_events
    stats = {
        name: {"ok": 0, "failed": 0, "consecutive_failures": 0,
               "last_error": None, "anti_bot": 0, "parse_error": 0,
               "local_fault": 0}
        for name in SEARCH_SOURCES
    }
    for name in SEARCH_SOURCES:
        entry = stats[name]
        for event in events:
            if name not in event["sources"]:
                entry["consecutive_failures"] = 0
                continue
            status = event["sources"][name]
            if status == "ok":
                entry["ok"] += 1
                entry["consecutive_failures"] = 0
                entry["last_error"] = None
            else:
                entry["failed"] += 1
                entry["consecutive_failures"] += 1
                entry["last_error"] = status
                if status in _SEARCH_ANTI_BOT_CODES:
                    entry["anti_bot"] += 1
                elif status in _SEARCH_PARSE_ERROR_CODES:
                    entry["parse_error"] += 1
                elif status in _SEARCH_LOCAL_FAULT_CODES:
                    entry["local_fault"] += 1
    failed_sources = [
        name for name in SEARCH_SOURCES
        if stats[name]["consecutive_failures"] >= SEARCH_SOURCE_STREAK_THRESHOLD
    ]
    full_flags = [
        set(event["sources"]) == _SEARCH_SOURCES
        and all(status != "ok" for status in event["sources"].values())
        for event in events
    ]
    full_failures = sum(1 for flag in full_flags if flag)
    full_active = bool(full_flags) and full_flags[-1]
    previous_alerted = list(window["alerted_sources"])
    notices: list[dict] = []
    for name in failed_sources:
        if name not in previous_alerted:
            notices.append({
                "type": "source_degraded",
                "source": name,
                "streak": stats[name]["consecutive_failures"],
                "error": stats[name]["last_error"],
            })
    for name in previous_alerted:
        if name not in failed_sources:
            notices.append({"type": "source_recovered", "source": name})
    window["alerted_sources"] = list(failed_sources)
    full_alerted = bool(window["full_alerted"])
    if full_active and not full_alerted:
        notices.append({
            "type": "all_sources_failed",
            "sources": len(SEARCH_SOURCES),
            "full_failures": full_failures,
        })
        full_alerted = True
    elif not full_active and full_alerted:
        notices.append({"type": "search_recovered"})
        full_alerted = False
    window["full_alerted"] = full_alerted
    healthy_sources = [
        name for name in SEARCH_SOURCES
        if stats[name]["ok"] > 0 and stats[name]["last_error"] is None
    ]
    trend_stats = {
        name: {"ok": 0, "failed": 0, "last_error": None,
               "anti_bot": 0, "parse_error": 0, "local_fault": 0}
        for name in SEARCH_SOURCES
    }
    for event in trend_events:
        for name in SEARCH_SOURCES:
            if name not in event["sources"]:
                continue
            entry = trend_stats[name]
            status = event["sources"][name]
            if status == "ok":
                entry["ok"] += 1
                entry["last_error"] = None
            else:
                entry["failed"] += 1
                entry["last_error"] = status
                if status in _SEARCH_ANTI_BOT_CODES:
                    entry["anti_bot"] += 1
                elif status in _SEARCH_PARSE_ERROR_CODES:
                    entry["parse_error"] += 1
                elif status in _SEARCH_LOCAL_FAULT_CODES:
                    entry["local_fault"] += 1
    trend_healthy_sources = [
        name for name in SEARCH_SOURCES if trend_stats[name]["ok"] > 0
    ]
    trend_degraded_sources = [
        name for name in SEARCH_SOURCES
        if trend_stats[name]["failed"] > 0 and trend_stats[name]["ok"] == 0
    ]
    # Sources that succeeded at least once but also failed within the
    # trend window: intermittent anti-bot/timeout/parse flapping must not
    # be counted as stable redundancy.
    trend_unstable_sources = [
        name for name in SEARCH_SOURCES
        if trend_stats[name]["ok"] > 0 and trend_stats[name]["failed"] > 0
    ]
    single_source_dependency = (
        len(trend_healthy_sources) == 1
        and bool(trend_degraded_sources)
    )
    healthy_providers = {
        SEARCH_SOURCE_PROVIDERS[name] for name in trend_healthy_sources
    }
    trend_healthy_providers = [
        provider for provider in SEARCH_PROVIDERS
        if provider in healthy_providers
    ]
    single_provider_dependency = (
        len(trend_healthy_providers) == 1
        and bool(trend_degraded_sources)
    )
    provider_totals = {
        provider: {"ok": 0, "failed": 0}
        for provider in SEARCH_PROVIDERS
    }
    for name in SEARCH_SOURCES:
        provider = SEARCH_SOURCE_PROVIDERS[name]
        provider_totals[provider]["ok"] += trend_stats[name]["ok"]
        provider_totals[provider]["failed"] += trend_stats[name]["failed"]
    trend_stable_providers = [
        provider for provider in SEARCH_PROVIDERS
        if provider_totals[provider]["ok"] > 0
        and provider_totals[provider]["failed"] == 0
    ]
    trend_unstable_providers = [
        provider for provider in SEARCH_PROVIDERS
        if provider_totals[provider]["ok"] > 0
        and provider_totals[provider]["failed"] > 0
    ]
    trend_degraded_providers = [
        provider for provider in SEARCH_PROVIDERS
        if provider_totals[provider]["ok"] == 0
        and provider_totals[provider]["failed"] > 0
    ]
    single_stable_provider_dependency = (
        len(trend_stable_providers) == 1
        and bool(trend_unstable_providers or trend_degraded_providers)
    )
    anti_bot_sources = [
        name for name in SEARCH_SOURCES if stats[name]["anti_bot"] > 0
    ]
    parse_error_sources = [
        name for name in SEARCH_SOURCES if stats[name]["parse_error"] > 0
    ]
    local_fault_sources = [
        name for name in SEARCH_SOURCES if stats[name]["local_fault"] > 0
    ]
    trend_anti_bot_sources = [
        name for name in SEARCH_SOURCES if trend_stats[name]["anti_bot"] > 0
    ]
    trend_parse_error_sources = [
        name for name in SEARCH_SOURCES if trend_stats[name]["parse_error"] > 0
    ]
    trend_local_fault_sources = [
        name for name in SEARCH_SOURCES if trend_stats[name]["local_fault"] > 0
    ]
    metrics = {
        "window_seconds": SEARCH_WINDOW_SECONDS,
        "calls": len(events),
        "sources": stats,
        "healthy_sources": healthy_sources,
        "failed_sources": failed_sources,
        "anti_bot_sources": anti_bot_sources,
        "parse_error_sources": parse_error_sources,
        "local_fault_sources": local_fault_sources,
        "full_failures": full_failures,
        "full_failure_active": full_active,
        "alerted_sources": list(failed_sources),
        "full_alerted": full_alerted,
        "alerted": bool(failed_sources) or full_active,
        "trend_window_seconds": SEARCH_TREND_WINDOW_SECONDS,
        "trend_calls": len(trend_events),
        "trend_sources": trend_stats,
        "trend_healthy_sources": trend_healthy_sources,
        "trend_healthy_providers": trend_healthy_providers,
        "trend_degraded_sources": trend_degraded_sources,
        "trend_unstable_sources": trend_unstable_sources,
        "trend_stable_providers": trend_stable_providers,
        "trend_unstable_providers": trend_unstable_providers,
        "trend_degraded_providers": trend_degraded_providers,
        "trend_anti_bot_sources": trend_anti_bot_sources,
        "trend_parse_error_sources": trend_parse_error_sources,
        "trend_local_fault_sources": trend_local_fault_sources,
        "trend_single_source_dependency": single_source_dependency,
        "trend_single_provider_dependency": single_provider_dependency,
        "trend_single_stable_provider_dependency": (
            single_stable_provider_dependency),
        "trend_truncated": bool(window["trend_truncated"]),
    }
    window["metrics"] = metrics
    window["updated_at"] = now
    return metrics, notices


def _plugin_window(state: dict) -> dict:
    window = state.get("plugin_window")
    if not isinstance(window, dict):
        window = {}
        state["plugin_window"] = window
    events = window.get("events")
    if not isinstance(events, list):
        events = []
        window["events"] = events
    alerted = window.get("alerted_categories")
    if not isinstance(alerted, list):
        alerted = []
    window["alerted_categories"] = list(dict.fromkeys(
        name for name in alerted if name in _PLUGIN_FAILURE_CATEGORIES))
    return window


def _normalize_plugin_event(item: object) -> dict | None:
    if not isinstance(item, dict):
        return None
    at = item.get("at")
    category = item.get("category")
    plugin = item.get("plugin")
    if not isinstance(at, (int, float)):
        return None
    if not isinstance(category, str) or not isinstance(plugin, str):
        return None
    if category not in _PLUGIN_FAILURE_CATEGORIES:
        category = "other"
    if not _PLUGIN_KEY_RE.fullmatch(plugin):
        return None
    return {"at": float(at), "category": category, "plugin": plugin}


def _record_plugin_line(state: dict, line: str, fallback_ts: float) -> None:
    match = _PLUGIN_EVENT_RE.search(line)
    if not match:
        return
    category = match.group(2)
    if category not in _PLUGIN_FAILURE_CATEGORIES:
        category = "other"
    plugin_name = match.group(3)
    plugin_key = plugin_name if plugin_name != "-" else f"idx-{match.group(4)}"
    ts = _line_timestamp(line, fallback_ts)
    window = _plugin_window(state)
    window["events"].append({"at": float(ts), "category": category,
                             "plugin": plugin_key})


def _update_plugin_window(state: dict, now: float) -> tuple[dict, list[dict]]:
    window = _plugin_window(state)
    cutoff = now - PLUGIN_WINDOW_SECONDS
    events = []
    for item in window["events"]:
        event = _normalize_plugin_event(item)
        if event is not None and event["at"] >= cutoff:
            events.append(event)
    events.sort(key=lambda item: item["at"])
    window["events"] = events
    category_counts = {name: 0 for name in PLUGIN_FAILURE_CATEGORIES}
    plugin_counts: dict[str, int] = {}
    for event in events:
        category_counts[event["category"]] += 1
        plugin_counts[event["plugin"]] = plugin_counts.get(event["plugin"], 0) + 1
    active = [
        name for name in PLUGIN_FAILURE_CATEGORIES
        if category_counts[name] >= PLUGIN_FAILURE_THRESHOLD
    ]
    previous = list(window["alerted_categories"])
    notices: list[dict] = []
    for name in active:
        if name not in previous:
            notices.append({
                "type": "plugin_failure",
                "category": name,
                "count": category_counts[name],
                "threshold": PLUGIN_FAILURE_THRESHOLD,
            })
    for name in previous:
        if name not in active:
            notices.append({"type": "plugin_recovered", "category": name})
    window["alerted_categories"] = active
    failed_plugins = [
        name for name, count in sorted(plugin_counts.items())
        if count >= PLUGIN_FAILURE_THRESHOLD
    ]
    metrics = {
        "window_seconds": PLUGIN_WINDOW_SECONDS,
        "events": len(events),
        "categories": category_counts,
        "failed_plugins": failed_plugins,
        "alerted_categories": list(active),
        "alerted": bool(active),
    }
    window["metrics"] = metrics
    window["updated_at"] = now
    return metrics, notices


def _vision_window(state: dict) -> dict:
    window = state.get("vision_window")
    if not isinstance(window, dict):
        window = {}
        state["vision_window"] = window
    events = window.get("events")
    if not isinstance(events, list):
        events = []
        window["events"] = events
    alerted = window.get("alerted_categories")
    if not isinstance(alerted, list):
        alerted = []
    window["alerted_categories"] = list(dict.fromkeys(
        name for name in alerted if name in _VISION_FAILURE_CATEGORIES))
    return window


def _normalize_vision_event(item: object) -> dict | None:
    if not isinstance(item, dict):
        return None
    at = item.get("at")
    category = item.get("category")
    if not isinstance(at, (int, float)):
        return None
    if not isinstance(category, str):
        return None
    if category not in _VISION_FAILURE_CATEGORIES:
        category = "other"
    return {"at": float(at), "category": category}


def _record_vision_line(state: dict, line: str, fallback_ts: float) -> None:
    match = _VISION_EVENT_RE.search(line)
    if not match:
        return
    category = match.group(1)
    if category not in _VISION_FAILURE_CATEGORIES:
        category = "other"
    ts = _line_timestamp(line, fallback_ts)
    window = _vision_window(state)
    window["events"].append({"at": float(ts), "category": category})


def _update_vision_window(state: dict, now: float) -> tuple[dict, list[dict]]:
    window = _vision_window(state)
    cutoff = now - VISION_WINDOW_SECONDS
    events = []
    for item in window["events"]:
        event = _normalize_vision_event(item)
        if event is not None and event["at"] >= cutoff:
            events.append(event)
    events.sort(key=lambda item: item["at"])
    window["events"] = events
    category_counts = {name: 0 for name in VISION_FAILURE_CATEGORIES}
    for event in events:
        category_counts[event["category"]] += 1
    active = [
        name for name in VISION_FAILURE_CATEGORIES
        if category_counts[name] >= VISION_FAILURE_THRESHOLD
    ]
    previous = list(window["alerted_categories"])
    notices: list[dict] = []
    for name in active:
        if name not in previous:
            notices.append({
                "type": "vision_failure",
                "category": name,
                "count": category_counts[name],
                "threshold": VISION_FAILURE_THRESHOLD,
            })
    for name in previous:
        if name not in active:
            notices.append({"type": "vision_recovered", "category": name})
    window["alerted_categories"] = active
    metrics = {
        "window_seconds": VISION_WINDOW_SECONDS,
        "events": len(events),
        "categories": category_counts,
        "alerted_categories": list(active),
        "alerted": bool(active),
    }
    window["metrics"] = metrics
    window["updated_at"] = now
    return metrics, notices


def _update_git_config_alerts(state: dict, state_dir: Path | None,
                              now: float) -> tuple[dict, list[dict]]:
    """Dedupe fixed git-config lock warnings from deploy_state.json.

    Only whitelisted fixed warning codes are kept; raw config values, IPs,
    hostnames and paths are never read into the report or state.
    """
    record = state.get("git_config_alerts")
    if not isinstance(record, dict):
        record = {}
    raw_previous = record.get("active")
    previous = {
        code for code in (raw_previous if isinstance(raw_previous, list) else [])
        if isinstance(code, str) and code in _GIT_CONFIG_ALERT_CODES
    }
    deploy_state = None
    if state_dir is not None:
        deploy_state = _safe_read_json(Path(state_dir) / "deploy_state.json")
    git_config = (deploy_state.get("git_config")
                  if isinstance(deploy_state, dict) else None)
    if not isinstance(git_config, dict):
        active = sorted(previous)
        state["git_config_alerts"] = {"active": active,
                                      "updated_at": float(now)}
        metrics = {
            "available": False,
            "warnings": active,
            "alerted_codes": active,
            "alerted": bool(active),
        }
        return metrics, []
    raw_warnings = git_config.get("warnings")
    warnings = sorted({
        code for code in (raw_warnings if isinstance(raw_warnings, list) else [])
        if isinstance(code, str) and code in _GIT_CONFIG_ALERT_CODES
    })
    current = set(warnings)
    notices: list[dict] = []
    for code in sorted(current - previous):
        notices.append({"type": "git_config_alert", "code": code})
    for code in sorted(previous - current):
        notices.append({"type": "git_config_recovered", "code": code})
    state["git_config_alerts"] = {"active": warnings,
                                  "updated_at": float(now)}
    metrics = {
        "available": True,
        "warnings": warnings,
        "alerted_codes": warnings,
        "alerted": bool(warnings),
    }
    return metrics, notices


def _scan_logs(project: Path, state: dict, now: float | None = None) -> tuple[dict, dict]:
    offsets = state.setdefault("log_offsets", {})
    counts = {key: 0 for key in LOG_PATTERNS}
    fallback_ts = time.time() if now is None else float(now)
    files = [project / "logs" / "daemon.log", project / "state" / "crash.log"]
    for path in files:
        rel = str(path.relative_to(project))
        try:
            stat = path.stat()
        except OSError:
            continue
        previous = offsets.get(rel)
        if not isinstance(previous, dict):
            # Baseline old history on first sight; count only new output.
            offsets[rel] = {"inode": stat.st_ino, "offset": stat.st_size}
            continue
        if previous.get("inode") != stat.st_ino or stat.st_size < int(previous.get("offset", 0)):
            previous = {"inode": stat.st_ino, "offset": 0}
        offset = int(previous.get("offset", 0))
        if stat.st_size <= offset:
            offsets[rel] = {"inode": stat.st_ino, "offset": stat.st_size}
            continue
        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                chunk = handle.read(1_048_576)
        except OSError:
            continue
        end = offset + len(chunk)
        end -= len(chunk.rsplit(b"\n", 1)[-1]) if chunk and not chunk.endswith(b"\n") else 0
        if end < offset:
            end = offset
        valid = chunk[:end - offset].decode("utf-8", "replace")
        for line in valid.splitlines():
            if not line:
                continue
            for name, pattern in LOG_PATTERNS.items():
                if pattern.search(line):
                    counts[name] += 1
            if rel == "logs/daemon.log":
                _record_gateway_line(state, line, fallback_ts)
                _record_search_line(state, line, fallback_ts)
                _record_plugin_line(state, line, fallback_ts)
                _record_vision_line(state, line, fallback_ts)
        offsets[rel] = {"inode": stat.st_ino, "offset": end}
    return counts, offsets


def _scan_journal(now: float, state: dict) -> dict:
    since = int(float(state.get("last_run", now - 60)))
    since = max(since, int(now - 120))
    counts = {key: 0 for key in JOURNAL_PATTERNS}
    try:
        result = _run(["journalctl", "--no-pager", "-o", "cat", "-n", "200", "-p", "warning",
                       "--since", f"@{since}", "-u", "qq-bridge.service",
                       "-u", "openchamber.service"], timeout=JOURNAL_QUERY_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        return counts
    if result.returncode != 0:
        return counts
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        for name, pattern in JOURNAL_PATTERNS.items():
            if pattern.search(line):
                counts[name] += 1
    return counts


def _load_state(path: Path) -> dict:
    state = _safe_read_json(path)
    if not isinstance(state, dict):
        state = {}
    state.setdefault("version", VERSION)
    state.setdefault("repairs", [])
    state.setdefault("repair_failures", {})
    state.setdefault("paused_until", {})
    state.setdefault("streaks", {})
    state.setdefault("log_offsets", {})
    state.setdefault("work_orders", {})
    state.setdefault("work_order_lifecycle", {})
    state.setdefault("gateway_window", {"events": [], "pending_since": None, "alerted": False})
    state.setdefault("search_window", {
        "events": [], "trend_events": [], "trend_truncated": False,
        "alerted_sources": [], "full_alerted": False,
    })
    state.setdefault("plugin_window", {"events": [], "alerted_categories": []})
    state.setdefault("vision_window", {"events": [], "alerted_categories": []})
    state.setdefault("probe_window", {
        "events": [], "last_totals": None, "last_pid": 0, "alerted": False})
    state.setdefault("health_trend", {
        "entries": [], "last_at": 0.0,
        "degraded_alerted": False, "gap_alerted": False,
    })
    state.setdefault("git_config_alerts", {"active": [], "updated_at": 0})
    return state


def _issue(service: str, code: str, severity: str, repairable: bool, detail: str) -> dict:
    return {"service": service, "code": code, "severity": severity,
            "repairable": repairable, "detail": detail}


FEEDBACK_NOTIFY_COUNTERS = (
    "messages_sent", "merged_messages", "merged_entries",
    "delayed_entries", "delayed_per_message", "delayed_rate_limit",
    "chats_sent", "chats_failed", "entries_sent", "entries_failed",
    "skipped_no_recipient",
)
_FEEDBACK_NOTIFY_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+00:00$")


def _feedback_notify_metrics(project: Path) -> dict:
    """Read redacted notice-pass counters from bridge private state.

    Only whitelisted numeric counters, run count and a validated UTC
    timestamp are copied; targets/titles/message text are never read
    into guardian state or reports.
    """
    last = {name: 0 for name in FEEDBACK_NOTIFY_COUNTERS}
    result = {
        "available": False,
        "updated_at": "",
        "updated_ts": 0.0,
        "runs": 0,
        "last": last,
    }
    raw = _safe_read_json(project / "state" / "feedback_notify.json")
    obs = raw.get("observability") if isinstance(raw, dict) else None
    if not isinstance(obs, dict):
        return result
    raw_last = obs.get("last")
    raw_last = raw_last if isinstance(raw_last, dict) else {}
    for name in FEEDBACK_NOTIFY_COUNTERS:
        value = raw_last.get(name, 0)
        try:
            count = int(value)
        except (TypeError, ValueError):
            count = 0
        last[name] = max(0, min(count, 1_000_000))
    updated_at = obs.get("updated_at")
    if not isinstance(updated_at, str) or not _FEEDBACK_NOTIFY_TS_RE.match(
            updated_at):
        updated_at = ""
    try:
        updated_ts = max(0.0, float(obs.get("updated_ts", 0) or 0))
    except (TypeError, ValueError):
        updated_ts = 0.0
    try:
        runs = max(0, int(obs.get("runs", 0) or 0))
    except (TypeError, ValueError):
        runs = 0
    return {
        "available": True,
        "updated_at": updated_at,
        "updated_ts": round(updated_ts, 3),
        "runs": runs,
        "last": last,
    }


def _probe_metrics(heartbeat: dict | None) -> dict:
    """Whitelist cumulative fixed-category probe counters from heartbeat."""
    counts = {
        source: {category: 0 for category in PROBE_CATEGORIES}
        for source in PROBE_SOURCES
    }
    result = {"available": False, "counts": counts}
    if not isinstance(heartbeat, dict):
        return result
    raw = heartbeat.get("probe_stats")
    if not isinstance(raw, dict) or not any(
            isinstance(raw.get(source), dict) for source in PROBE_SOURCES):
        return result
    for source in PROBE_SOURCES:
        raw_source = raw.get(source)
        raw_source = raw_source if isinstance(raw_source, dict) else {}
        for category in PROBE_CATEGORIES:
            value = raw_source.get(category, 0)
            try:
                count = int(value)
            except (TypeError, ValueError):
                count = 0
            counts[source][category] = max(0, min(count, 1_000_000))
    result["available"] = True
    return result


def _probe_window(state: dict) -> dict:
    window = state.get("probe_window")
    if not isinstance(window, dict):
        window = {}
        state["probe_window"] = window
    events = window.get("events")
    if not isinstance(events, list):
        events = []
        window["events"] = events
    if not isinstance(window.get("alerted"), bool):
        window["alerted"] = False
    return window


def _normalize_probe_event(item: object) -> dict | None:
    if not isinstance(item, dict):
        return None
    at = item.get("at")
    source = item.get("source")
    category = item.get("category")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return None
    if source not in PROBE_SOURCES or category not in PROBE_CATEGORIES:
        return None
    try:
        count = int(item.get("count", 0) or 0)
    except (TypeError, ValueError):
        return None
    if count <= 0:
        return None
    return {
        "at": float(at),
        "source": source,
        "category": category,
        "count": min(count, 1_000_000),
    }


def _update_probe_window(state: dict, heartbeat: dict | None,
                         now: float) -> tuple[dict, list[dict]]:
    """Track fixed-category probe deltas in a sliding window.

    Delta baselines live in guardian state; a daemon PID change or any
    counter regression resets the baseline instead of producing negative
    deltas. Only fixed categories and counts are persisted.
    """
    window = _probe_window(state)
    probe_metrics = _probe_metrics(heartbeat)
    counts = probe_metrics["counts"]
    pid = 0
    if isinstance(heartbeat, dict):
        try:
            pid = int(heartbeat.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
    if probe_metrics["available"]:
        previous = window.get("last_totals")
        previous_pid = window.get("last_pid")
        usable = isinstance(previous, dict) and previous_pid == pid
        if usable:
            try:
                for source in PROBE_SOURCES:
                    prev_source = previous.get(source)
                    if not isinstance(prev_source, dict):
                        usable = False
                        break
                    for category in PROBE_CATEGORIES:
                        prev_count = int(prev_source.get(category, 0) or 0)
                        if prev_count < 0 or counts[source][category] < prev_count:
                            usable = False
                            break
                    if not usable:
                        break
            except (TypeError, ValueError):
                usable = False
        if usable:
            for source in PROBE_SOURCES:
                prev_source = previous.get(source, {})
                for category in PROBE_CATEGORIES:
                    prev_count = int(prev_source.get(category, 0) or 0)
                    delta = counts[source][category] - prev_count
                    if delta > 0:
                        window["events"].append({
                            "at": float(now),
                            "source": source,
                            "category": category,
                            "count": min(delta, 1_000_000),
                        })
        window["last_totals"] = {
            source: dict(counts[source]) for source in PROBE_SOURCES
        }
        window["last_pid"] = pid
    cutoff = now - PROBE_WINDOW_SECONDS
    events = []
    for item in window["events"]:
        event = _normalize_probe_event(item)
        if event is not None and event["at"] >= cutoff:
            events.append(event)
    events.sort(key=lambda item: (item["at"], item["source"], item["category"]))
    window["events"] = events
    window_counts = {category: 0 for category in PROBE_CATEGORIES}
    total_events = 0
    for event in events:
        category = event["category"]
        window_counts[category] = min(
            window_counts[category] + event["count"], 1_000_000)
        total_events = min(total_events + event["count"], 1_000_000)
    active = window_counts["permission_denied"] >= PROBE_ALERT_THRESHOLD
    previous_alerted = bool(window.get("alerted", False))
    notices: list[dict] = []
    if active and not previous_alerted:
        notices.append({
            "type": "probe_frequency",
            "category": "permission_denied",
            "count": window_counts["permission_denied"],
            "threshold": PROBE_ALERT_THRESHOLD,
        })
    elif not active and previous_alerted:
        notices.append({"type": "probe_recovered",
                        "category": "permission_denied"})
    window["alerted"] = active
    metrics = {
        "available": probe_metrics["available"],
        "counts": counts,
        "window_seconds": PROBE_WINDOW_SECONDS,
        "threshold": PROBE_ALERT_THRESHOLD,
        "events": total_events,
        "window_counts": window_counts,
        "alerted": active,
    }
    window["metrics"] = metrics
    window["updated_at"] = now
    return metrics, notices


def _trend_state(state: dict) -> dict:
    """Normalize the minute-level health trend to a strict whitelist."""
    raw = state.get("health_trend")
    if not isinstance(raw, dict):
        raw = {}
    entries: list[dict] = []
    raw_entries = raw.get("entries")
    if isinstance(raw_entries, list):
        for item in raw_entries:
            if not isinstance(item, dict):
                continue
            at = item.get("at")
            status = item.get("status")
            if not isinstance(at, (int, float)) or isinstance(at, bool):
                continue
            at = float(at)
            if not math.isfinite(at) or at <= 0:
                continue
            if not isinstance(status, str) or status not in _TREND_STATUSES:
                continue
            entries.append({"at": at, "status": status})
    entries.sort(key=lambda entry: entry["at"])
    entries = entries[-TREND_MAX_ENTRIES:]
    last_at = raw.get("last_at")
    if not isinstance(last_at, (int, float)) or isinstance(last_at, bool):
        last_at = 0.0
    last_at = float(last_at)
    if not math.isfinite(last_at) or last_at < 0:
        last_at = 0.0
    if last_at <= 0 and entries:
        last_at = entries[-1]["at"]
    trend = {
        "entries": entries,
        "last_at": last_at,
        "degraded_alerted": raw.get("degraded_alerted") is True,
        "gap_alerted": raw.get("gap_alerted") is True,
    }
    state["health_trend"] = trend
    return trend


def _trend_metrics(trend: dict, now: float, last_gap_s: float = 0.0,
                   gap_missed: int = 0) -> dict:
    cutoff = now - TREND_WINDOW_SECONDS
    entries = [
        entry for entry in trend["entries"]
        if entry["at"] >= cutoff and entry["at"] <= now + 5
    ]
    counts = {status: 0 for status in TREND_STATUSES}
    for entry in entries:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    healthy = counts["healthy"]
    abnormal = len(entries) - healthy
    consecutive = 0
    for entry in reversed(entries):
        if entry["status"] == "healthy":
            break
        consecutive += 1
    episodes = 0
    in_abnormal = False
    missed = 0
    max_gap = 0.0
    for index, entry in enumerate(entries):
        is_abnormal = entry["status"] != "healthy"
        if is_abnormal and not in_abnormal:
            episodes += 1
        in_abnormal = is_abnormal
        if index:
            gap = entry["at"] - entries[index - 1]["at"]
            if gap > max_gap:
                max_gap = gap
            if gap > TREND_GAP_SECONDS:
                missed += max(1, int(gap // 60) - 1)
    if last_gap_s > TREND_GAP_SECONDS and not any(
            abs(entry["at"] - (now - last_gap_s)) < 1e-6 for entry in entries):
        missed += gap_missed
    if last_gap_s > max_gap:
        max_gap = last_gap_s
    degraded_alerted = trend.get("degraded_alerted") is True
    gap_alerted = trend.get("gap_alerted") is True
    return {
        "window_seconds": TREND_WINDOW_SECONDS,
        "runs": len(entries),
        "healthy": healthy,
        "repaired": counts["repaired"],
        "degraded": counts["degraded"],
        "repair_failed": counts["repair_failed"],
        "abnormal": abnormal,
        "consecutive_abnormal": consecutive,
        "abnormal_episodes": episodes,
        "missed_runs": missed,
        "max_gap_s": round(max_gap, 1),
        "last_gap_s": round(max(0.0, last_gap_s), 1),
        "degraded_alerted": degraded_alerted,
        "gap_alerted": gap_alerted,
        "alerted": bool(degraded_alerted or gap_alerted),
    }


def _update_health_trend(state: dict, status: str, now: float,
                         *, dry_run: bool = False) -> tuple[dict, list[dict]]:
    """Aggregate minute-level health into a 15-minute deduplicated trend."""
    if dry_run:
        snapshot = {"health_trend": copy.deepcopy(state.get("health_trend"))}
        return _trend_metrics(_trend_state(snapshot), now), []
    trend = _trend_state(state)
    if status not in _TREND_STATUSES:
        status = "degraded"
    previous_last_at = trend["last_at"]
    gap_s = 0.0
    if previous_last_at > 0 and previous_last_at <= now + 5:
        gap_s = max(0.0, now - previous_last_at)
    missed_now = 0
    if gap_s > TREND_GAP_SECONDS:
        missed_now = max(1, int(gap_s // 60) - 1)
    notices: list[dict] = []
    gap_active = gap_s > TREND_GAP_SECONDS
    if gap_active and not trend["gap_alerted"]:
        trend["gap_alerted"] = True
        notices.append({
            "type": "trend_gap", "gap_s": round(gap_s, 1),
            "missed_runs": missed_now,
        })
    elif not gap_active and trend["gap_alerted"]:
        trend["gap_alerted"] = False
        notices.append({"type": "trend_gap_recovered"})
    cutoff = now - TREND_WINDOW_SECONDS
    entries = [
        entry for entry in trend["entries"]
        if entry["at"] >= cutoff and entry["at"] <= now + 5
    ]
    entries.append({"at": float(now), "status": status})
    entries.sort(key=lambda entry: entry["at"])
    trend["entries"] = entries[-TREND_MAX_ENTRIES:]
    trend["last_at"] = float(now)
    metrics = _trend_metrics(
        trend, now, last_gap_s=gap_s, gap_missed=missed_now)
    active = (
        metrics["consecutive_abnormal"] >= TREND_SUSTAINED_THRESHOLD
        or metrics["abnormal_episodes"] >= TREND_FLAP_EPISODES_THRESHOLD
    )
    if active and not trend["degraded_alerted"]:
        trend["degraded_alerted"] = True
        notices.append({
            "type": "trend_degraded",
            "consecutive": metrics["consecutive_abnormal"],
            "episodes": metrics["abnormal_episodes"],
        })
    elif not active and trend["degraded_alerted"]:
        trend["degraded_alerted"] = False
        notices.append({"type": "trend_recovered"})
    metrics["degraded_alerted"] = trend["degraded_alerted"]
    metrics["alerted"] = bool(
        trend["degraded_alerted"] or trend["gap_alerted"])
    return metrics, notices


def _trend_notice_warnings(notices: list[dict]) -> list[str]:
    warnings: list[str] = []
    for notice in notices:
        kind = notice.get("type")
        if kind == "trend_degraded":
            warnings.append(
                f"健康趋势告警：窗口内异常运行连续 "
                f"{notice['consecutive']} 次/异常片段 "
                f"{notice['episodes']} 段（窗口 "
                f"{TREND_WINDOW_SECONDS // 60} 分钟）")
        elif kind == "trend_recovered":
            warnings.append("健康趋势已恢复：窗口内指标回到正常范围")
        elif kind == "trend_gap":
            warnings.append(
                f"守护运行间隔告警：本次距上次成功报告约 "
                f"{round(notice['gap_s'])} 秒，疑似漏跑 "
                f"{notice['missed_runs']} 次")
        elif kind == "trend_gap_recovered":
            warnings.append("守护运行间隔已恢复正常")
    return warnings


def _observe(project: Path, state: dict, now: float,
             state_dir: Path | None = None) -> tuple[list[dict], dict, list[str]]:
    issues: list[dict] = []
    warnings: list[str] = []
    bridge_unit = _unit("qq-bridge.service")
    chamber_unit = _unit("openchamber.service")
    config = _safe_read_json(project / "config.json")
    config = config if isinstance(config, dict) else {}
    try:
        heartbeat_seconds = float(config.get("heartbeat_seconds", 20))
        liveness = float(config.get("liveness_timeout_seconds", 90))
        gateway_recover = float(config.get("gateway_recover_seconds", 20))
    except (TypeError, ValueError):
        heartbeat_seconds, liveness, gateway_recover = 20.0, 90.0, 20.0
    stale_after = max(90.0, heartbeat_seconds * 3, liveness + 15)
    gateway_threshold = max(120.0, gateway_recover * 3)

    heartbeat, heartbeat_error = _read_heartbeat(project) if bridge_unit["active"] else (None, "service_inactive")
    runtime = _safe_read_json(project / "state" / "runtime_mode.json")
    runtime = runtime if isinstance(runtime, dict) else {}
    mode = str(runtime.get("runtime_mode") or runtime.get("mode") or "online")
    hb_age = None
    gateway_ready = False
    gateway_down_s = 0
    hb_pid = 0
    if heartbeat is not None:
        hb_age = max(0.0, now - float(heartbeat["ts"]))
        gateway_ready = bool(heartbeat.get("gateway_ready"))
        try:
            gateway_down_s = int(heartbeat.get("gateway_down_s") or 0)
        except (TypeError, ValueError):
            gateway_down_s = 0
        hb_pid = int(heartbeat.get("pid") or 0)

    bridge_port = _port_for("qq-bridge", bridge_unit["pid"], 8000)
    chamber_port = _port_for("openchamber", chamber_unit["pid"], 23333)
    bridge_probe = {"ok": False, "error": "service_inactive", "attempts": 0}
    chamber_probe = {"ok": False, "error": "service_inactive", "attempts": 0}
    bridge_http_down = False
    chamber_http_down = False

    if not bridge_unit["active"]:
        if bridge_unit["state"] in ("activating", "deactivating", "reloading"):
            warnings.append("qq-bridge 正在切换状态")
        else:
            issues.append(_issue("qq-bridge", "service_inactive", "critical", True,
                                 "服务未运行或主进程不存在"))
    else:
        bridge_probe = _probe_http(f"http://127.0.0.1:{bridge_port}/", b"qq-bridge alive")
        warming = bridge_unit["uptime_s"] < STARTUP_GRACE
        if heartbeat is None:
            if not warming:
                issues.append(_issue("qq-bridge", "heartbeat_missing", "critical", True,
                                     f"心跳文件{heartbeat_error}，启动已超过 {STARTUP_GRACE} 秒"))
            else:
                warnings.append("qq-bridge 正在启动，暂未要求心跳")
        else:
            if hb_pid != bridge_unit["pid"]:
                issues.append(_issue("qq-bridge", "pid_mismatch", "critical", True,
                                     "心跳 PID 与 systemd 主进程不一致"))
            if hb_age is not None and hb_age > stale_after:
                issues.append(_issue("qq-bridge", "heartbeat_stale", "critical", True,
                                     f"心跳已 {hb_age:.0f} 秒未更新，阈值 {stale_after:.0f} 秒"))
            if mode != "offline_safe" and not gateway_ready and gateway_down_s >= gateway_threshold:
                issues.append(_issue("qq-bridge", "gateway_stalled", "critical", True,
                                     f"网关在线模式但未就绪 {gateway_down_s} 秒"))
            if not bridge_probe["ok"]:
                bridge_http_down = True
                if not warming:
                    streak = int(state["streaks"].get("qq_bridge_http", 0)) + 1
                    state["streaks"]["qq_bridge_http"] = streak
                    if streak >= 2:
                        issues.append(_issue("qq-bridge", "http_unhealthy", "critical", True,
                                             f"本机健康探针连续 {streak} 分钟失败 ({bridge_probe.get('error', 'unknown')})"))
                    else:
                        warnings.append("qq-bridge 本机健康探针首次失败，等待下一分钟确认")
            else:
                state["streaks"]["qq_bridge_http"] = 0
        if heartbeat is not None and hb_age is not None and hb_age <= stale_after:
            # A fresh heartbeat proves the process loop is alive regardless of HTTP timing.
            state["streaks"]["qq_bridge_http"] = 0 if bridge_probe["ok"] else state["streaks"].get("qq_bridge_http", 0)

    if not chamber_unit["active"]:
        if chamber_unit["state"] in ("activating", "deactivating", "reloading"):
            warnings.append("OpenChamber 正在切换状态")
        else:
            issues.append(_issue("openchamber", "service_inactive", "critical", True,
                                 "OpenChamber 服务未运行或主进程不存在"))
    else:
        chamber_probe = _probe_http(f"http://127.0.0.1:{chamber_port}/")
        if not chamber_probe["ok"] and chamber_unit["uptime_s"] >= STARTUP_GRACE:
            streak = int(state["streaks"].get("openchamber_http", 0)) + 1
            state["streaks"]["openchamber_http"] = streak
            if streak >= 3:
                issues.append(_issue("openchamber", "http_unhealthy", "critical", True,
                                     f"OpenChamber 本机探针连续 {streak} 分钟失败 ({chamber_probe.get('error', 'unknown')})"))
            else:
                warnings.append("OpenChamber 本机探针失败，等待连续确认")
        elif chamber_probe["ok"]:
            state["streaks"]["openchamber_http"] = 0

    log_counts, _ = _scan_logs(project, state, now)
    gateway_metrics, gateway_alert = _update_gateway_window(state, now)
    if gateway_alert:
        warnings.append(
            f"网关重连窗口异常：{gateway_metrics['reconnects']} 次断连、"
            f"{gateway_metrics['slow_recoveries']} 次慢恢复"
            f"（窗口 {GATEWAY_WINDOW_SECONDS // 60} 分钟）"
        )
    search_metrics, search_notices = _update_search_window(state, now)
    for notice in search_notices:
        kind = notice.get("type")
        if kind == "source_degraded":
            warnings.append(
                f"搜索源连续失败告警：{notice['source']} 连续 {notice['streak']} 次失败"
                f"（最近错误码 {notice['error']}，窗口 {SEARCH_WINDOW_SECONDS // 60} 分钟）"
            )
        elif kind == "source_recovered":
            warnings.append(f"搜索源已恢复：{notice['source']}")
        elif kind == "all_sources_failed":
            warnings.append(
                f"联网搜索全源失败：最近一次调用全部源失败"
                f"（窗口内 {notice['full_failures']} 次全源失败）"
            )
        elif kind == "search_recovered":
            warnings.append("联网搜索已恢复：最近一次调用至少一个源成功")
    plugin_metrics, plugin_notices = _update_plugin_window(state, now)
    for notice in plugin_notices:
        kind = notice.get("type")
        if kind == "plugin_failure":
            warnings.append(
                f"插件发现/加载失败告警：{notice['category']} 类失败 "
                f"{notice['count']} 次（阈值 {notice['threshold']}，"
                f"窗口 {PLUGIN_WINDOW_SECONDS // 60} 分钟）"
            )
        elif kind == "plugin_recovered":
            warnings.append(f"插件失败已恢复：{notice['category']} 类")
    vision_metrics, vision_notices = _update_vision_window(state, now)
    for notice in vision_notices:
        kind = notice.get("type")
        if kind == "vision_failure":
            warnings.append(
                f"视觉接口失败告警：{notice['category']} 类失败 "
                f"{notice['count']} 次（阈值 {notice['threshold']}，"
                f"窗口 {VISION_WINDOW_SECONDS // 60} 分钟）"
            )
        elif kind == "vision_recovered":
            warnings.append(f"视觉接口失败已恢复：{notice['category']} 类")
    probe_metrics, probe_notices = _update_probe_window(
        state, heartbeat, now)
    for notice in probe_notices:
        kind = notice.get("type")
        if kind == "probe_frequency":
            warnings.append(
                f"预期权限探测失败告警：{notice['category']} 类窗口内 "
                f"{notice['count']} 次（阈值 {notice['threshold']}，"
                f"窗口 {PROBE_WINDOW_SECONDS // 60} 分钟）"
            )
        elif kind == "probe_recovered":
            warnings.append(
                f"预期权限探测失败已恢复：{notice['category']} 类")
    git_config_metrics, git_config_notices = (
        _update_git_config_alerts(state, state_dir, now))
    for notice in git_config_notices:
        kind = notice.get("type")
        if kind == "git_config_alert":
            warnings.append(
                f"git 配置告警：{notice['code']}（只读自检，未自动删除锁）")
        elif kind == "git_config_recovered":
            warnings.append(f"git 配置告警已恢复：{notice['code']}")
    journal_counts = _scan_journal(now, state)
    severe_logs = log_counts["traceback"] + log_counts["critical"]
    if severe_logs:
        issues.append(_issue("qq-bridge", "runtime_traceback", "warning", False,
                             f"新增日志中检测到 {severe_logs} 条 traceback/critical，待代码复核"))
    elif any(log_counts[key] for key in ("api_error", "send_failure", "queue_corrupt")):
        warnings.append("新增日志包含 API/发送/队列异常，已计数待后续核对")
    if journal_counts["error"] or journal_counts["retry"]:
        warnings.append(f"系统日志新增 warning 级异常 {journal_counts['error']} 条，重试提及 {journal_counts['retry']} 条")

    observation = {
        "bridge": {
            "service": bridge_unit, "mode": mode,
            "heartbeat_age_s": round(hb_age, 1) if hb_age is not None else None,
            "heartbeat_count": 1 if heartbeat is not None else 0,
            "gateway_ready": gateway_ready, "gateway_down_s": gateway_down_s,
            "gateway_window": gateway_metrics,
            "http_ok": bool(bridge_probe["ok"]), "http_attempts": bridge_probe.get("attempts", 0),
            "http_error": bridge_probe.get("error", ""),
        },
        "openchamber": {
            "service": chamber_unit,
            "http_ok": bool(chamber_probe["ok"]), "http_attempts": chamber_probe.get("attempts", 0),
            "http_error": chamber_probe.get("error", ""),
        },
        "logs": {"files": log_counts, "journal": journal_counts,
                 "web_search": search_metrics, "plugins": plugin_metrics,
                 "vision": vision_metrics},
        "feedback_notify": _feedback_notify_metrics(project),
        "probes": probe_metrics,
        "deploy": {"git_config": git_config_metrics},
    }
    return issues, observation, warnings


def _repair_allowed(state: dict, service: str, now: float) -> tuple[bool, str]:
    paused = float(state["paused_until"].get(service, 0) or 0)
    if paused > now:
        return False, "paused_after_failures"
    if int(state["repair_failures"].get(service, 0)) >= PAUSE_AFTER_FAILURES:
        state["paused_until"][service] = now + PAUSE_SECONDS
        state["repair_failures"][service] = 0
        return False, "paused_after_failures"
    history = [row for row in state["repairs"] if isinstance(row, dict) and now - float(row.get("at", 0)) <= 3600]
    state["repairs"] = history
    same = [row for row in history if row.get("service") == service]
    if same and now - float(same[-1].get("at", 0)) < MIN_REPAIR_GAP:
        return False, "cooldown"
    if len(same) >= MAX_REPAIRS_PER_HOUR:
        return False, "hourly_retry_cap"
    return True, ""


def _wait_healthy(service: str, project: Path, started: float) -> tuple[bool, str]:
    deadline = time.monotonic() + (30 if service == "qq-bridge" else 15)
    while time.monotonic() < deadline:
        unit = _unit(f"{service}.service")
        if unit["active"]:
            if service == "qq-bridge":
                heartbeat, _ = _read_heartbeat(project)
                if heartbeat is not None and float(heartbeat.get("ts", 0)) >= started - 2:
                    if time.time() - float(heartbeat.get("ts", 0)) <= 30:
                        return True, "active_heartbeat_fresh"
            else:
                port = _port_for(service, unit["pid"], 23333)
                probe = _probe_http(f"http://127.0.0.1:{port}/")
                if probe["ok"]:
                    return True, "active_http_ok"
        time.sleep(1.5)
    return False, "post_repair_verification_timeout"


def _repair(service: str, reason: str, project: Path, state: dict) -> dict:
    now = time.time()
    allowed, blocked = _repair_allowed(state, service, now)
    if not allowed:
        return {"service": service, "requested": True, "executed": False,
                "action": "skipped", "reason": reason, "blocked_by": blocked}
    unit_name = f"{service}.service"
    before = _unit(unit_name)
    action = "restart" if before["active"] else "start"
    try:
        _root_systemctl(["reset-failed", unit_name], timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        pass
    try:
        result = _root_systemctl([action, unit_name], timeout=30)
        rc = result.returncode
        ok, proof = (False, "command_failed")
        if rc == 0:
            ok, proof = _wait_healthy(service, project, now)
    except subprocess.TimeoutExpired:
        rc, ok, proof = -1, False, "command_timeout"
    except OSError:
        rc, ok, proof = -1, False, "command_unavailable"
    record = {"service": service, "requested": True, "executed": True, "action": action,
              "reason": reason, "at": now, "rc": rc, "ok": ok, "proof": proof,
              "rollback": "未修改文件或状态；仅由 systemd 重启服务"}
    state["repairs"].append(record)
    if ok:
        state["repair_failures"][service] = 0
    else:
        state["repair_failures"][service] = int(state["repair_failures"].get(service, 0)) + 1
        if state["repair_failures"][service] >= PAUSE_AFTER_FAILURES:
            state["paused_until"][service] = time.time() + PAUSE_SECONDS
            state["repair_failures"][service] = 0
    return record


def _float_value(value: object, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _normalize_work_order_entry(value: object, now: float) -> dict | None:
    if isinstance(value, dict):
        status = value.get("status")
        if status not in _WORK_ORDER_STATUSES:
            status = "open"
        first_seen = _float_value(value.get("first_seen_at"), 0.0)
        last_seen = _float_value(value.get("last_seen_at"), 0.0)
        last_emitted = _float_value(value.get("last_emitted_at"), 0.0)
        if first_seen <= 0:
            first_seen = last_seen or last_emitted or now
        if last_seen <= 0:
            last_seen = first_seen
        healthy_samples = max(0, int(_float_value(value.get("healthy_samples"), 0)))
        severity = value.get("severity")
        if severity not in ("warning", "critical"):
            severity = "warning"
        resolved_at = _float_value(value.get("resolved_at"), 0.0)
        if status != "resolved":
            resolved_at = 0.0
        return {
            "status": status,
            "first_seen_at": first_seen,
            "last_seen_at": last_seen,
            "last_emitted_at": last_emitted,
            "healthy_samples": healthy_samples,
            "resolved_at": resolved_at,
            "severity": severity,
        }
    # Legacy guardian_state stored only the last emission epoch per signature.
    ts = _float_value(value, 0.0)
    if ts <= 0:
        return None
    return {
        "status": "open",
        "first_seen_at": ts,
        "last_seen_at": ts,
        "last_emitted_at": ts,
        "healthy_samples": 0,
        "resolved_at": 0.0,
        "severity": "warning",
    }


def _normalize_work_orders(lifecycle: object, legacy: object,
                           now: float) -> dict[str, dict]:
    entries: dict[str, dict] = {}
    if isinstance(lifecycle, dict):
        for signature, value in lifecycle.items():
            if not isinstance(signature, str) or not _WORK_ORDER_SIGNATURE_RE.fullmatch(signature):
                continue
            entry = _normalize_work_order_entry(value, now)
            if entry is not None:
                entries[signature] = entry
    if isinstance(legacy, dict):
        for signature, value in legacy.items():
            if (not isinstance(signature, str)
                    or not _WORK_ORDER_SIGNATURE_RE.fullmatch(signature)
                    or signature in entries):
                continue
            entry = _normalize_work_order_entry(value, now)
            if entry is not None:
                entries[signature] = entry
    return entries


def _work_order_event(signature: str, entry: dict, now: float,
                      event: str, detail: str) -> dict:
    service, _, code = signature.partition(":")
    return {
        "service": service,
        "code": code,
        "severity": entry.get("severity", "warning"),
        "repairable": False,
        "detail": detail,
        "at": now,
        "signature": signature,
        "status": entry["status"],
        "event": event,
        "suggested_plan": _WORK_ORDER_SUGGESTED_PLAN,
    }


def _update_work_orders(issues: list[dict], state: dict, now: float) -> list[dict]:
    """Track work-order lifecycle with dedupe and healthy-sample closure.

    Status flow: open -> pending_resolution -> resolved. A recurring issue
    resets the confirmation counter and reopens the signature. Only compact
    metadata (timestamps, counts, fixed status/severity) is stored; no raw
    log lines, identifiers or user text are kept.
    """
    entries = _normalize_work_orders(
        state.get("work_order_lifecycle"), state.get("work_orders"), now)
    orders: list[dict] = []
    active: set[str] = set()
    for issue in issues:
        if issue.get("repairable"):
            continue
        signature = f"{issue.get('service')}:{issue.get('code')}"
        if not _WORK_ORDER_SIGNATURE_RE.fullmatch(signature):
            continue
        active.add(signature)
        severity = issue.get("severity")
        if severity not in ("warning", "critical"):
            severity = "warning"
        detail = str(issue.get("detail") or "")[:200]
        entry = entries.get(signature)
        reopen = False
        if entry is None:
            entry = {
                "status": "open",
                "first_seen_at": now,
                "last_seen_at": now,
                "last_emitted_at": 0.0,
                "healthy_samples": 0,
                "resolved_at": 0.0,
                "severity": severity,
            }
            entries[signature] = entry
        else:
            entry["last_seen_at"] = now
            entry["severity"] = severity
            if entry["status"] != "open":
                reopen = True
                entry["status"] = "open"
                entry["first_seen_at"] = now
                entry["resolved_at"] = 0.0
                entry["healthy_samples"] = 0
        if (entry["last_emitted_at"] <= 0
                or now - entry["last_emitted_at"] >= WORK_ORDER_DEDUPE_SECONDS):
            entry["last_emitted_at"] = now
            orders.append(_work_order_event(
                signature, entry, now, "reopened" if reopen else "opened", detail))

    unresolved_threshold = max(1, int(WORK_ORDER_RESOLVE_CONFIRMATIONS))
    for signature in sorted(entries):
        if signature in active:
            continue
        entry = entries[signature]
        status = entry["status"]
        if status == "open":
            entry["healthy_samples"] = 1
            if entry["healthy_samples"] >= unresolved_threshold:
                entry["status"] = "resolved"
                entry["resolved_at"] = now
                orders.append(_work_order_event(
                    signature, entry, now, "resolved",
                    f"连续 {unresolved_threshold} 次健康采样未复发，工单归档"))
            else:
                entry["status"] = "pending_resolution"
                orders.append(_work_order_event(
                    signature, entry, now, "pending_resolution",
                    f"健康采样确认中（{entry['healthy_samples']}/{unresolved_threshold}）"))
        elif status == "pending_resolution":
            entry["healthy_samples"] = int(entry.get("healthy_samples", 0)) + 1
            if entry["healthy_samples"] >= unresolved_threshold:
                entry["status"] = "resolved"
                entry["resolved_at"] = now
                orders.append(_work_order_event(
                    signature, entry, now, "resolved",
                    f"连续 {unresolved_threshold} 次健康采样未复发，工单归档"))
        elif status == "resolved":
            resolved_at = _float_value(entry.get("resolved_at"), 0.0)
            if resolved_at and now - resolved_at > WORK_ORDER_RETENTION_SECONDS:
                del entries[signature]
    state["work_order_lifecycle"] = entries
    # Keep the legacy signature -> last-emitted epoch map for rollback safety.
    state["work_orders"] = {
        signature: entry["last_emitted_at"]
        for signature, entry in entries.items()
        if entry.get("last_emitted_at", 0.0) > 0
    }
    return orders


def _summarize_work_orders(state: dict, now: float) -> dict:
    entries = _normalize_work_orders(
        state.get("work_order_lifecycle"), state.get("work_orders"), now)
    counts = {"open": 0, "pending_resolution": 0, "resolved": 0}
    unresolved: list[str] = []
    for signature in sorted(entries):
        status = entries[signature]["status"]
        counts[status] = counts.get(status, 0) + 1
        if status in ("open", "pending_resolution"):
            unresolved.append(signature)
    return {
        "counts": counts,
        "unresolved": len(unresolved),
        "unresolved_signatures": unresolved,
    }


def _empty_work_order_index() -> dict:
    return {
        "version": 1,
        "updated_at": 0.0,
        "rotation_count": 0,
        "last_rotated_at": 0.0,
        "signatures": {},
    }


def _normalize_work_order_index_entry(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    status = value.get("status")
    if status not in _WORK_ORDER_STATUSES:
        return None
    event = value.get("event")
    if event not in _WORK_ORDER_EVENTS:
        event = ""
    severity = value.get("severity")
    if severity not in ("warning", "critical"):
        severity = "warning"
    return {
        "status": status,
        "event": event,
        "at": _float_value(value.get("at"), 0.0),
        "severity": severity,
    }


def _work_order_index_event(order: object, now: float) -> tuple[str, dict] | None:
    if not isinstance(order, dict):
        return None
    signature = order.get("signature")
    if (not isinstance(signature, str)
            or not _WORK_ORDER_SIGNATURE_RE.fullmatch(signature)):
        return None
    entry = _normalize_work_order_index_entry({
        "status": order.get("status"),
        "event": order.get("event"),
        "at": order.get("at", now),
        "severity": order.get("severity"),
    })
    if entry is None:
        return None
    return signature, entry


def _seed_work_order_index(path: Path, index: dict) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return
    for line in lines:
        if not line.strip():
            continue
        try:
            order = json.loads(line)
        except (ValueError, TypeError):
            continue
        parsed = _work_order_index_event(order, 0.0)
        if parsed is None:
            continue
        signature, entry = parsed
        if entry["at"] <= 0:
            continue
        index["signatures"][signature] = entry


def _load_work_order_index(state_dir: Path) -> dict:
    path = state_dir / WORK_ORDER_INDEX_FILE
    data = _safe_read_json(path)
    index = _empty_work_order_index()
    if isinstance(data, dict):
        index["updated_at"] = _float_value(data.get("updated_at"), 0.0)
        index["rotation_count"] = max(
            0, int(_float_value(data.get("rotation_count"), 0)))
        index["last_rotated_at"] = _float_value(
            data.get("last_rotated_at"), 0.0)
        signatures = data.get("signatures")
        if isinstance(signatures, dict):
            for signature, value in signatures.items():
                if (not isinstance(signature, str)
                        or not _WORK_ORDER_SIGNATURE_RE.fullmatch(signature)):
                    continue
                entry = _normalize_work_order_index_entry(value)
                if entry is not None:
                    index["signatures"][signature] = entry
        return index
    # Missing or corrupt index: rebuild a compact latest-status view from the
    # retained archive/current event files without copying details.
    for name in (WORK_ORDER_ARCHIVE_FILE, WORK_ORDER_FILE):
        candidate = state_dir / name
        if candidate.exists():
            _seed_work_order_index(candidate, index)
    return index


def _rotate_work_orders_if_needed(state_dir: Path, now: float,
                                  index: dict) -> bool:
    path = state_dir / WORK_ORDER_FILE
    try:
        stat = path.stat()
    except OSError:
        return False
    if stat.st_size <= 0:
        return False
    too_large = stat.st_size >= WORK_ORDER_ROTATE_BYTES
    too_old = (WORK_ORDER_ROTATE_MAX_AGE_SECONDS > 0
               and now - stat.st_mtime >= WORK_ORDER_ROTATE_MAX_AGE_SECONDS)
    if not (too_large or too_old):
        return False
    archive = state_dir / WORK_ORDER_ARCHIVE_FILE
    try:
        os.replace(path, archive)
    except OSError:
        return False
    index["rotation_count"] = int(index.get("rotation_count", 0)) + 1
    index["last_rotated_at"] = now
    return True


def _persist_work_order_events(state_dir: Path, orders: list[dict],
                               now: float) -> dict:
    """Rotate work_orders.jsonl and maintain a compact latest-status index.

    Rotation keeps one previous archive (`work_orders.jsonl.1`); the compact
    index stores only whitelisted status/event/timestamp/severity fields per
    valid signature so consumers can reconcile latest state after rotation.
    """
    index_path = state_dir / WORK_ORDER_INDEX_FILE
    index = _load_work_order_index(state_dir)
    index_existed = index_path.exists()
    rotated = _rotate_work_orders_if_needed(state_dir, now, index)
    written: list[dict] = []
    path = state_dir / WORK_ORDER_FILE
    if orders:
        try:
            with path.open("a", encoding="utf-8") as handle:
                for order in orders:
                    if _work_order_index_event(order, now) is None:
                        continue
                    handle.write(json.dumps(order, ensure_ascii=False) + "\n")
                    written.append(order)
        except OSError:
            pass
    signatures = index.setdefault("signatures", {})
    for order in written:
        parsed = _work_order_index_event(order, now)
        if parsed is not None:
            signature, entry = parsed
            signatures[signature] = entry
    if rotated or written or index_existed or index.get("signatures"):
        index["version"] = 1
        if rotated or written:
            index["updated_at"] = now
        try:
            _atomic_write(index_path,
                          json.dumps(index, ensure_ascii=False, indent=2) + "\n")
        except OSError:
            pass
    return {
        "rotated": rotated,
        "rotation_count": int(index.get("rotation_count", 0)),
        "index_signatures": len(index.get("signatures", {})),
        "archive_present": (state_dir / WORK_ORDER_ARCHIVE_FILE).exists(),
    }


def run(args: argparse.Namespace) -> dict:
    project = Path(args.project_dir).resolve()
    state_dir = Path(args.state_dir).resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(state_dir, 0o700)
    except OSError:
        pass
    lock_path = state_dir / "guardian.lock"
    with lock_path.open("a") as lock_handle:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "skipped", "reason": "previous_run_active"}
        now = time.time()
        tmp_cleanup = {
            "removed": 0, "kept_recent": 0, "kept_current": 0,
            "failed": 0, "error": "",
        }
        if not args.dry_run:
            tmp_cleanup = _cleanup_stale_state_tmp(state_dir, now)
        state = _load_state(state_dir / "guardian_state.json")
        issues, observation, warnings = _observe(
            project, state, now, state_dir)
        if not args.dry_run:
            state["last_run"] = now
        plan = []
        actions = []
        # One repair per service; choose the first critical issue for that service.
        handled = set()
        for issue in issues:
            if issue["repairable"] and issue["service"] not in handled:
                handled.add(issue["service"])
                if args.dry_run:
                    allowed, blocked = _repair_allowed(state, issue["service"], now)
                    plan.append({"step": "restart_service", "service": issue["service"],
                                 "reason": issue["code"], "would_execute": allowed,
                                 "blocked_by": blocked})
                else:
                    action = _repair(issue["service"], issue["code"], project, state)
                    actions.append(action)
                    if action["executed"]:
                        plan.append({"step": "restart_service", "service": issue["service"],
                                     "reason": issue["code"], "proof": action["proof"],
                                     "ok": action["ok"]})
            elif not issue["repairable"]:
                plan.append({"step": "queue_code_investigation", "service": issue["service"],
                             "reason": issue["code"]})
        if not plan:
            plan.append({"step": "no_op", "detail": "healthy; observe again in 60s"})
        orders = [] if args.dry_run else _update_work_orders(issues, state, now)
        work_order_summary = _summarize_work_orders(state, now)
        if not args.dry_run:
            work_order_summary["file"] = _persist_work_order_events(
                state_dir, orders, now)
        failed_actions = [a for a in actions if a.get("executed") and not a.get("ok")]
        blocked_actions = [a for a in actions if not a.get("executed")]
        if failed_actions or blocked_actions:
            status = "repair_failed" if failed_actions else "degraded"
        elif any(a.get("ok") for a in actions):
            status = "repaired"
        elif issues:
            status = "degraded"
        else:
            status = "healthy"
        if args.dry_run:
            observation["trend"], _ = _update_health_trend(
                state, status, now, dry_run=True)
        else:
            trend_metrics, trend_notices = _update_health_trend(
                state, status, now)
            observation["trend"] = trend_metrics
            warnings.extend(_trend_notice_warnings(trend_notices))
        report = {
            "version": VERSION, "at": now, "status": status,
            "observed": observation, "issues": issues, "warnings": warnings,
            "plan": plan, "actions": actions, "work_orders": orders,
            "work_order_summary": work_order_summary,
            "tmp_cleanup": tmp_cleanup,
            "next_check_seconds": 60,
            "limits": {"max_repairs_per_hour": MAX_REPAIRS_PER_HOUR,
                       "max_http_attempts_per_probe": HTTP_ATTEMPTS},
        }
        if not args.dry_run:
            _atomic_write(state_dir / "guardian_state.json",
                          json.dumps(state, ensure_ascii=False, indent=2) + "\n")
            latest = state_dir / "latest.json"
            _atomic_write(latest, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            history = state_dir / "history.jsonl"
            try:
                if history.exists() and history.stat().st_size > 2_000_000:
                    history.replace(state_dir / "history.jsonl.1")
                with history.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(report, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QQ bridge minute-level self-healing guardian")
    parser.add_argument("--project-dir", default=str(DEFAULT_PROJECT))
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--print-report", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = run(args)
    except Exception as exc:
        print(f"[qq-bridge-guardian] internal_error={type(exc).__name__}", file=sys.stderr)
        return 1
    if args.print_report:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"[qq-bridge-guardian] status={report['status']} issues={len(report.get('issues', []))} actions={len(report.get('actions', []))}")
    return 0 if report["status"] in ("healthy", "repaired", "skipped") else 1


if __name__ == "__main__":
    raise SystemExit(main())
