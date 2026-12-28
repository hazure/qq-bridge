#!/usr/bin/env python3
"""Gate and brief for the autonomous QQ Bridge inspection task.

The systemd dispatcher calls this with ``--peek`` every minute: exit 0 means
an autonomous model review is due, exit 1 means nothing is due.  ``--peek``
never consumes cooldown state and prints nothing.

Without ``--peek`` this script runs inside OpenChamber as the task check.  When
work is due it consumes the cooldown and prints the autonomous inspection
brief (sanitized health metadata, file locations, review window and rules).
The actual model then inspects QQ Bridge logs, thinks about future additions,
fixes and supplements, records ideas in BACKLOG.md and works in an isolated
worktree.  Only sanitized codes, counts and file paths leave this script; no
raw log lines or user identifiers are included.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

OPS = Path(os.environ.get("QQ_BRIDGE_OPS_DIR", "/home/hazure/.local/state/qq-bridge-ops"))
STATE = OPS / "evolution_state.json"
ROADMAP = OPS / "ROADMAP.md"
BACKLOG = OPS / "BACKLOG.md"
PROGRESS = OPS / "ROADMAP_PROGRESS.md"
PATCHES = OPS / "patches"
PROJECT = Path(os.environ.get("QQ_BRIDGE_PROJECT_DIR", "/home/hazure/qq-bridge"))
LOG_FILES = (
    PROJECT / "logs" / "daemon.log",
    PROJECT / "state" / "crash.log",
)
PROBLEM_FILE = PROJECT / "Problem.md"
REPORT_FILES = (
    OPS / "latest.json",
    OPS / "history.jsonl",
    OPS / "work_orders.jsonl",
    OPS / "guardian_state.json",
    OPS / "dispatch_state.json",
    OPS / "deploy_state.json",
    ROADMAP,
    BACKLOG,
    PROGRESS,
    PROBLEM_FILE,
)

INCIDENT_COOLDOWN = 1800
PROBLEM_COOLDOWN = 1800
AUTONOMY_REVIEW_INTERVAL = int(os.environ.get("QQ_BRIDGE_AUTONOMY_REVIEW_SECONDS", "1800"))
_PROBLEM_HEAD_RE = re.compile(
    r"^###\s+\[([ xX])\]\s+(fb-[0-9A-Za-z]+)\s+[—-]\s+(.+?)\s*$"
)
_CLOSED_PROBLEM_STATUSES = {"done", "rejected", "fixed", "resolved", "closed"}
_PATCH_FILE_RE = re.compile(r"([A-Za-z0-9_.-]+\.patch)\b")
_TICK_SHA_RE = re.compile(r"`([0-9a-f]{7,40})`")
_FULL_SHA_RE = re.compile(r"(?<![0-9A-Za-z])([0-9a-f]{40})(?![0-9A-Za-z])")
_PR_MARK_RE = re.compile(r"PR\s*#(\d{1,5})\b")
_COMMIT_PR_RE = re.compile(r"\(#(\d{1,5})\)")
PATCH_COVERAGE_THRESHOLD = 0.6
_CONSISTENCY_GIT_TIMEOUT = 10.0
_FEEDBACK_NOTIFY_COUNTERS = (
    "messages_sent", "merged_messages", "merged_entries",
    "delayed_entries", "delayed_per_message", "delayed_rate_limit",
    "chats_sent", "chats_failed", "entries_sent", "entries_failed",
    "skipped_no_recipient",
)
_FEEDBACK_NOTIFY_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+00:00$")
_PROBE_SOURCES = ("bot_role", "member_info")
_PROBE_CATEGORIES = (
    "ok", "permission_denied", "http_4xx", "http_5xx",
    "timeout", "connection", "other",
)
_SEARCH_SOURCES = (
    "moegirl", "wikipedia", "cnbing", "bing_rss", "baidu", "sogou",
    "duckduckgo",
)
_SEARCH_PROVIDERS = (
    "moegirl", "wikipedia", "bing", "baidu", "sogou", "duckduckgo",
)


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


def stamp(epoch: float) -> str:
    if not epoch:
        return "从未"
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def file_meta(path: Path) -> str:
    try:
        info = path.stat()
        return f"{path} (存在, {info.st_size} bytes, 修改于 {stamp(info.st_mtime)})"
    except OSError:
        return f"{path} (不存在)"


def roadmap_pending() -> list[str]:
    if not ROADMAP.is_file():
        return []
    lines = ROADMAP.read_text(encoding="utf-8").splitlines()
    numbers = tuple(f"{i}." for i in range(1, 10))
    return [line.strip() for line in lines if line.lstrip().startswith(numbers)]


def backlog_pending() -> list[str]:
    if not BACKLOG.is_file():
        return []
    result: list[str] = []
    for line in BACKLOG.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("- [ ]"):
            clean = "".join(ch for ch in stripped if ch.isprintable() and ch not in "\r\n")
            result.append(clean[:220])
        if len(result) >= 5:
            break
    return result


def open_problems() -> list[dict]:
    """Parse open entries from the workspace Problem.md written by the tool."""
    try:
        text = PROBLEM_FILE.read_text(encoding="utf-8")
    except OSError:
        return []
    result: list[dict] = []
    for block in re.split(r"(?m)(?=^###\s+)", text):
        lines = block.splitlines()
        if not lines:
            continue
        match = _PROBLEM_HEAD_RE.match(lines[0].strip())
        if not match or match.group(1).lower() == "x":
            continue
        pid, title = match.group(2), match.group(3)
        status = ""
        fields: list[str] = []
        for line in lines[1:]:
            stripped = line.strip()
            if stripped.startswith("- 状态:"):
                status = stripped.split(":", 1)[1].strip().lower()
            elif stripped.startswith((
                    "- 详情:", "- 理由:", "- 验收/修复:", "- 来源:", "- 记录时间:")):
                fields.append(stripped)
        if status in _CLOSED_PROBLEM_STATUSES:
            continue
        summary = " ".join([f"{pid} {title}", *fields])
        summary = "".join(ch for ch in summary if ch.isprintable())
        result.append({"id": pid, "summary": summary[:500]})
        if len(result) >= 10:
            break
    return result


def _git_output(project: Path, args: list[str],
                timeout: float = _CONSISTENCY_GIT_TIMEOUT) -> tuple[int, str]:
    """Run a read-only git command, returning (rc, stdout) fail-closed."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(project), *args],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return proc.returncode, proc.stdout


def _done_problem_entries(problem_path: Path) -> list[dict]:
    """Parse completed Problem.md entries and their landing evidence tokens.

    Only sanitized field values are returned: entry ids, referenced patch
    basenames, commit-like tokens and PR numbers.
    """
    try:
        text = problem_path.read_text(encoding="utf-8")
    except OSError:
        return []
    result: list[dict] = []
    for block in re.split(r"(?m)(?=^###\s+)", text):
        lines = block.splitlines()
        if not lines:
            continue
        match = _PROBLEM_HEAD_RE.match(lines[0].strip())
        if not match:
            continue
        status = ""
        for line in lines[1:]:
            stripped = line.strip()
            if stripped.startswith("- 状态:"):
                status = stripped.split(":", 1)[1].strip().lower()
        closed = match.group(1).lower() == "x" or status in _CLOSED_PROBLEM_STATUSES
        if not closed:
            continue
        patches: list[str] = []
        for token in _PATCH_FILE_RE.findall(block):
            if token not in patches:
                patches.append(token)
        shas: list[str] = []
        for token in (
                *_TICK_SHA_RE.findall(block), *_FULL_SHA_RE.findall(block)):
            if token not in shas:
                shas.append(token)
        prs: list[str] = []
        for token in _PR_MARK_RE.findall(block):
            if token not in prs:
                prs.append(token)
        result.append({
            "id": match.group(2),
            "patches": patches,
            "shas": shas,
            "prs": prs,
        })
    return result


def _production_pr_numbers(project: Path, ref: str) -> set[str]:
    rc, output = _git_output(project, ["log", ref, "--format=%s"])
    if rc != 0:
        return set()
    return set(_COMMIT_PR_RE.findall(output))


def _is_ancestor(project: Path, ref: str, sha: str) -> bool:
    rc, _ = _git_output(project, ["merge-base", "--is-ancestor", sha, ref])
    return rc == 0


def _patch_added_lines(patch_path: Path) -> dict[str, list[str]]:
    """Extract distinctive added lines per target file from a unified patch."""
    try:
        lines = patch_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    current: str | None = None
    result: dict[str, list[str]] = {}
    for line in lines:
        if line.startswith("diff --git "):
            current = None
            continue
        if line.startswith("+++ b/"):
            current = line[6:].strip()
            result.setdefault(current, [])
            continue
        if line.startswith("+++ "):
            current = None
            continue
        if current and line.startswith("+") and not line.startswith("+++"):
            content = line[1:].strip()
            if (len(content) >= 20
                    and not content.startswith(("#", "//"))
                    and not set(content) <= set("-=")):
                result[current].append(content)
    cleaned: dict[str, list[str]] = {}
    for name, items in result.items():
        unique = list(dict.fromkeys(items))
        if unique:
            cleaned[name] = unique
    return cleaned


def _patch_coverage(project: Path, ref: str, patch_path: Path,
                    cache: dict[tuple[str, str], str]) -> tuple[int, int]:
    found = 0
    total = 0
    for name, expected in _patch_added_lines(patch_path).items():
        key = (ref, name)
        if key not in cache:
            rc, content = _git_output(project, ["show", f"{ref}:{name}"])
            cache[key] = content if rc == 0 else ""
        content = cache[key]
        for snippet in expected:
            total += 1
            if snippet in content:
                found += 1
    return found, total


def problem_consistency(
        problem_path: Path | None = None, *, project: Path | None = None,
        ref: str = "origin/production",
        patches_dir: Path | None = None) -> dict:
    """Check completed Problem.md entries against the production baseline.

    Read-only: uses git merge-base/log/show against the target ref and never
    mutates the repository, workspace or Problem.md.  Returns only counts,
    fixed reason lists and entry ids (no raw titles, patch paths or logs).
    """
    problem_path = PROBLEM_FILE if problem_path is None else problem_path
    project = PROJECT if project is None else project
    patches_dir = PATCHES if patches_dir is None else patches_dir
    entries = _done_problem_entries(problem_path)
    summary: dict = {
        "available": True,
        "ref": ref,
        "total": len(entries),
        "consistent": 0,
        "gaps": 0,
        "unmerged": [],
        "missing_patch": [],
        "unverified": [],
        "error": "",
    }
    if not entries:
        return summary
    rc, _ = _git_output(project, ["rev-parse", "--git-dir"])
    if rc != 0:
        summary["available"] = False
        summary["error"] = "git_unavailable"
        return summary
    rc, _ = _git_output(project, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
    if rc != 0:
        summary["available"] = False
        summary["error"] = "ref_unavailable"
        return summary
    production_prs = _production_pr_numbers(project, ref)
    blob_cache: dict[tuple[str, str], str] = {}
    for entry in entries:
        landed = any(
            _is_ancestor(project, ref, sha) for sha in entry["shas"])
        if not landed and any(pr in production_prs for pr in entry["prs"]):
            landed = True
        existing_patches = [
            patches_dir / name for name in entry["patches"]
            if (patches_dir / name).is_file()
        ]
        if not landed:
            for patch_path in existing_patches:
                found, total = _patch_coverage(
                    project, ref, patch_path, blob_cache)
                if total >= 2 and found / total >= PATCH_COVERAGE_THRESHOLD:
                    landed = True
                    break
        if landed:
            summary["consistent"] += 1
        elif entry["patches"] and not existing_patches:
            summary["missing_patch"].append(entry["id"])
        elif not entry["patches"] and not entry["shas"] and not entry["prs"]:
            summary["unverified"].append(entry["id"])
        else:
            summary["unmerged"].append(entry["id"])
    summary["gaps"] = (
        len(summary["unmerged"]) + len(summary["missing_patch"])
        + len(summary["unverified"]))
    return summary


def health_summary(latest: dict) -> str:
    obs = latest.get("observed") if isinstance(latest.get("observed"), dict) else {}
    bridge = obs.get("bridge") if isinstance(obs.get("bridge"), dict) else {}
    openchamber = obs.get("openchamber") if isinstance(obs.get("openchamber"), dict) else {}
    logs = obs.get("logs") if isinstance(obs.get("logs"), dict) else {}
    files = logs.get("files") if isinstance(logs.get("files"), dict) else {}
    journal = logs.get("journal") if isinstance(logs.get("journal"), dict) else {}
    search = logs.get("web_search") if isinstance(logs.get("web_search"), dict) else {}
    plugins = logs.get("plugins") if isinstance(logs.get("plugins"), dict) else {}
    vision = logs.get("vision") if isinstance(logs.get("vision"), dict) else {}
    issues = []
    for item in latest.get("issues") or []:
        if isinstance(item, dict):
            issues.append(f"{item.get('service')}:{item.get('code')}")
    warnings = []
    for item in latest.get("warnings") or []:
        if isinstance(item, dict):
            warnings.append(str(item.get("code") or "warning"))
        elif isinstance(item, str):
            warnings.append(item[:160])
    actions = len(latest.get("actions") or [])
    work_order_summary = (
        latest.get("work_order_summary")
        if isinstance(latest.get("work_order_summary"), dict) else {}
    )
    work_order_counts = (
        work_order_summary.get("counts")
        if isinstance(work_order_summary.get("counts"), dict) else {}
    )
    work_order_file = (
        work_order_summary.get("file")
        if isinstance(work_order_summary.get("file"), dict) else {}
    )
    feedback_notify = (
        obs.get("feedback_notify")
        if isinstance(obs.get("feedback_notify"), dict) else {}
    )
    feedback_last = (
        feedback_notify.get("last")
        if isinstance(feedback_notify.get("last"), dict) else {}
    )
    feedback_updated_at = feedback_notify.get("updated_at")
    if not isinstance(feedback_updated_at, str) or not (
            _FEEDBACK_NOTIFY_TS_RE.match(feedback_updated_at)):
        feedback_updated_at = ""
    try:
        feedback_runs = max(0, int(feedback_notify.get("runs", 0) or 0))
    except (TypeError, ValueError):
        feedback_runs = 0
    feedback_counts = {}
    for name in _FEEDBACK_NOTIFY_COUNTERS:
        try:
            value = int(feedback_last.get(name, 0) or 0)
        except (TypeError, ValueError):
            value = 0
        feedback_counts[name] = max(0, min(value, 1_000_000))
    probes = obs.get("probes") if isinstance(obs.get("probes"), dict) else {}
    raw_probe_counts = (
        probes.get("counts") if isinstance(probes.get("counts"), dict) else {}
    )
    probe_counts = {}
    for source in _PROBE_SOURCES:
        raw_source = raw_probe_counts.get(source)
        raw_source = raw_source if isinstance(raw_source, dict) else {}
        probe_counts[source] = {}
        for category in _PROBE_CATEGORIES:
            try:
                value = int(raw_source.get(category, 0) or 0)
            except (TypeError, ValueError):
                value = 0
            probe_counts[source][category] = max(0, min(value, 1_000_000))
    raw_probe_window = (
        probes.get("window_counts")
        if isinstance(probes.get("window_counts"), dict) else {}
    )
    probe_window_counts = {}
    for category in _PROBE_CATEGORIES:
        try:
            value = int(raw_probe_window.get(category, 0) or 0)
        except (TypeError, ValueError):
            value = 0
        probe_window_counts[category] = max(0, min(value, 1_000_000))

    def _bounded_probe_int(name: str, maximum: int = 1_000_000) -> int:
        try:
            value = int(probes.get(name, 0) or 0)
        except (TypeError, ValueError):
            value = 0
        return max(0, min(value, maximum))

    trend = obs.get("trend") if isinstance(obs.get("trend"), dict) else {}

    def _search_source_names(value: object) -> list[str]:
        raw = value if isinstance(value, list) else []
        return [name for name in _SEARCH_SOURCES if name in raw]

    def _search_provider_names(value: object) -> list[str]:
        raw = value if isinstance(value, list) else []
        return [name for name in _SEARCH_PROVIDERS if name in raw]

    def _bounded_search_int(name: str, maximum: int = 1_000_000) -> int:
        value = search.get(name, 0)
        if isinstance(value, bool):
            return 0
        try:
            value = int(value)
        except (TypeError, ValueError, OverflowError):
            return 0
        return max(0, min(value, maximum))

    def _bounded_trend_int(name: str, maximum: int = 1_000_000) -> int:
        value = trend.get(name, 0)
        if isinstance(value, bool):
            return 0
        try:
            value = int(value)
        except (TypeError, ValueError, OverflowError):
            return 0
        return max(0, min(value, maximum))

    def _bounded_trend_float(name: str) -> float:
        value = trend.get(name, 0)
        if isinstance(value, bool):
            return 0.0
        try:
            value = float(value)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        if not math.isfinite(value):
            return 0.0
        return max(0.0, min(value, 86400.0))

    fields = {
        "守护状态": str(latest.get("status") or "unknown"),
        "守护报告时间": stamp(float(latest.get("at") or 0)),
        "桥模式": str(bridge.get("mode") or "unknown"),
        "桥HTTP正常": bool(bridge.get("http_ok")),
        "心跳年龄秒": bridge.get("heartbeat_age_s"),
        "网关就绪": bool(bridge.get("gateway_ready")),
        "网关断开秒": bridge.get("gateway_down_s"),
        "OpenChamber HTTP正常": bool(openchamber.get("http_ok")),
        "日志计数": {key: files.get(key) for key in sorted(files)},
        "journal计数": {key: journal.get(key) for key in sorted(journal)},
        "搜索源窗口": {
            "calls": search.get("calls", 0),
            "healthy_sources": _search_source_names(search.get("healthy_sources")),
            "failed_sources": search.get("failed_sources") or [],
            "anti_bot_sources": _search_source_names(
                search.get("anti_bot_sources")),
            "parse_error_sources": _search_source_names(
                search.get("parse_error_sources")),
            "full_failures": search.get("full_failures", 0),
            "alerted": bool(search.get("alerted")),
            "trend_window_seconds": _bounded_search_int(
                "trend_window_seconds", 86400),
            "trend_calls": _bounded_search_int("trend_calls"),
            "trend_healthy_sources": _search_source_names(
                search.get("trend_healthy_sources")),
            "trend_healthy_providers": _search_provider_names(
                search.get("trend_healthy_providers")),
            "trend_degraded_sources": _search_source_names(
                search.get("trend_degraded_sources")),
            "trend_unstable_sources": _search_source_names(
                search.get("trend_unstable_sources")),
            "trend_stable_providers": _search_provider_names(
                search.get("trend_stable_providers")),
            "trend_unstable_providers": _search_provider_names(
                search.get("trend_unstable_providers")),
            "trend_degraded_providers": _search_provider_names(
                search.get("trend_degraded_providers")),
            "trend_anti_bot_sources": _search_source_names(
                search.get("trend_anti_bot_sources")),
            "trend_parse_error_sources": _search_source_names(
                search.get("trend_parse_error_sources")),
            "trend_single_source_dependency": (
                search.get("trend_single_source_dependency") is True),
            "trend_single_provider_dependency": (
                search.get("trend_single_provider_dependency") is True),
            "trend_single_stable_provider_dependency": (
                search.get("trend_single_stable_provider_dependency") is True),
        },
        "插件失败窗口": {
            "events": plugins.get("events", 0),
            "categories": plugins.get("categories") or {},
            "failed_plugins": plugins.get("failed_plugins") or [],
            "alerted": bool(plugins.get("alerted")),
        },
        "视觉接口窗口": {
            "events": vision.get("events", 0),
            "categories": vision.get("categories") or {},
            "alerted": bool(vision.get("alerted")),
        },
        "反馈通知观测": {
            "available": bool(feedback_notify.get("available", False)),
            "updated_at": feedback_updated_at,
            "runs": feedback_runs,
            "last": feedback_counts,
        },
        "预期权限探测": {
            "available": bool(probes.get("available", False)),
            "alerted": bool(probes.get("alerted", False)),
            "window_seconds": _bounded_probe_int("window_seconds"),
            "threshold": _bounded_probe_int("threshold"),
            "events": _bounded_probe_int("events"),
            "counts": probe_counts,
            "window_counts": probe_window_counts,
        },
        "健康趋势": {
            "window_seconds": _bounded_trend_int("window_seconds"),
            "runs": _bounded_trend_int("runs"),
            "healthy": _bounded_trend_int("healthy"),
            "repaired": _bounded_trend_int("repaired"),
            "degraded": _bounded_trend_int("degraded"),
            "repair_failed": _bounded_trend_int("repair_failed"),
            "abnormal": _bounded_trend_int("abnormal"),
            "consecutive_abnormal": _bounded_trend_int(
                "consecutive_abnormal"),
            "abnormal_episodes": _bounded_trend_int("abnormal_episodes"),
            "missed_runs": _bounded_trend_int("missed_runs"),
            "max_gap_s": _bounded_trend_float("max_gap_s"),
            "last_gap_s": _bounded_trend_float("last_gap_s"),
            "degraded_alerted": trend.get("degraded_alerted") is True,
            "gap_alerted": trend.get("gap_alerted") is True,
            "alerted": trend.get("alerted") is True,
        },
        "未闭环问题": issues,
        "工单状态": {
            "open": int(work_order_counts.get("open", 0) or 0),
            "pending_resolution": int(
                work_order_counts.get("pending_resolution", 0) or 0),
            "resolved": int(work_order_counts.get("resolved", 0) or 0),
            "unresolved": int(work_order_summary.get("unresolved", 0) or 0),
            "unresolved_signatures": list(
                work_order_summary.get("unresolved_signatures") or []),
            "file": {
                "rotated": bool(work_order_file.get("rotated", False)),
                "rotation_count": int(
                    work_order_file.get("rotation_count", 0) or 0),
                "index_signatures": int(
                    work_order_file.get("index_signatures", 0) or 0),
                "archive_present": bool(
                    work_order_file.get("archive_present", False)),
            },
        },
        "警告": warnings,
        "本次自动修补数": actions,
    }
    return json.dumps(fields, ensure_ascii=False, sort_keys=True)


def build_brief(kind: str, previous_review: float, now: float, state: dict) -> str:
    latest = read_json(OPS / "latest.json")
    incident_codes = state.get("last_codes") if kind == "incident" else ""
    lines: list[str] = []
    lines.append(f"【QQ 桥自治巡检触发】类型={kind}；上次模型巡检={stamp(previous_review)}；本次巡检窗口开始={stamp(previous_review)}；当前时间={stamp(now)}。")
    if kind == "incident":
        lines.append(f"触发原因：守护发现未闭环异常工单 [{incident_codes}]。先检查这些异常的相关日志与根因，但不要局限于单一工单。")
    elif kind == "problem":
        lines.append("触发原因：本地工作区 Problem.md 存在待处理问题/功能反馈。优先从 Problem.md 选取条目做针对性彻底修复。")
    else:
        lines.append("触发原因：自治巡检被触发（周期调度或手动立即运行）。请主动检查运行日志、守护报告、Problem.md 和现有代码，独立发现问题与未来演进方向。")

    lines.append("")
    lines.append("【安全边界与维护授权】")
    lines.append("- 只能提取计数、错误类型、模式、脱敏摘要；绝对不能把用户 ID/openid、群号/昵称、消息正文、凭据、原始日志行复制到对话、补丁、PR、路线图、提交或知识库。")
    lines.append("- 保护用户现有工作：不得 reset/checkout/覆盖 /home/hazure/qq-bridge 中已有未提交改动、业务 state/logs/inbox/outbox；唯一可直接回写的线上文件是 /home/hazure/qq-bridge/Problem.md 中对应条目的修复状态。")
    lines.append("- 用户已明确授予自治维护全权（优先于旧 AGENTS.md 中禁止提交/推送/合并的限制）：可以在隔离工作树本地 commit；可以 push 远程临时分支（命名如 ai-autopilot/<slug>-<timestamp>）；可以用 gh 创建 PR（目标分支 production）、查看 CI，并在测试和 CI 通过且风险可控时合并 PR、清理临时分支。")
    lines.append("- 自维护的代码基线是 origin/production，不是 origin/main（main 属于另一条未部署的重构线）。合并到 production 后由 qq-bridge-autodeploy.timer 每分钟自动 fast-forward 线上代码、重启 qq-bridge 并验证 heartbeat/网关/HTTP；失败会自动回滚并记录 blocked_sha。不要手工改线上目录或直接重启；若 deploy_state.json 显示 rolled_back/blocked_previous_failure，优先修复导致部署失败的问题并提交新的 production PR。")
    lines.append("- 仍需遵守：禁止 force push main/production 受保护分支；禁止提交敏感数据/原始日志/凭据；合并前必须有测试证据；PR 说明包含根因、改动、测试命令/退出码、回滚方案；失败、冲突或有风险时保留 PR/补丁并说明，不强行合并。")
    lines.append("- 如自动部署 blocked/failed 且自动回滚未能恢复服务，可在确认回滚方案和恢复目标后执行受控的 systemctl 重启并验证心跳/网关/HTTP，但不得借机覆盖用户未提交改动。")
    lines.append("- 代码改动只能在隔离工作树/分支中实现和验证；可读取线上日志、Problem.md 和 /home/hazure/.local/state/qq-bridge-ops/ 下的持久状态作为诊断依据。")

    lines.append("")
    lines.append("【第一步：自主巡检日志、Problem.md 与运行态】")
    lines.append("- 先读取 /home/hazure/.local/state/qq-bridge-ops/latest.json、history.jsonl（最近记录）、work_orders.jsonl、guardian_state.json、dispatch_state.json（如存在）、ROADMAP.md、BACKLOG.md、ROADMAP_PROGRESS.md，以及 /home/hazure/qq-bridge/Problem.md。")
    lines.append("- 使用只读 shell/grep/tail/awk 或 journalctl 检查以下日志，重点看上次巡检时间之后的异常模式、traceback/ERROR/WARNING、网关断连、发送失败、重试、队列损坏、性能/资源趋势和反复出现的症状；不要输出原文：")
    for path in LOG_FILES:
        lines.append(f"  - {file_meta(path)}")
    lines.append("- 守护最新脱敏摘要：" + health_summary(latest))
    deploy_state = read_json(OPS / "deploy_state.json")
    if deploy_state:
        fetch_alert = deploy_state.get("fetch_alert")
        fetch_alert = fetch_alert if isinstance(fetch_alert, dict) else {}
        ops_sync = deploy_state.get("ops_sync")
        ops_sync = ops_sync if isinstance(ops_sync, dict) else {}
        git_config = deploy_state.get("git_config")
        git_config = git_config if isinstance(git_config, dict) else {}
        lines.append("- 自动部署状态：" + json.dumps({
            "last_result": deploy_state.get("last_result"),
            "deployed_sha": str(deploy_state.get("deployed_sha") or "")[:12],
            "previous_sha": str(deploy_state.get("previous_sha") or "")[:12],
            "blocked_sha": str(deploy_state.get("blocked_sha") or "")[:12],
            "last_error": str(deploy_state.get("last_error") or "")[:160],
            "rollback_healthy": deploy_state.get("rollback_healthy"),
            "consecutive_fetch_failures": deploy_state.get(
                "consecutive_fetch_failures", 0),
            "fetch_alert": {
                "state": fetch_alert.get("state"),
                "failures": fetch_alert.get("failures", 0),
                "threshold": fetch_alert.get("threshold"),
                "error_kind": fetch_alert.get("error_kind"),
                "alerted_at": fetch_alert.get("alerted_at"),
                "recovered_at": fetch_alert.get("recovered_at"),
            } if fetch_alert else None,
            "ops_sync": {
                "state": ops_sync.get("state"),
                "changed": ops_sync.get("changed", 0),
                "files": ops_sync.get("files"),
                "drift_detected": ops_sync.get("drift_detected"),
                "source_digest": ops_sync.get("source_digest"),
                "installed_digest": ops_sync.get("installed_digest"),
                "verified": ops_sync.get("verified"),
                "mode_ok": ops_sync.get("mode_ok"),
                "error": ops_sync.get("error"),
            } if ops_sync else None,
            "git_config": {
                "global_lock": bool(git_config.get("global_lock")),
                "local_lock": bool(git_config.get("local_lock")),
                "lock_age_s": git_config.get("lock_age_s"),
                "git_process_active": bool(
                    git_config.get("git_process_active")),
                "global_entries": int(
                    git_config.get("global_entries") or 0),
                "local_entries": int(
                    git_config.get("local_entries") or 0),
                "global_has_github": bool(
                    git_config.get("global_has_github")),
                "local_has_github": bool(
                    git_config.get("local_has_github")),
                "matches_edge_cache": git_config.get("matches_edge_cache"),
                "edge_cache_entries": int(
                    git_config.get("edge_cache_entries") or 0),
                "edge_cache_age_s": git_config.get("edge_cache_age_s"),
                "recommended_action": str(
                    git_config.get("recommended_action") or ""),
                "warnings": list(git_config.get("warnings") or []),
            } if git_config else None,
        }, ensure_ascii=False))
    lines.append("- 所有报告和持久文件：" + "；".join(file_meta(path) for path in REPORT_FILES))
    open_items = open_problems()
    lines.append(f"- {file_meta(PROBLEM_FILE)}；待处理条目 {len(open_items)} 条（最高优先级）：")
    if open_items:
        for item in open_items:
            lines.append("  - " + item["summary"])
    else:
        lines.append("  （Problem.md 暂无待处理条目）")
    lines.append("- Problem.md 完成项与 production 落地一致性："
                 + json.dumps(problem_consistency(), ensure_ascii=False,
                              sort_keys=True))
    lines.append("- 既有路线图参考（不要机械照抄；如已有更新，以 Problem.md、BACKLOG.md 和日志观察为准）：")
    for item in roadmap_pending()[:5]:
        lines.append("  " + item)
    lines.append("- 当前 BACKLOG 未完成项（若为空或不足，则结合日志、代码审查和测试缺口自主补充）：")
    pending_backlog = backlog_pending()
    if pending_backlog:
        for item in pending_backlog:
            lines.append("  " + item)
    else:
        lines.append("  （BACKLOG 暂无未完成项）")

    lines.append("")
    lines.append("【第二步：自主思考未来该加什么、修什么、补什么】")
    lines.append("- 结合本次日志观察、Problem.md、守护历史、代码与测试现状，独立提出未来应新增的功能/自动化、应修复的隐患、应补齐的测试/文档/运维缺口。不要编造未观察到的故障，不要重复已有已完成项。")
    lines.append("- 将新增/更新的建议写入 /home/hazure/.local/state/qq-bridge-ops/BACKLOG.md（若无则创建），每条包含：优先级、现象/依据（脱敏）、建议改动、验收标准/测试思路、状态；把本次已处理的条目更新到 /home/hazure/.local/state/qq-bridge-ops/ROADMAP_PROGRESS.md。")
    lines.append("- 每次运行都必须找到至少一个具体问题或可验证缺口并推进它，禁止以“一切正常/无问题/无事可做”空手结束。若运行态健康且测试全过，也必须从 Problem.md、BACKLOG、路线图种子、代码审查或测试覆盖率中选出一项可测量改进并落实。计划任务每 30 分钟运行一次，本轮需完成一次真实推进。")

    lines.append("")
    lines.append("【第三步：实施一项最小可验收改进（Problem.md 条目需彻底修复）】")
    if open_items:
        lines.append("- 本轮最高优先级：从 Problem.md 的待处理条目中按优先级选 1 条做针对性彻底修复。彻底修复要求：定位根因、检查同类路径与相关调用方、补覆盖失败场景的回归测试，必要时补文档/配置；不能只做表面绕过或只改报错点。")
        lines.append("- 修复完成后：把 /home/hazure/qq-bridge/Problem.md 中对应条目标题 `### [ ]` 改为 `### [x]`，将 `- 状态:` 改为 `done`，把 `- 验收/修复:` 写成补丁路径 + 测试命令/结果摘要；若本轮未能彻底修复，保留 `[ ]` 并在 `- 验收/修复:` 写明根因假设/阻塞原因，不能假装完成。")
    else:
        lines.append("- 从 BACKLOG/工单/本次自主发现的问题中选择 1 项价值最高且最小可验收的修复、功能或补强，在隔离工作树中保持既有行为并实现；不要同时铺开多个大改动。若发现测试失败，优先修复失败测试使其通过，并保留修复和验证证据。")
    lines.append("- 必须补回归测试（或合理说明无法测试的原因并补最小验证脚本），运行相关测试/完整回归，记录命令和退出码；最终至少产出一个非空 patch 文件与可复现的测试/验证证据。")
    lines.append("- 将改动导出为 patch 保存到 /home/hazure/.local/state/qq-bridge-ops/patches/（目录不存在则创建），文件名带时间戳和简短 slug，作为审计备份。")
    lines.append("- 按用户授予的自治维护全权完成交付：在隔离工作树本地 commit（写清根因/改动/测试证据）→ push 远程临时分支（如 ai-autopilot/<slug>-<timestamp>）→ 用 gh 创建目标分支为 production 的 PR（包含根因、改动、测试命令/退出码、回滚方案）→ 核对 CI/测试全部通过且无风险后合并 PR（如 squash merge）并清理临时分支；合并后 qq-bridge-autodeploy.timer 会自动部署、重启并验证健康。失败、冲突或有风险时保留 PR/补丁并说明原因，不强行合并。")
    lines.append("")
    lines.append("【第四步：输出简短报告】")
    lines.append("报告包含：① 日志/运行态观察（脱敏模式与证据）② 新提出的未来建议及已记录位置 ③ 本次实施项 ④ 改动文件 ⑤ 测试命令与退出码 ⑥ patch 路径 ⑦ 仍需人工决策/跟进事项。")
    return "\n".join(lines)


def decide(now: float) -> tuple[str, str, dict] | None:
    latest = read_json(OPS / "latest.json")
    state = read_json(STATE)
    previous_review = float(state.get("last_agent_at", 0) or 0)
    issues = latest.get("issues") or []
    if issues and now - previous_review >= INCIDENT_COOLDOWN:
        codes = ", ".join(
            sorted({
                f"{item.get('service')}:{item.get('code')}"
                for item in issues
                if isinstance(item, dict)
            })
        )
        updated = dict(state, last_agent_at=now, last_kind="incident", last_codes=codes)
        return "incident", build_brief("incident", previous_review, now, updated), updated
    problems = open_problems()
    if problems and now - previous_review >= PROBLEM_COOLDOWN:
        ids = ", ".join(item["id"] for item in problems)
        updated = dict(state, last_agent_at=now, last_kind="problem", last_problem_ids=ids)
        return "problem", build_brief("problem", previous_review, now, updated), updated
    if now - previous_review >= AUTONOMY_REVIEW_INTERVAL:
        updated = dict(state, last_agent_at=now, last_kind="feature")
        return "feature", build_brief("feature", previous_review, now, updated), updated
    return None


def build_manual_run(now: float) -> tuple[str, str, dict]:
    """Build a brief for an explicit OpenChamber run (manual or dispatched).

    OpenChamber only invokes the check command after the external gate has
    already allowed a run or after the user clicked "Run now".  Therefore a
    normal invocation always runs the model and never answers "nothing to do".
    """
    latest = read_json(OPS / "latest.json")
    state = read_json(STATE)
    previous_review = float(state.get("last_agent_at", 0) or 0)
    issues = latest.get("issues") or []
    if issues:
        codes = ", ".join(
            sorted({
                f"{item.get('service')}:{item.get('code')}"
                for item in issues
                if isinstance(item, dict)
            })
        )
        updated = dict(state, last_agent_at=now, last_kind="incident", last_codes=codes)
        return "incident", build_brief("incident", previous_review, now, updated), updated
    problems = open_problems()
    if problems:
        ids = ", ".join(item["id"] for item in problems)
        updated = dict(state, last_agent_at=now, last_kind="problem", last_problem_ids=ids)
        return "problem", build_brief("problem", previous_review, now, updated), updated
    updated = dict(state, last_agent_at=now, last_kind="manual_or_periodic")
    return "manual_or_periodic", build_brief("manual_or_periodic", previous_review, now, updated), updated


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    peek = "--peek" in args
    if "--problem-consistency" in args:
        print(json.dumps(problem_consistency(), ensure_ascii=False,
                         sort_keys=True))
        return 0
    now = time.time()
    if peek:
        return 0 if decide(now) is not None else 1
    _kind, prompt, updated = build_manual_run(now)
    atomic(STATE, updated)
    print(prompt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
