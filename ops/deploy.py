#!/usr/bin/env python3
"""Automatic production deployment for QQ Bridge.

The autonomous maintenance workflow merges fixes into the remote
``production`` branch.  This timer-driven script watches that branch,
fast-forwards the live checkout in ``/home/hazure/qq-bridge``, restarts
``qq-bridge.service``, verifies heartbeat/gateway/HTTP health, and rolls
back to the previous commit if verification fails.

Safety properties:
- only fast-forward merges from the configured production branch;
- refuses to overwrite tracked local modifications;
- blocks a failed target SHA from retry loops until a new commit arrives;
- serialises deployments with a file lock;
- records sanitized state/history under the persistent ops state dir.

Local-only files (state/, logs/, Problem.md, .env, skill dirs) are never
touched by the fast-forward merge.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import concurrent.futures
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import signal
import socket
import ssl
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_PROJECT = Path("/home/hazure/qq-bridge")
DEFAULT_STATE_DIR = Path("/home/hazure/.local/state/qq-bridge-ops")
DEFAULT_OPS_INSTALL_DIR = Path("/home/hazure/.local/lib/qq-bridge-ops")
OPS_SYNC_FILES = (
    "deploy.py",
    "self_heal.py",
    "autonomy_check.py",
    "autonomy_dispatch.py",
)
OPS_FILE_MODE = 0o755
DEFAULT_REMOTE = "origin"
DEFAULT_BRANCH = "production"
DEFAULT_HEALTH_URL = "http://127.0.0.1:8000/"
DEFAULT_WAIT_SECONDS = 45.0
DEFAULT_POLL_SECONDS = 1.0
GIT_TIMEOUT = 30
FETCH_ALERT_THRESHOLD = 3
GITHUB_META_URL = "https://api.github.com/meta"
EDGE_CACHE_NAME = "github_edge_cache.json"
EDGE_CACHE_SECONDS = 1800
EDGE_PROBE_TIMEOUT = 2.0
EDGE_MAX_WORKING_IPS = 8
# The host's DNS may return an unreachable github.com address; discover
# currently reachable GitHub HTTPS edge IPs through the reachable API host
# and cache the working ones for git fetch/push.  Seeds are always probed
# first but only cached after a successful git-smart-HTTP probe.
DEFAULT_GITHUB_IPS = (
    "20.205.243.166",
    "140.82.112.3",
    "140.82.114.3",
    "4.207.215.241",
    "172.134.120.129",
    "48.202.248.40",
)
_EDGE_SSL_CONTEXT = ssl.create_default_context()


def _valid_ipv4(value: str) -> str:
    try:
        addr = ipaddress.ip_address(str(value))
    except ValueError:
        return ""
    return str(addr) if addr.version == 4 else ""


def _normalize_edge_ips(values) -> list[str]:
    normalized: list[str] = []
    for value in values if isinstance(values, (list, tuple)) else ():
        if not isinstance(value, str):
            continue
        ip = _valid_ipv4(value.strip())
        if ip and ip not in normalized:
            normalized.append(ip)
    return normalized


def _github_repo_path(url: str) -> str:
    """Extract a safe owner/repo path from a GitHub HTTPS remote URL."""
    prefix = "https://github.com/"
    if not isinstance(url, str) or not url.startswith(prefix):
        return ""
    path = url[len(prefix):].split("?", 1)[0].split("#", 1)[0].strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) != 2:
        return ""
    allowed = set(
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
    if any(not part or part in (".", "..") or part.startswith(".")
           or any(ch not in allowed for ch in part)
           for part in parts):
        return ""
    return "/".join(parts)


def _probe_github_edge(ip: str, timeout: float = EDGE_PROBE_TIMEOUT,
                       repo_path: str = "") -> bool:
    """Probe the git smart-HTTP endpoint, not just the HTML homepage.

    Some edges answer ``HEAD /`` but stall on git fetch.  Requesting the
    repo's ``info/refs`` endpoint (or ``GET /`` when no repo is known)
    validates the path git actually uses.
    """
    ip = _valid_ipv4(ip)
    if not ip:
        return False
    target = "/"
    expected = (b"200",)
    if repo_path:
        target = f"/{repo_path}.git/info/refs?service=git-upload-pack"
        expected = (b"200", b"401", b"403")
    try:
        raw = socket.create_connection((ip, 443), timeout=timeout)
        try:
            conn = _EDGE_SSL_CONTEXT.wrap_socket(
                raw, server_hostname="github.com")
            try:
                conn.sendall((
                    f"GET {target} HTTP/1.0\r\n"
                    "Host: github.com\r\n"
                    "User-Agent: git/2.0 (qq-bridge-deploy-probe)\r\n"
                    "Accept: */*\r\n"
                    "Connection: close\r\n\r\n").encode("ascii"))
                head = b""
                while b"\n" not in head and len(head) < 256:
                    chunk = conn.recv(128)
                    if not chunk:
                        break
                    head += chunk
                line = head.split(b"\r\n", 1)[0].split(b"\n", 1)[0]
                parts = line.split()
                return (len(parts) >= 2
                        and parts[0].startswith(b"HTTP/")
                        and parts[1] in expected)
            finally:
                conn.close()
        finally:
            raw.close()
    except Exception:
        return False


def _write_edge_cache(state_dir: Path | None, ips) -> None:
    if state_dir is None:
        return
    cache_path = Path(state_dir) / EDGE_CACHE_NAME
    try:
        atomic_write(cache_path, {
            "at": time.time(),
            "ips": _normalize_edge_ips(ips),
        })
    except OSError:
        pass


def _promote_edge_ip(state_dir: Path | None, ip: str,
                     failed_ips=()) -> None:
    """Move the last working IP to the front and drop failed edges."""
    ip = _valid_ipv4(ip)
    if state_dir is None or not ip:
        return
    cached = read_json(Path(state_dir) / EDGE_CACHE_NAME)
    current = _normalize_edge_ips(cached.get("ips"))
    failed = set(_normalize_edge_ips(list(failed_ips)))
    kept = [item for item in current if item != ip and item not in failed]
    _write_edge_cache(state_dir, [ip] + kept)


def discover_github_ips(state_dir: Path | None = None,
                        *, force: bool = False,
                        repo_path: str = "",
                        write_cache: bool = True) -> list[str]:
    cache_path = (Path(state_dir) / EDGE_CACHE_NAME) if state_dir else None
    if cache_path and not force:
        cached = read_json(cache_path)
        ips = _normalize_edge_ips(cached.get("ips"))
        if (ips
                and time.time() - float(cached.get("at") or 0) < EDGE_CACHE_SECONDS):
            return ips
    candidates: list[str] = []
    try:
        meta = json.load(urllib.request.urlopen(
            GITHUB_META_URL, timeout=8))
        for entry in list(meta.get("web", [])) + list(meta.get("git", [])):
            try:
                network = ipaddress.ip_network(str(entry), strict=False)
            except ValueError:
                continue
            if network.version != 4:
                continue
            hosts = list(network.hosts())
            if len(hosts) <= 2:
                candidates.extend(str(host) for host in hosts)
            elif network.prefixlen >= 24:
                candidates.extend(str(host) for host in hosts[:2] + hosts[-2:])
            elif hosts:
                candidates.extend(str(host) for host in
                                  (hosts[0], hosts[len(hosts) // 2], hosts[-1]))
    except Exception:
        candidates = []
    candidates = _normalize_edge_ips(
        list(DEFAULT_GITHUB_IPS) + candidates)
    working: list[str] = []

    def probe(ip: str) -> bool:
        return _probe_github_edge(
            ip, timeout=EDGE_PROBE_TIMEOUT, repo_path=repo_path)

    if candidates:
        futures: dict[concurrent.futures.Future, str] = {}
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=64)
        try:
            futures = {executor.submit(probe, ip): ip
                       for ip in candidates}
            for future in concurrent.futures.as_completed(futures):
                if future.result():
                    ip = futures[future]
                    if ip not in working:
                        working.append(ip)
                    if len(working) >= EDGE_MAX_WORKING_IPS:
                        break
        finally:
            for future in list(futures):
                future.cancel()
            executor.shutdown(wait=False, cancel_futures=True)
    if not working:
        # Never cache unverified seeds as if they were working; clearing the
        # cache makes the next cycle rediscover instead of pinning dead edges.
        # Callers that must preserve a last-known-good cache (fetch fallback)
        # can pass write_cache=False.
        if write_cache:
            _write_edge_cache(state_dir, [])
        return list(DEFAULT_GITHUB_IPS)
    if write_cache:
        _write_edge_cache(state_dir, working)
    return working


def _set_git_resolve(project: Path, ip: str, scope: str) -> bool:
    command = ["git"]
    if scope == "local":
        command.extend(["-C", str(project)])
    command.extend([
        "config", f"--{scope}", "--replace-all",
        "http.curloptResolve", f"github.com:443:{ip}",
    ])
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=5, check=False)
    except Exception:
        return False
    return result.returncode == 0


def _remember_github_ip(project: Path, ip: str) -> None:
    """Update repo/global git config so future pushes use a working edge IP."""
    ip = _valid_ipv4(ip)
    if not ip:
        return
    for scope in ("local", "global"):
        _set_git_resolve(project, ip, scope)


def _ordered_resolve_ips(values) -> list[str]:
    ips: list[str] = []
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        parts = value.strip().split(":")
        if len(parts) < 3 or parts[0].lower() != "github.com":
            continue
        ip = _valid_ipv4(parts[-1])
        if ip and ip not in ips:
            ips.append(ip)
    return ips


def _configured_resolve_ips(project: Path) -> tuple[list[str], list[str]]:
    project = Path(project)
    local_ips = _ordered_resolve_ips(
        _read_resolve_values(_local_git_config_path(project)))
    global_values: list[str] = []
    for path in _global_git_config_paths():
        global_values.extend(_read_resolve_values(path))
    global_ips = _ordered_resolve_ips(global_values)
    return local_ips, [ip for ip in global_ips if ip not in local_ips]


def refresh_resolve_config(project: Path, working_ip: str) -> dict:
    """Refresh stale local/global resolve config after a working IP is found.

    Writes only when no git process is active and the scope's config lock is
    absent.  Returns fixed classifications and booleans only; never includes
    IPs, paths or git output.
    """
    ip = _valid_ipv4(working_ip)
    result = {
        "state": "skipped",
        "reason": "",
        "local_state": "unchanged",
        "global_state": "unchanged",
    }
    if not ip:
        result["reason"] = "invalid_ip"
        return result
    if _active_git_process():
        result["reason"] = "active_git_process"
        result["local_state"] = "skipped"
        result["global_state"] = "skipped"
        return result
    project = Path(project)
    local_path = _local_git_config_path(project)
    local_ips = _ordered_resolve_ips(_read_resolve_values(local_path))
    local_lock = local_path.with_name(local_path.name + ".lock")
    if local_ips == [ip]:
        local_state = "unchanged"
    elif local_lock.exists():
        local_state = "skipped_lock"
    else:
        local_state = ("updated" if _set_git_resolve(project, ip, "local")
                       else "failed")
    global_values: list[str] = []
    global_locked = False
    for path in _global_git_config_paths():
        global_values.extend(_read_resolve_values(path))
        if path.with_name(path.name + ".lock").exists():
            global_locked = True
    global_ips = _ordered_resolve_ips(global_values)
    if global_ips == [ip]:
        global_state = "unchanged"
    elif global_locked:
        global_state = "skipped_lock"
    else:
        global_state = ("updated" if _set_git_resolve(project, ip, "global")
                        else "failed")
    result["local_state"] = local_state
    result["global_state"] = global_state
    if "failed" in (local_state, global_state):
        result["state"] = "failed"
        result["reason"] = "update_failed"
    elif "updated" in (local_state, global_state):
        if "skipped_lock" in (local_state, global_state):
            result["state"] = "partial"
            result["reason"] = "config_lock"
        else:
            result["state"] = "updated"
    elif "skipped_lock" in (local_state, global_state):
        result["state"] = "skipped"
        result["reason"] = "config_lock"
    else:
        result["state"] = "noop"
    return result


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def atomic_write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def append_history(path: Path, row: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError:
        pass


def _local_git_config_path(project: Path) -> Path:
    dotgit = Path(project) / ".git"
    try:
        if dotgit.is_file():
            text = dotgit.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                gitdir = (dotgit.parent / text.split(":", 1)[1].strip()).resolve()
                return gitdir / "config"
        return dotgit / "config"
    except OSError:
        return dotgit / "config"


def _global_git_config_paths() -> list[Path]:
    home = Path(os.environ.get("HOME") or str(Path.home()))
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or str(home / ".config"))
    paths = [home / ".gitconfig"]
    xdg_path = xdg / "git" / "config"
    if xdg_path not in paths:
        paths.append(xdg_path)
    return paths


def _read_resolve_values(path: Path) -> list[str]:
    """Parse http.curloptResolve entries from a git config file read-only."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    values: list[str] = []
    section = ""
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            continue
        if section != "http" or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip().lower() != "curloptresolve":
            continue
        value = value.strip().strip('"')
        if value:
            values.append(value)
    return values


def _classify_resolve_values(values) -> tuple[int, bool, set[str]]:
    count = 0
    has_github = False
    ips: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        count += 1
        parts = value.strip().split(":")
        if len(parts) >= 3 and parts[0].lower() == "github.com":
            has_github = True
            ip = _valid_ipv4(parts[-1])
            if ip:
                ips.add(ip)
    return count, has_github, ips


def _is_git_process_name(name: str) -> bool:
    base = os.path.basename(str(name or "").strip())
    return base == "git" or base.startswith("git-")


def _active_git_process(proc_root: Path | None = None) -> bool:
    """Detect git and its helper processes (git-remote-*, git-upload-pack,...).

    ``comm`` is truncated to 15 characters by the kernel, so matching only
    ``git`` misses helpers such as ``git-remote-http``; check both ``comm``
    and the executable basename from ``cmdline``.
    """
    proc = Path(proc_root) if proc_root is not None else Path("/proc")
    try:
        entries = list(proc.iterdir())
    except OSError:
        return False
    own_pid = str(os.getpid())
    for entry in entries:
        if not entry.name.isdigit() or entry.name == own_pid:
            continue
        try:
            comm = (entry / "comm").read_text(
                encoding="utf-8", errors="replace").strip()
        except OSError:
            comm = ""
        if _is_git_process_name(comm):
            return True
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        argv0 = raw.split(b"\x00", 1)[0].decode(
            "utf-8", errors="replace").strip()
        if argv0 and _is_git_process_name(argv0):
            return True
    return False


def _age_seconds(path: Path, now: float) -> int | None:
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return None
    return int(max(0.0, float(now) - stamp))


def git_config_health(project: Path, state_dir: Path | None = None,
                      now: float | None = None,
                      active_git: bool | None = None) -> dict:
    """Read-only diagnostic for stale git config locks and resolve cache.

    Never deletes lock files, never rewrites git config, and never returns
    raw IP addresses, config values or non-github hostnames.
    """
    stamp_now = time.time() if now is None else float(now)
    project = Path(project)
    active = _active_git_process() if active_git is None else bool(active_git)
    global_paths = _global_git_config_paths()
    global_values: list[str] = []
    global_lock_paths: list[Path] = []
    for path in global_paths:
        global_values.extend(_read_resolve_values(path))
        lock = path.with_name(path.name + ".lock")
        if lock.exists():
            global_lock_paths.append(lock)
    local_path = _local_git_config_path(project)
    local_values = _read_resolve_values(local_path)
    local_lock = local_path.with_name(local_path.name + ".lock")
    local_lock_exists = local_lock.exists()

    global_entries, global_has_github, global_ips = (
        _classify_resolve_values(global_values))
    local_entries, local_has_github, local_ips = (
        _classify_resolve_values(local_values))

    edge_entries = 0
    edge_age = None
    matches: bool | None = None
    if state_dir is not None:
        cache = read_json(Path(state_dir) / EDGE_CACHE_NAME)
        cached_ips = _normalize_edge_ips(cache.get("ips"))
        edge_entries = len(cached_ips)
        try:
            cache_at = float(cache.get("at") or 0)
        except (TypeError, ValueError):
            cache_at = 0.0
        if cache_at > 0:
            edge_age = int(max(0.0, stamp_now - cache_at))
        configured_ips = global_ips | local_ips
        if configured_ips and cached_ips:
            matches = bool(configured_ips & set(cached_ips))

    lock_paths = list(global_lock_paths)
    if local_lock_exists:
        lock_paths.append(local_lock)
    ages = [age for age in (_age_seconds(lock, stamp_now)
                            for lock in lock_paths) if age is not None]
    min_stale_age = float(GIT_LOCK_CLEANUP_MIN_AGE_SECONDS)
    global_age = _age_seconds(global_lock_paths[0], stamp_now) if (
        global_lock_paths) else None
    local_age = _age_seconds(local_lock, stamp_now) if (
        local_lock_exists) else None
    # A lock past the cleanup age is stale regardless of a transient git
    # process.  Otherwise periodic deploy fetches flip the warning code
    # between active_* and stale_* and trigger dedupe churn.
    global_stale = bool(global_lock_paths) and (
        not active or (global_age is not None and global_age >= min_stale_age))
    local_stale = bool(local_lock_exists) and (
        not active or (local_age is not None and local_age >= min_stale_age))

    warnings: list[str] = []
    if global_lock_paths:
        warnings.append("stale_global_gitconfig_lock" if global_stale
                        else "active_global_gitconfig_lock")
    if local_lock_exists:
        warnings.append("stale_local_gitconfig_lock" if local_stale
                        else "active_local_gitconfig_lock")
    if (global_lock_paths or local_lock_exists) and (not active
            or global_stale or local_stale) and (global_entries or local_entries):
        warnings.append("resolve_update_blocked_by_lock")
    if global_entries and not global_has_github:
        warnings.append("global_resolve_unexpected_host")
    if local_entries and not local_has_github:
        warnings.append("local_resolve_unexpected_host")
    if matches is False:
        warnings.append("resolve_ip_not_in_edge_cache")

    return {
        "read_only": True,
        "global_lock": bool(global_lock_paths),
        "local_lock": bool(local_lock_exists),
        "lock_age_s": max(ages) if ages else None,
        "git_process_active": active,
        "global_entries": global_entries,
        "local_entries": local_entries,
        "global_has_github": global_has_github,
        "local_has_github": local_has_github,
        "matches_edge_cache": matches,
        "edge_cache_entries": edge_entries,
        "edge_cache_age_s": edge_age,
        "recommended_action": (
            "verify_no_git_process_then_remove_lock"
            if (not active and (global_lock_paths or local_lock_exists))
            else ""),
        "warnings": warnings,
    }


GIT_LOCK_CLEANUP_MIN_AGE_SECONDS = 600
# Conservative threshold for unattended cleanup during deploy checks.  A
# lock must survive far beyond any plausible live git invocation (24 hours)
# with no active git process before the timer removes it; younger locks are
# left untouched and reported as refused/lock_too_young.
GIT_LOCK_AUTO_CLEANUP_MIN_AGE_SECONDS = 86400


def _existing_git_lock_files(project: Path) -> list[Path]:
    locks: list[Path] = []
    for path in _global_git_config_paths():
        lock = path.with_name(path.name + ".lock")
        if lock.exists():
            locks.append(lock)
    local_lock = _local_git_config_path(project)
    local_lock = local_lock.with_name(local_lock.name + ".lock")
    if local_lock.exists():
        locks.append(local_lock)
    return locks


def cleanup_stale_git_locks(project: Path, state_dir: Path | None = None, *,
                            now: float | None = None,
                            active_git: bool | None = None,
                            min_age_s: float =
                            GIT_LOCK_CLEANUP_MIN_AGE_SECONDS,
                            confirm: bool = False) -> dict:
    """Explicit, opt-in removal of verified stale git config lock files.

    Never runs automatically and requires confirm=True. Refuses while any
    git process is active or any lock is younger than min_age_s. Only lock
    files are ever removed; git config files are never rewritten. Returns
    only fixed classifications/booleans, never paths, IPs or config values.
    """
    stamp_now = time.time() if now is None else float(now)
    report = git_config_health(
        project, state_dir, now=stamp_now, active_git=active_git)
    warnings_before = list(report.get("warnings") or [])
    result = {
        "action": "cleanup_stale_git_locks",
        "confirmed": bool(confirm),
        "state": "refused",
        "reason": "",
        "removed": 0,
        "min_age_s": int(max(0.0, float(min_age_s))),
        "warnings_before": warnings_before,
        "warnings_after": warnings_before,
        "matches_edge_cache": report.get("matches_edge_cache"),
    }
    if not confirm:
        result["reason"] = "confirmation_required"
        return result
    if report.get("git_process_active"):
        result["reason"] = "active_git_process"
        return result
    locks = _existing_git_lock_files(Path(project))
    if not locks:
        result["state"] = "noop"
        result["reason"] = "no_stale_lock"
        return result
    ages = [_age_seconds(lock, stamp_now) for lock in locks]
    if any(age is None for age in ages):
        result["reason"] = "lock_age_unknown"
        return result
    if any(float(age) < float(min_age_s) for age in ages):
        result["reason"] = "lock_too_young"
        return result
    removed = 0
    delete_failed = False
    for lock in locks:
        try:
            lock.unlink()
            removed += 1
        except FileNotFoundError:
            continue
        except OSError:
            delete_failed = True
    after = git_config_health(
        project, state_dir, now=stamp_now, active_git=False)
    result["removed"] = removed
    result["warnings_after"] = list(after.get("warnings") or [])
    result["matches_edge_cache"] = after.get("matches_edge_cache")
    if delete_failed:
        result["state"] = "failed"
        result["reason"] = "delete_failed"
    elif after.get("global_lock") or after.get("local_lock"):
        result["state"] = "failed"
        result["reason"] = "lock_still_present"
    elif any(code in result["warnings_after"] for code in (
            "stale_global_gitconfig_lock", "stale_local_gitconfig_lock",
            "resolve_update_blocked_by_lock")):
        result["state"] = "failed"
        result["reason"] = "config_still_blocked"
    else:
        result["state"] = "cleaned"
        result["reason"] = ""
    return result


def maintain_stale_git_locks(project: Path, state_dir: Path | None = None,
                             *, health: dict | None = None,
                             now: float | None = None) -> dict:
    """Bounded unattended cleanup for long-abandoned git config locks.

    Runs during deploy checks only when the read-only health report shows a
    stale lock, requires no active git process, and requires every lock to be
    at least GIT_LOCK_AUTO_CLEANUP_MIN_AGE_SECONDS old (24h).  Reuses the
    explicit cleanup safety gates and returns only fixed classifications and
    counts (never paths, IPs or config values).
    """
    stamp_now = time.time() if now is None else float(now)
    report = health if isinstance(health, dict) else git_config_health(
        project, state_dir, now=stamp_now)
    warnings = report.get("warnings")
    stale = (
        isinstance(warnings, list)
        and any(code in warnings for code in (
            "stale_global_gitconfig_lock",
            "stale_local_gitconfig_lock",
        ))
    )
    if not stale:
        return {
            "state": "noop",
            "reason": "no_stale_lock",
            "removed": 0,
            "min_age_s": int(GIT_LOCK_AUTO_CLEANUP_MIN_AGE_SECONDS),
        }
    if report.get("git_process_active"):
        return {
            "state": "refused",
            "reason": "active_git_process",
            "removed": 0,
            "min_age_s": int(GIT_LOCK_AUTO_CLEANUP_MIN_AGE_SECONDS),
        }
    cleaned = cleanup_stale_git_locks(
        project, state_dir, now=stamp_now,
        min_age_s=GIT_LOCK_AUTO_CLEANUP_MIN_AGE_SECONDS, confirm=True)
    return {
        "state": cleaned.get("state", "failed"),
        "reason": cleaned.get("reason", ""),
        "removed": int(cleaned.get("removed") or 0),
        "min_age_s": int(GIT_LOCK_AUTO_CLEANUP_MIN_AGE_SECONDS),
    }


def git(project: Path, args: list[str], *, timeout: float = GIT_TIMEOUT,
        config: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    cmd = ["git", "-C", str(project)]
    for item in config:
        cmd.extend(["-c", item])
    cmd.extend(args)
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    # Run in a dedicated process group so a timeout also reaps git's
    # helper children (git remote-https / git-remote-http / upload-pack)
    # instead of leaving orphan helpers behind.
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=env, start_new_session=True)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            stdout, stderr = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
            try:
                proc.kill()
            except OSError:
                pass
        raise subprocess.TimeoutExpired(
            cmd, timeout, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _github_ips() -> list[str]:
    raw = os.environ.get("QQ_BRIDGE_GITHUB_IPS", "").strip()
    if raw:
        return [part.strip() for part in raw.split(",") if part.strip()]
    return list(DEFAULT_GITHUB_IPS)


FETCH_EDGE_INT_KEYS = (
    "attempts", "failed_attempts", "configured_candidates",
    "api_requests", "api_objects",
)
FETCH_EDGE_BOOL_KEYS = (
    "fresh_discovery", "cache_preserved", "api_fallback_used",
)
FETCH_EDGE_FIXED_KEYS = {
    "resolve_refresh": (
        "", "updated", "partial", "noop", "skipped", "failed"),
    "resolve_refresh_reason": (
        "", "active_git_process", "config_lock", "update_failed",
        "invalid_ip"),
    "resolve_local": (
        "", "unchanged", "updated", "skipped_lock", "skipped", "failed"),
    "resolve_global": (
        "", "unchanged", "updated", "skipped_lock", "skipped", "failed"),
    "error_kind": (
        "", "missing_remote_ref", "timeout", "dns", "auth", "not_found",
        "tls", "network", "fetch_failed"),
    "fetch_source": ("", "git", "github_api"),
    "api_result": (
        "", "not_applicable", "ref_unchanged", "objects_fetched",
        "timeout", "network", "auth", "not_found", "http_error",
        "rate_limit", "invalid_json", "response_too_large",
        "object_mismatch", "tree_truncated", "too_many_commits",
        "blob_too_large", "not_fast_forward", "history_mismatch",
        "ref_update_failed", "git_write_failed", "failed"),
}


def _sanitize_fetch_diagnostics(diagnostics) -> dict:
    source = diagnostics if isinstance(diagnostics, dict) else {}
    cleaned: dict = {}
    for key in FETCH_EDGE_INT_KEYS:
        try:
            value = int(source.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        cleaned[key] = max(0, value)
    for key in FETCH_EDGE_BOOL_KEYS:
        cleaned[key] = bool(source.get(key))
    for key, allowed in FETCH_EDGE_FIXED_KEYS.items():
        value = source.get(key)
        cleaned[key] = value if isinstance(value, str) and value in allowed else ""
    return cleaned


def fetch_branch(project: Path, remote: str, branch: str,
                 timeout: float, state_dir: Path | None = None,
                 diagnostics: dict | None = None) -> tuple[bool, str]:
    refspec = f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"
    url_proc = git(project, ["remote", "get-url", remote], timeout=8)
    url = (url_proc.stdout or "").strip() if url_proc.returncode == 0 else ""
    errors: list[str] = []
    if not url.startswith("https://github.com/"):
        try:
            result = git(project, ["fetch", "--no-tags", remote, refspec],
                         timeout=timeout)
            if result.returncode == 0:
                if isinstance(diagnostics, dict):
                    diagnostics["fetch_source"] = "git"
                    diagnostics["error_kind"] = ""
                return True, ""
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            error = (detail[-1][:120] if detail else
                     f"rc_{result.returncode}")
            if isinstance(diagnostics, dict):
                diagnostics["error_kind"] = classify_fetch_error(error)
            return False, error
        except subprocess.TimeoutExpired:
            if isinstance(diagnostics, dict):
                diagnostics["error_kind"] = "timeout"
            return False, "timeout"

    diag = diagnostics if isinstance(diagnostics, dict) else {}
    raw_env = os.environ.get("QQ_BRIDGE_GITHUB_IPS", "").strip()
    env_ips = _normalize_edge_ips(
        [part.strip() for part in raw_env.split(",") if part.strip()])
    repo_path = _github_repo_path(url)
    local_ips, global_ips = _configured_resolve_ips(project)
    configured = local_ips + [ip for ip in global_ips if ip not in local_ips]
    diag["configured_candidates"] = len(configured)
    if env_ips:
        candidates = env_ips + [ip for ip in configured if ip not in env_ips]
    else:
        discovered = discover_github_ips(
            state_dir, repo_path=repo_path, write_cache=False)[:3]
        candidates = discovered + [ip for ip in configured
                                   if ip not in discovered]
    tried: set[str] = set()

    def attempt(ips: list[str]) -> tuple[bool, str, str]:
        nonlocal errors
        for ip in ips:
            if ip in tried:
                continue
            tried.add(ip)
            diag["attempts"] = int(diag.get("attempts") or 0) + 1
            per_timeout = min(max(float(timeout), 2.0), 5.0)
            try:
                result = git(
                    project, ["fetch", "--no-tags", remote, refspec],
                    timeout=per_timeout,
                    config=(f"http.curloptResolve=github.com:443:{ip}",))
            except subprocess.TimeoutExpired:
                errors.append(f"{ip}:timeout")
                diag["failed_attempts"] = int(
                    diag.get("failed_attempts") or 0) + 1
                continue
            if result.returncode == 0:
                refresh = refresh_resolve_config(project, ip)
                diag.update({
                    "resolve_refresh": refresh.get("state", ""),
                    "resolve_refresh_reason": refresh.get("reason", ""),
                    "resolve_local": refresh.get("local_state", ""),
                    "resolve_global": refresh.get("global_state", ""),
                    "error_kind": "",
                })
                _promote_edge_ip(state_dir, ip, tried)
                return True, ip, ""
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            errors.append(f"{ip}:" + (detail[-1][:80] if detail
                                      else f"rc_{result.returncode}"))
            diag["failed_attempts"] = int(
                diag.get("failed_attempts") or 0) + 1
        return False, "", ""

    ok, ip, _ = attempt(candidates)
    if ok:
        diag["fetch_source"] = "git"
        return True, ""
    if not env_ips:
        fresh = discover_github_ips(
            state_dir, force=True, repo_path=repo_path, write_cache=False)
        diag["fresh_discovery"] = True
        ok, ip, _ = attempt(fresh[:3])
        if ok:
            diag["fetch_source"] = "git"
            return True, ""
    if state_dir is not None:
        diag["cache_preserved"] = (
            Path(state_dir) / EDGE_CACHE_NAME).exists()
    kind = classify_fetch_error(errors[-1] if errors else "fetch_failed")
    diag["error_kind"] = kind
    return False, kind


def classify_fetch_error(error: str) -> str:
    """Map raw fetch failures to a small fixed, sanitized category.

    Raw git/transport messages can contain edge IPs, URLs or response
    fragments, so only fixed categories are persisted to state/history.
    """
    raw = (error or "").strip().lower()
    if raw == "missing_remote_ref":
        return "missing_remote_ref"
    if "timeout" in raw or "timed out" in raw:
        return "timeout"
    if "could not resolve" in raw or "resolve host" in raw or "name or service" in raw:
        return "dns"
    if "authentication" in raw or "permission denied" in raw or " 403" in raw:
        return "auth"
    if "not found" in raw or " 404" in raw:
        return "not_found"
    if "ssl" in raw or "certificate" in raw or "tls" in raw:
        return "tls"
    if "connect" in raw or "connection" in raw or "network" in raw or "unreachable" in raw:
        return "network"
    return "fetch_failed"


GITHUB_API_BASE = "https://api.github.com"
GITHUB_API_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
GITHUB_API_MAX_BLOB_BYTES = 10 * 1024 * 1024
GITHUB_API_MAX_TREE_ENTRIES = 5000
GITHUB_API_MAX_COMMITS = 50
GITHUB_API_MAX_TREE_DEPTH = 64
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


class _GitHubApiError(Exception):
    """Fixed, sanitized classification for safe API fallback failures."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


def _github_api_token() -> str:
    """Resolve a GitHub API token without ever logging or persisting it."""
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True,
            timeout=5, check=False)
    except Exception:
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def _github_api_get_json(url: str, token: str, timeout: float,
                         diagnostics, *,
                         max_bytes: int = GITHUB_API_MAX_RESPONSE_BYTES):
    diag = diagnostics if isinstance(diagnostics, dict) else {}
    diag["api_requests"] = int(diag.get("api_requests") or 0) + 1
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "qq-bridge-ops-autodeploy",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise _GitHubApiError("http_error")
            data = response.read(max_bytes + 1)
    except _GitHubApiError:
        raise
    except urllib.error.HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        remaining = None
        retry_after = None
        try:
            if exc.headers is not None:
                remaining = exc.headers.get("x-ratelimit-remaining")
                retry_after = exc.headers.get("retry-after")
        except Exception:
            pass
        try:
            exc.close()
        except Exception:
            pass
        if code == 429 or (code == 403 and (
                remaining == "0" or retry_after)):
            raise _GitHubApiError("rate_limit")
        if code in (401, 403):
            raise _GitHubApiError("auth")
        if code == 404:
            raise _GitHubApiError("not_found")
        raise _GitHubApiError("http_error")
    except (socket.timeout, TimeoutError):
        raise _GitHubApiError("timeout")
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if (isinstance(reason, (socket.timeout, TimeoutError))
                or "timed out" in str(reason).lower()
                or "timeout" in str(reason).lower()):
            raise _GitHubApiError("timeout")
        raise _GitHubApiError("network")
    except Exception:
        raise _GitHubApiError("network")
    if len(data) > max_bytes:
        raise _GitHubApiError("response_too_large")
    try:
        return json.loads(data.decode("utf-8"))
    except Exception:
        raise _GitHubApiError("invalid_json")


def _is_sha40(value) -> bool:
    return isinstance(value, str) and bool(_SHA40_RE.match(value))


def _local_git_objects(project: Path) -> dict[str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(project), "cat-file", "--batch-all-objects",
             "--batch-check=%(objectname) %(objecttype)"],
            capture_output=True, text=True, timeout=GIT_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise _GitHubApiError("timeout")
    except OSError:
        raise _GitHubApiError("git_write_failed")
    if proc.returncode != 0:
        raise _GitHubApiError("git_write_failed")
    objects: dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if (len(parts) == 2 and _is_sha40(parts[0])
                and parts[1] in ("blob", "tree", "commit", "tag")):
            objects[parts[0]] = parts[1]
    return objects


def _write_git_object(project: Path, kind: str, data: bytes,
                      expected: str, objects: dict[str, str],
                      diagnostics=None) -> None:
    if not _is_sha40(expected):
        raise _GitHubApiError("object_mismatch")
    computed = hashlib.sha1(
        f"{kind} {len(data)}\0".encode("ascii") + data).hexdigest()
    if computed != expected:
        raise _GitHubApiError("object_mismatch")
    try:
        proc = subprocess.run(
            ["git", "-C", str(project), "hash-object", "-t", kind, "-w",
             "--stdin"],
            input=data, capture_output=True, timeout=GIT_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise _GitHubApiError("timeout")
    except OSError:
        raise _GitHubApiError("git_write_failed")
    if proc.returncode != 0:
        raise _GitHubApiError("git_write_failed")
    written = (proc.stdout or b"").strip().decode("ascii", "ignore")
    if written != expected:
        raise _GitHubApiError("object_mismatch")
    objects[expected] = kind
    if isinstance(diagnostics, dict):
        diagnostics["api_objects"] = int(
            diagnostics.get("api_objects") or 0) + 1


def _api_commit_from_signed_payload(payload: str, signature: str) -> bytes:
    if not payload or not signature:
        raise _GitHubApiError("object_mismatch")
    if "\x00" in payload or "\x00" in signature:
        raise _GitHubApiError("object_mismatch")
    payload_bytes = payload.encode("utf-8")
    head, sep, message = payload_bytes.partition(b"\n\n")
    if not sep or not head:
        raise _GitHubApiError("object_mismatch")
    sig = signature.replace("\r\n", "\n")
    gpgsig = ("gpgsig " + sig.replace("\n", "\n ")).encode("utf-8")
    return head + b"\n" + gpgsig + b"\n\n" + message


def _api_identity_line(role: str, identity) -> bytes:
    if not isinstance(identity, dict):
        raise _GitHubApiError("invalid_json")
    name = identity.get("name")
    email = identity.get("email")
    date = identity.get("date")
    if not all(isinstance(value, str) for value in (name, email, date)):
        raise _GitHubApiError("invalid_json")
    if not name.strip() or not email.strip():
        raise _GitHubApiError("invalid_json")
    for value in (name, email):
        if any(ch in value for ch in ("\n", "\r", "\0", "<", ">")):
            raise _GitHubApiError("object_mismatch")
    raw_date = date.strip()
    if raw_date.endswith("Z"):
        raw_date = raw_date[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(raw_date)
    except ValueError:
        raise _GitHubApiError("invalid_json")
    offset = parsed.utcoffset()
    if parsed.tzinfo is None or offset is None:
        raise _GitHubApiError("invalid_json")
    offset_seconds = int(offset.total_seconds())
    if offset_seconds % 60 != 0:
        raise _GitHubApiError("object_mismatch")
    minutes = abs(offset_seconds) // 60
    hours, mins = divmod(minutes, 60)
    sign = "-" if offset_seconds < 0 else "+"
    tz = f"{sign}{hours:02d}{mins:02d}"
    stamp = int(parsed.timestamp())
    return (f"{role} {name} <{email}> {stamp} {tz}\n").encode("utf-8")


def _api_commit_from_fields(tree_sha: str, parent_shas: list[str],
                            payload: dict) -> bytes:
    message = payload.get("message")
    if not isinstance(message, str) or "\x00" in message:
        raise _GitHubApiError("invalid_json")
    lines = [f"tree {tree_sha}\n".encode("ascii")]
    for parent in parent_shas:
        lines.append(f"parent {parent}\n".encode("ascii"))
    lines.append(_api_identity_line("author", payload.get("author")))
    lines.append(_api_identity_line("committer", payload.get("committer")))
    lines.append(b"\n")
    lines.append(message.encode("utf-8"))
    return b"".join(lines)


def _parse_commit_headers(raw: bytes) -> dict:
    head, sep, _ = raw.partition(b"\n\n")
    if not sep:
        raise _GitHubApiError("object_mismatch")
    tree = ""
    parents: list[str] = []
    for line in head.split(b"\n"):
        if line.startswith(b" "):
            continue
        if line.startswith(b"tree "):
            value = line[5:].decode("ascii", "ignore")
            if tree or not _is_sha40(value):
                raise _GitHubApiError("object_mismatch")
            tree = value
        elif line.startswith(b"parent "):
            value = line[7:].decode("ascii", "ignore")
            if not _is_sha40(value):
                raise _GitHubApiError("object_mismatch")
            parents.append(value)
    if not tree:
        raise _GitHubApiError("object_mismatch")
    return {"tree": tree, "parents": parents}


def _fetch_api_commit(repo: str, sha: str, token: str, timeout: float,
                      diagnostics) -> dict:
    payload = _github_api_get_json(
        f"{GITHUB_API_BASE}/repos/{repo}/git/commits/{sha}",
        token, timeout, diagnostics)
    if not isinstance(payload, dict) or payload.get("sha") != sha:
        raise _GitHubApiError("object_mismatch")
    tree = payload.get("tree")
    tree_sha = tree.get("sha") if isinstance(tree, dict) else None
    if not _is_sha40(tree_sha):
        raise _GitHubApiError("invalid_json")
    parents_raw = payload.get("parents")
    if not isinstance(parents_raw, list):
        raise _GitHubApiError("invalid_json")
    parent_shas: list[str] = []
    for entry in parents_raw:
        parent_sha = entry.get("sha") if isinstance(entry, dict) else None
        if not _is_sha40(parent_sha):
            raise _GitHubApiError("invalid_json")
        parent_shas.append(parent_sha)
    if len(parent_shas) != len(set(parent_shas)):
        raise _GitHubApiError("object_mismatch")
    raw = None
    verification = payload.get("verification")
    if isinstance(verification, dict):
        signed_payload = verification.get("payload")
        signature = verification.get("signature")
        if (isinstance(signed_payload, str) and signed_payload
                and isinstance(signature, str) and signature):
            raw = _api_commit_from_signed_payload(signed_payload, signature)
    if raw is None:
        raw = _api_commit_from_fields(tree_sha, parent_shas, payload)
    parsed = _parse_commit_headers(raw)
    if parsed["tree"] != tree_sha or parsed["parents"] != parent_shas:
        raise _GitHubApiError("object_mismatch")
    if hashlib.sha1(
            f"commit {len(raw)}\0".encode("ascii") + raw).hexdigest() != sha:
        raise _GitHubApiError("object_mismatch")
    return {
        "sha": sha,
        "tree": tree_sha,
        "parents": parent_shas,
        "raw": raw,
    }


def _ensure_api_blob(project: Path, repo: str, sha: str, token: str,
                     timeout: float, diagnostics,
                     objects: dict[str, str]) -> None:
    if objects.get(sha) == "blob":
        return
    payload = _github_api_get_json(
        f"{GITHUB_API_BASE}/repos/{repo}/git/blobs/{sha}",
        token, timeout, diagnostics)
    if not isinstance(payload, dict) or payload.get("sha") != sha:
        raise _GitHubApiError("object_mismatch")
    if payload.get("encoding") != "base64":
        raise _GitHubApiError("object_mismatch")
    content = payload.get("content")
    if not isinstance(content, str):
        raise _GitHubApiError("invalid_json")
    try:
        raw = base64.b64decode("".join(content.split()), validate=True)
    except (binascii.Error, ValueError):
        raise _GitHubApiError("object_mismatch")
    if len(raw) > GITHUB_API_MAX_BLOB_BYTES:
        raise _GitHubApiError("blob_too_large")
    declared = payload.get("size")
    if declared is not None and (
            not isinstance(declared, int) or isinstance(declared, bool)
            or declared != len(raw)):
        raise _GitHubApiError("object_mismatch")
    _write_git_object(project, "blob", raw, sha, objects, diagnostics)


def _ensure_api_tree(project: Path, repo: str, sha: str, token: str,
                     timeout: float, diagnostics,
                     objects: dict[str, str], depth: int = 0) -> None:
    if objects.get(sha) == "tree":
        return
    if depth > GITHUB_API_MAX_TREE_DEPTH:
        raise _GitHubApiError("tree_truncated")
    payload = _github_api_get_json(
        f"{GITHUB_API_BASE}/repos/{repo}/git/trees/{sha}",
        token, timeout, diagnostics)
    if not isinstance(payload, dict) or payload.get("sha") != sha:
        raise _GitHubApiError("object_mismatch")
    if payload.get("truncated") is not False:
        raise _GitHubApiError("tree_truncated")
    entries = payload.get("tree")
    if not isinstance(entries, list):
        raise _GitHubApiError("invalid_json")
    if len(entries) > GITHUB_API_MAX_TREE_ENTRIES:
        raise _GitHubApiError("tree_truncated")
    normalized = []
    seen_names: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise _GitHubApiError("invalid_json")
        name = entry.get("path")
        mode = entry.get("mode")
        kind = entry.get("type")
        obj_sha = entry.get("sha")
        if not isinstance(name, str) or not name:
            raise _GitHubApiError("object_mismatch")
        if (name in (".", "..") or "/" in name
                or any(ch in name for ch in ("\n", "\r", "\0"))):
            raise _GitHubApiError("object_mismatch")
        if name in seen_names:
            raise _GitHubApiError("object_mismatch")
        seen_names.add(name)
        if not isinstance(mode, str) or not _is_sha40(obj_sha):
            raise _GitHubApiError("object_mismatch")
        if kind == "tree":
            if mode not in ("040000", "40000"):
                raise _GitHubApiError("object_mismatch")
            normalized_mode = "40000"
            _ensure_api_tree(project, repo, obj_sha, token, timeout,
                             diagnostics, objects, depth + 1)
        elif kind == "blob":
            if mode not in ("100644", "100755", "120000"):
                raise _GitHubApiError("object_mismatch")
            normalized_mode = mode
            _ensure_api_blob(project, repo, obj_sha, token, timeout,
                             diagnostics, objects)
        elif kind == "commit":
            if mode != "160000":
                raise _GitHubApiError("object_mismatch")
            normalized_mode = mode
        else:
            raise _GitHubApiError("object_mismatch")
        normalized.append((normalized_mode, kind, obj_sha, name))

    def sort_key(item):
        mode, _kind, _obj_sha, name = item
        suffix = b"/" if mode == "40000" else b""
        return name.encode("utf-8") + suffix

    normalized.sort(key=sort_key)
    raw = bytearray()
    for mode, _kind, obj_sha, name in normalized:
        raw.extend(f"{mode} ".encode("ascii"))
        raw.extend(name.encode("utf-8"))
        raw.extend(b"\x00")
        raw.extend(bytes.fromhex(obj_sha))
    _write_git_object(project, "tree", bytes(raw), sha, objects, diagnostics)


def fetch_via_github_api(project: Path, remote: str, branch: str, *,
                         timeout: float = 8.0,
                         diagnostics: dict | None = None) -> tuple[bool, str]:
    """Read-only GitHub Git Data API fallback for github.com fetch outages.

    Reconstructs missing commits/trees/blobs from api.github.com, verifies
    every object hash and fast-forward ancestry, then advances only the
    remote-tracking ref. Never touches the worktree or deployed HEAD.
    """
    project = Path(project)
    diag = diagnostics if isinstance(diagnostics, dict) else {}
    try:
        try:
            url_proc = git(project, ["remote", "get-url", remote], timeout=8)
        except subprocess.TimeoutExpired:
            raise _GitHubApiError("not_applicable")
        url = (url_proc.stdout or "").strip() if url_proc.returncode == 0 else ""
        repo = _github_repo_path(url)
        if not url.startswith("https://github.com/") or not repo:
            raise _GitHubApiError("not_applicable")
        diag["api_fallback_used"] = True
        token = _github_api_token()
        if not token:
            raise _GitHubApiError("auth")
        request_timeout = max(2.0, min(float(timeout), 8.0))
        remote_ref = f"refs/remotes/{remote}/{branch}"

        ref_data = _github_api_get_json(
            f"{GITHUB_API_BASE}/repos/{repo}/git/ref/heads/"
            f"{urllib.parse.quote(branch, safe='')}",
            token, request_timeout, diag)
        if not isinstance(ref_data, dict):
            raise _GitHubApiError("invalid_json")
        target = ""
        obj = ref_data.get("object")
        if isinstance(obj, dict):
            if obj.get("type") in (None, "commit"):
                target = obj.get("sha") if isinstance(obj.get("sha"), str) else ""
        if not target:
            top_sha = ref_data.get("sha")
            target = top_sha if isinstance(top_sha, str) else ""
        if not _is_sha40(target):
            raise _GitHubApiError("invalid_json")

        objects = _local_git_objects(project)
        head = rev_parse(project, "HEAD")
        local_ref = rev_parse(project, remote_ref)
        base = head or local_ref
        if not base or not _is_sha40(base):
            raise _GitHubApiError("not_fast_forward")

        def sync_ref(result_kind: str) -> tuple[bool, str]:
            try:
                updated = git(project, ["update-ref", remote_ref, target],
                              timeout=10)
            except subprocess.TimeoutExpired:
                raise _GitHubApiError("ref_update_failed")
            if (updated.returncode != 0
                    or rev_parse(project, remote_ref) != target):
                raise _GitHubApiError("ref_update_failed")
            diag["fetch_source"] = "github_api"
            diag["api_result"] = result_kind
            diag["error_kind"] = ""
            return True, ""

        if target == base and objects.get(target) == "commit":
            return sync_ref("ref_unchanged")

        compare = _github_api_get_json(
            f"{GITHUB_API_BASE}/repos/{repo}/compare/{base}...{target}",
            token, request_timeout, diag)
        if not isinstance(compare, dict):
            raise _GitHubApiError("invalid_json")
        status = compare.get("status")
        if status == "identical":
            if target != base or objects.get(target) != "commit":
                raise _GitHubApiError("history_mismatch")
            return sync_ref("ref_unchanged")
        if status != "ahead":
            raise _GitHubApiError("not_fast_forward")
        base_commit = compare.get("base_commit")
        merge_base = compare.get("merge_base_commit")
        if (not isinstance(base_commit, dict)
                or base_commit.get("sha") != base):
            raise _GitHubApiError("history_mismatch")
        if (not isinstance(merge_base, dict)
                or merge_base.get("sha") != base):
            raise _GitHubApiError("not_fast_forward")
        total = compare.get("total_commits")
        commits = compare.get("commits")
        if (not isinstance(total, int) or isinstance(total, bool)
                or total < 0 or not isinstance(commits, list)):
            raise _GitHubApiError("invalid_json")
        if total > GITHUB_API_MAX_COMMITS or len(commits) > GITHUB_API_MAX_COMMITS:
            raise _GitHubApiError("too_many_commits")
        if len(commits) != total:
            raise _GitHubApiError("history_mismatch")
        for item in commits:
            if not isinstance(item, dict) or not _is_sha40(item.get("sha")):
                raise _GitHubApiError("invalid_json")

        needed: list[dict] = []
        seen: set[str] = set()
        pending = [target]
        while pending:
            sha = pending.pop()
            if objects.get(sha) == "commit":
                continue
            if sha in seen:
                continue
            if len(seen) >= GITHUB_API_MAX_COMMITS or len(seen) >= total:
                raise _GitHubApiError("too_many_commits")
            seen.add(sha)
            detail = _fetch_api_commit(repo, sha, token, request_timeout, diag)
            needed.append(detail)
            for parent in detail["parents"]:
                if objects.get(parent) != "commit" and parent not in seen:
                    pending.append(parent)

        for detail in needed:
            _ensure_api_tree(project, repo, detail["tree"], token,
                             request_timeout, diag, objects)
        for detail in needed:
            _write_git_object(project, "commit", detail["raw"], detail["sha"],
                              objects, diag)
        for detail in needed:
            for parent in detail["parents"]:
                if objects.get(parent) != "commit":
                    raise _GitHubApiError("history_mismatch")
        try:
            ancestor = git(
                project, ["merge-base", "--is-ancestor", base, target],
                timeout=20)
        except subprocess.TimeoutExpired:
            raise _GitHubApiError("timeout")
        if ancestor.returncode != 0:
            raise _GitHubApiError("history_mismatch")
        return sync_ref("objects_fetched")
    except _GitHubApiError as exc:
        kind = exc.kind
        if kind not in FETCH_EDGE_FIXED_KEYS["api_result"]:
            kind = "failed"
        diag["api_result"] = kind
        diag["fetch_source"] = ""
        return False, kind
    except Exception:
        diag["api_result"] = "failed"
        diag["fetch_source"] = ""
        return False, "failed"


def _record_fetch_success(state: dict, now: float) -> None:
    alert = state.get("fetch_alert")
    alert = dict(alert) if isinstance(alert, dict) else {}
    previous = int(state.get("consecutive_fetch_failures") or 0)
    state["consecutive_fetch_failures"] = 0
    state["last_success_check_at"] = now
    if previous > 0:
        alert.update({
            "state": "recovered",
            "failures": 0,
            "threshold": FETCH_ALERT_THRESHOLD,
            "recovered_at": now,
            "recovered_from": previous,
        })
        state["last_fetch_recovery_at"] = now
    elif alert.get("state") != "recovered":
        alert = {
            "state": "ok",
            "failures": 0,
            "threshold": FETCH_ALERT_THRESHOLD,
            "error_kind": "",
            "alerted_at": None,
            "recovered_at": alert.get("recovered_at"),
        }
    state["fetch_alert"] = alert


def _record_fetch_failure(state: dict, kind: str, now: float) -> dict:
    previous = int(state.get("consecutive_fetch_failures") or 0)
    failures = previous + 1
    alert = state.get("fetch_alert")
    alert = dict(alert) if isinstance(alert, dict) else {}
    if alert.get("state") not in ("watching", "alerted"):
        alert = {
            "state": "watching",
            "since": now,
            "threshold": FETCH_ALERT_THRESHOLD,
            "error_kind": kind,
            "alerted_at": None,
            "recovered_at": alert.get("recovered_at"),
        }
    alert["failures"] = failures
    alert["error_kind"] = kind
    if failures >= FETCH_ALERT_THRESHOLD and alert.get("state") != "alerted":
        alert["state"] = "alerted"
        alert["alerted_at"] = now
    state["consecutive_fetch_failures"] = failures
    state["fetch_alert"] = alert
    return alert


def _ops_digest(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(files[name]).digest())
    return digest.hexdigest()[:16]


def _read_ops_sources(source_dir: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for name in OPS_SYNC_FILES:
        data = (source_dir / name).read_bytes()
        if not data:
            raise ValueError("empty_source")
        if name.endswith(".py"):
            compile(data, name, "exec")
        files[name] = data
    return files


def _inspect_installed_ops(install_dir: Path) -> dict[str, dict]:
    """Inspect installed ops copies without following symlinks."""
    entries: dict[str, dict] = {}
    for name in OPS_SYNC_FILES:
        path = install_dir / name
        entry = {
            "exists": False,
            "regular": False,
            "mode_ok": False,
            "data": None,
        }
        try:
            info = path.lstat()
        except FileNotFoundError:
            entries[name] = entry
            continue
        entry["exists"] = True
        entry["regular"] = stat.S_ISREG(info.st_mode)
        if entry["regular"]:
            entry["mode_ok"] = stat.S_IMODE(info.st_mode) == OPS_FILE_MODE
            entry["data"] = path.read_bytes()
        entries[name] = entry
    return entries


def _read_installed_ops(install_dir: Path) -> dict[str, bytes]:
    entries = _inspect_installed_ops(install_dir)
    return {name: entry["data"] for name, entry in entries.items()
            if entry["regular"] and entry["data"] is not None}


def verify_ops_install(project: Path,
                       install_dir: Path | None = None) -> dict:
    """Read-only consistency check of the installed ops runtime copies."""
    install = (Path(install_dir) if install_dir is not None
               else DEFAULT_OPS_INSTALL_DIR)
    result = {
        "verified": False,
        "files": len(OPS_SYNC_FILES),
        "regular": 0,
        "executable": 0,
        "content_match": 0,
        "source_digest": "",
        "installed_digest": "",
        "error": "",
    }
    try:
        source = _read_ops_sources(Path(project) / "ops")
    except FileNotFoundError:
        result["error"] = "source_missing"
        return result
    except SyntaxError:
        result["error"] = "compile_failed"
        return result
    except ValueError:
        result["error"] = "empty_source"
        return result
    except OSError:
        result["error"] = "read_failed"
        return result
    result["source_digest"] = _ops_digest(source)
    try:
        entries = _inspect_installed_ops(install)
    except OSError:
        result["error"] = "read_failed"
        return result
    regular = [name for name in OPS_SYNC_FILES if entries[name]["regular"]]
    executable = [name for name in regular if entries[name]["mode_ok"]]
    matched = [name for name in regular
               if entries[name]["data"] == source[name]]
    result["regular"] = len(regular)
    result["executable"] = len(executable)
    result["content_match"] = len(matched)
    result["installed_digest"] = _ops_digest(
        {name: entries[name]["data"] for name in regular})
    missing = [name for name in OPS_SYNC_FILES
               if not entries[name]["exists"]]
    if missing:
        result["error"] = "missing_file"
    elif len(regular) != len(OPS_SYNC_FILES):
        result["error"] = "non_regular_file"
    elif len(executable) != len(OPS_SYNC_FILES):
        result["error"] = "mode_mismatch"
    elif len(matched) != len(OPS_SYNC_FILES):
        result["error"] = "content_mismatch"
    else:
        result["verified"] = True
    return result


def sync_ops_runtime(project: Path, install_dir: Path | None = None,
                     now: float | None = None) -> dict:
    """Mirror the deployed repo's ``ops/*.py`` into the systemd install dir.

    The timer units execute copies under ``~/.local/lib/qq-bridge-ops`` so a
    production fast-forward alone leaves them stale.  This copies validated
    regular files atomically with mode 0755, verifies bytes and permissions,
    rolls back on failure, and records only fixed states/digests (never file
    contents or paths).
    """
    stamp_now = time.time() if now is None else float(now)
    install = (Path(install_dir) if install_dir is not None
               else DEFAULT_OPS_INSTALL_DIR)
    result = {
        "state": "failed",
        "at": stamp_now,
        "files": len(OPS_SYNC_FILES),
        "changed": 0,
        "drift_detected": False,
        "verified": False,
        "mode_ok": False,
        "source_digest": "",
        "installed_digest": "",
        "error": "",
    }
    try:
        source_dir = Path(project) / "ops"
        try:
            source = _read_ops_sources(source_dir)
        except FileNotFoundError:
            result.update(state="missing_source", error="source_missing")
            return result
        except SyntaxError:
            result.update(state="failed", error="compile_failed")
            return result
        except ValueError:
            result.update(state="failed", error="empty_source")
            return result
        except OSError:
            result.update(state="failed", error="read_failed")
            return result
        source_digest = _ops_digest(source)
        result["source_digest"] = source_digest
        try:
            entries = _inspect_installed_ops(install)
        except OSError:
            result.update(state="failed", error="read_failed")
            return result
        installed = {name: entries[name]["data"]
                     for name in OPS_SYNC_FILES
                     if entries[name]["regular"]}
        changed = [
            name for name in OPS_SYNC_FILES
            if (not entries[name]["regular"]
                or not entries[name]["mode_ok"]
                or entries[name]["data"] != source[name])
        ]
        result["drift_detected"] = bool(changed)
        if not changed:
            result.update(state="synced", installed_digest=source_digest,
                          verified=True, mode_ok=True)
            return result
        try:
            install.mkdir(parents=True, exist_ok=True, mode=0o755)
        except OSError:
            result.update(state="failed", error="install_dir_failed")
            return result
        backups = {name: installed.get(name) for name in OPS_SYNC_FILES}
        try:
            for name in changed:
                target = install / name
                tmp = install / f".{name}.{os.getpid()}.tmp"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                             OPS_FILE_MODE)
                os.fchmod(fd, OPS_FILE_MODE)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(source[name])
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, target)
            after = _inspect_installed_ops(install)
            if any(not after[name]["regular"]
                   or not after[name]["mode_ok"]
                   or after[name]["data"] != source[name]
                   for name in OPS_SYNC_FILES):
                raise OSError("verify_failed")
            result.update(state="updated", changed=len(changed),
                          installed_digest=source_digest,
                          verified=True, mode_ok=True)
            return result
        except OSError as exc:
            error_kind = ("verify_failed" if str(exc) == "verify_failed"
                          else "write_failed")
            for name in OPS_SYNC_FILES:
                for suffix in (".tmp", ".rollback"):
                    stale = install / f".{name}.{os.getpid()}{suffix}"
                    try:
                        stale.unlink()
                    except OSError:
                        pass
            rollback_ok = True
            for name in OPS_SYNC_FILES:
                target = install / name
                previous = backups.get(name)
                try:
                    if previous is None:
                        try:
                            target.unlink()
                        except FileNotFoundError:
                            pass
                    else:
                        tmp = install / f".{name}.{os.getpid()}.rollback"
                        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                                     OPS_FILE_MODE)
                        os.fchmod(fd, OPS_FILE_MODE)
                        with os.fdopen(fd, "wb") as handle:
                            handle.write(previous)
                        os.replace(tmp, target)
                except OSError:
                    rollback_ok = False
            result.update(state="rolled_back" if rollback_ok else "failed",
                          error=error_kind)
            if rollback_ok:
                result["installed_digest"] = _ops_digest(
                    {name: data for name, data in backups.items()
                     if data is not None})
            return result
    except Exception:
        result.update(state="failed", error="sync_failed")
        return result


def sync_ops_only(project: Path, state_dir: Path,
                  ops_install_dir: Path | None = None) -> dict:
    """Bootstrap/verify the ops install copy without touching the service."""
    project = Path(project)
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_path = state_dir / "deploy_state.json"
    lock_path = state_dir / "deploy.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "busy", "changed": 0,
                    "files": len(OPS_SYNC_FILES),
                    "drift_detected": False, "verified": False,
                    "mode_ok": False, "error": "locked"}
        state = read_json(state_path)
        now = time.time()
        result = sync_ops_runtime(project, ops_install_dir, now=now)
        state["ops_sync"] = result
        state["updated_at"] = now
        atomic_write(state_path, state)
        return result


def bootstrap_ops_only(project: Path, state_dir: Path,
                       ops_install_dir: Path | None = None) -> dict:
    """One-shot ops runtime bootstrap/repair with read-back verification.

    Holds the deploy lock, never fetches/merges business code and never
    restarts the service.  Repeated runs are idempotent; only fixed states,
    counts, booleans and digests are stored or returned.
    """
    project = Path(project)
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_path = state_dir / "deploy_state.json"
    lock_path = state_dir / "deploy.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {
                "state": "busy", "changed": 0,
                "files": len(OPS_SYNC_FILES),
                "drift_detected": False, "verified": False,
                "mode_ok": False, "regular": 0, "executable": 0,
                "content_match": 0, "source_digest": "",
                "installed_digest": "", "error": "locked",
            }
        state = read_json(state_path)
        now = time.time()
        sync_result = sync_ops_runtime(
            project, ops_install_dir, now=now)
        verify = verify_ops_install(project, ops_install_dir)
        if (sync_result.get("state") in ("synced", "updated")
                and not verify.get("verified")):
            sync_result["state"] = "failed"
            sync_result["error"] = "verify_failed"
            sync_result["verified"] = False
        sync_result["verified"] = bool(
            verify.get("verified")
            and sync_result.get("state") in ("synced", "updated"))
        sync_result["mode_ok"] = bool(
            verify.get("regular") == len(OPS_SYNC_FILES)
            and verify.get("executable") == len(OPS_SYNC_FILES))
        if not sync_result["verified"] and not sync_result.get("error"):
            sync_result["error"] = verify.get("error") or "verify_failed"
        state["ops_sync"] = sync_result
        state["ops_bootstrap"] = {
            "at": now,
            "state": sync_result.get("state"),
            "changed": sync_result.get("changed", 0),
            "files": sync_result.get("files", len(OPS_SYNC_FILES)),
            "drift_detected": bool(sync_result.get("drift_detected")),
            "verified": sync_result["verified"],
            "mode_ok": sync_result["mode_ok"],
            "regular": verify.get("regular", 0),
            "executable": verify.get("executable", 0),
            "content_match": verify.get("content_match", 0),
            "source_digest": verify.get("source_digest", ""),
            "installed_digest": verify.get("installed_digest", ""),
            "error": sync_result.get("error", ""),
        }
        state["updated_at"] = now
        atomic_write(state_path, state)
        return {
            "state": sync_result.get("state"),
            "changed": sync_result.get("changed", 0),
            "files": sync_result.get("files", len(OPS_SYNC_FILES)),
            "drift_detected": bool(sync_result.get("drift_detected")),
            "verified": sync_result["verified"],
            "mode_ok": sync_result["mode_ok"],
            "regular": verify.get("regular", 0),
            "executable": verify.get("executable", 0),
            "content_match": verify.get("content_match", 0),
            "source_digest": verify.get("source_digest", ""),
            "installed_digest": verify.get("installed_digest", ""),
            "error": sync_result.get("error", ""),
        }


def rev_parse(project: Path, rev: str) -> str | None:
    try:
        result = git(project, ["rev-parse", "--verify", rev], timeout=8)
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    sha = (result.stdout or "").strip()
    return sha if sha else None


class LiveOps:
    """Real systemd restart + heartbeat/gateway/HTTP verification."""

    def __init__(self, project: Path, *, wait_seconds: float = DEFAULT_WAIT_SECONDS,
                 poll_seconds: float = DEFAULT_POLL_SECONDS,
                 health_url: str = DEFAULT_HEALTH_URL) -> None:
        self.project = Path(project)
        self.wait_seconds = float(wait_seconds)
        self.poll_seconds = float(poll_seconds)
        self.health_url = health_url
        self._restart_started: float | None = None
        self.last_detail = ""

    def restart(self, project: Path) -> None:
        self._restart_started = time.time()
        result = subprocess.run(
            ["sudo", "-n", "systemctl", "restart", "qq-bridge.service"],
            capture_output=True, text=True, timeout=40, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"systemctl_restart_rc_{result.returncode}")

    def health_ok(self, project: Path) -> bool:
        project = Path(project)
        deadline = time.monotonic() + self.wait_seconds
        since = self._restart_started
        detail = "timeout"
        while time.monotonic() < deadline:
            try:
                active = subprocess.run(
                    ["systemctl", "is-active", "--quiet", "qq-bridge.service"],
                    timeout=5, check=False)
                pid_proc = subprocess.run(
                    ["systemctl", "show", "qq-bridge.service",
                     "-p", "MainPID", "--value"],
                    capture_output=True, text=True, timeout=5, check=False)
                main_pid = int((pid_proc.stdout or "0").strip() or 0)
                heartbeat = read_json(project / "state" / "heartbeat.json")
                hb_ts = float(heartbeat.get("ts") or 0)
                hb_pid = int(heartbeat.get("pid") or 0)
                freshness_ok = (
                    hb_ts >= since - 2 if since is not None
                    else hb_ts >= time.time() - 300)
                if (active.returncode != 0 or main_pid <= 0
                        or hb_pid != main_pid
                        or not freshness_ok
                        or heartbeat.get("gateway_ready") is not True):
                    time.sleep(self.poll_seconds)
                    continue
                with urllib.request.urlopen(self.health_url, timeout=3) as response:
                    status = response.status
                    body = response.read(128).decode("utf-8", "replace")
                if status == 200 and "qq-bridge alive" in body:
                    self.last_detail = "healthy"
                    return True
                detail = f"http_{status}"
            except Exception as exc:
                detail = type(exc).__name__
            time.sleep(self.poll_seconds)
        self.last_detail = detail
        return False


class FakeNoopOps:
    """Used by --dry-run / tests that do not touch systemd."""

    def restart(self, project: Path) -> None:
        return None

    def health_ok(self, project: Path) -> bool:
        return True


def deploy_once(project: Path, *, remote: str = DEFAULT_REMOTE,
                branch: str = DEFAULT_BRANCH, state_dir: Path | None = None,
                ops=None, fetch_timeout: float = 8.0,
                poll_seconds: float = 0.05, wait_seconds: float = 1.0,
                now_fn=time.time, ops_install_dir: Path | None = None) -> dict:
    project = Path(project)
    state_dir = Path(state_dir) if state_dir is not None else DEFAULT_STATE_DIR
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_path = state_dir / "deploy_state.json"
    history_path = state_dir / "deploy_history.jsonl"
    lock_path = state_dir / "deploy.lock"
    ops = ops if ops is not None else LiveOps(
        project, wait_seconds=wait_seconds or DEFAULT_WAIT_SECONDS,
        poll_seconds=poll_seconds or DEFAULT_POLL_SECONDS)
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"last_result": "busy"}
        now = float(now_fn())
        state = read_json(state_path)
        state.update({"version": 1, "updated_at": now, "last_check_at": now})
        state["git_config"] = git_config_health(
            project, state_dir, now=now)
        state["git_config_cleanup"] = maintain_stale_git_locks(
            project, state_dir, health=state["git_config"], now=now)
        if state["git_config_cleanup"].get("state") == "cleaned":
            # Recompute immediately so reports/history reflect cleared warnings
            # before the next fetch/refresh attempt.
            state["git_config"] = git_config_health(
                project, state_dir, now=now)

        def sync_ops() -> None:
            try:
                state["ops_sync"] = sync_ops_runtime(
                    project, ops_install_dir, now=float(now_fn()))
            except Exception:
                state["ops_sync"] = {
                    "state": "failed", "at": float(now_fn()),
                    "changed": 0, "files": len(OPS_SYNC_FILES),
                    "drift_detected": False, "verified": False,
                    "mode_ok": False, "error": "sync_failed",
                }

        def save(result: str, **fields) -> dict:
            state["last_result"] = result
            state["last_error"] = fields.get("last_error", "")
            state.update(fields)
            state["updated_at"] = float(now_fn())
            fetch_alert = state.get("fetch_alert")
            ops_sync = state.get("ops_sync")
            atomic_write(state_path, state)
            append_history(history_path, {
                "at": state["updated_at"], "result": result,
                "from": fields.get("previous_sha", state.get("previous_sha")),
                "to": fields.get("deployed_sha", state.get("deployed_sha")),
                "blocked": fields.get("blocked_sha"),
                "error": fields.get("last_error"),
                "fetch_failures": int(state.get("consecutive_fetch_failures") or 0),
                "fetch_alert": (fetch_alert.get("state")
                                if isinstance(fetch_alert, dict) else None),
                "ops_sync": (ops_sync.get("state")
                             if isinstance(ops_sync, dict) else None),
                "git_config_warnings": list(
                    (state.get("git_config") or {}).get("warnings") or []),
                "git_config_cleanup": state.get("git_config_cleanup"),
                "fetch_edge": state.get("fetch_edge"),
            })
            return state

        fetch_diag: dict = {}
        try:
            fetched, fetch_error = fetch_branch(
                project, remote, branch, fetch_timeout, state_dir=state_dir,
                diagnostics=fetch_diag)
        except Exception as exc:
            fetched, fetch_error = False, type(exc).__name__
        if not fetched:
            upcoming_failures = int(
                state.get("consecutive_fetch_failures") or 0) + 1
            if upcoming_failures >= FETCH_ALERT_THRESHOLD:
                try:
                    api_fetched, _api_error = fetch_via_github_api(
                        project, remote, branch,
                        timeout=min(float(fetch_timeout), 8.0),
                        diagnostics=fetch_diag)
                except Exception:
                    api_fetched = False
                    fetch_diag["api_result"] = "failed"
                    fetch_diag["fetch_source"] = ""
                if api_fetched:
                    fetched = True
                    fetch_error = ""
                elif fetch_diag.get("api_result") == "not_applicable":
                    fetch_diag.pop("api_result", None)
        state["fetch_edge"] = _sanitize_fetch_diagnostics(fetch_diag)
        if not fetched:
            kind = classify_fetch_error(fetch_error)
            if not state["fetch_edge"]["error_kind"]:
                state["fetch_edge"]["error_kind"] = kind
            _record_fetch_failure(state, kind, float(now_fn()))
            return save("fetch_failed", last_error=kind)
        _record_fetch_success(state, float(now_fn()))

        target_ref = f"refs/remotes/{remote}/{branch}"
        target = rev_parse(project, target_ref)
        if not target:
            _record_fetch_failure(state, "missing_remote_ref", float(now_fn()))
            return save("fetch_failed", last_error="missing_remote_ref")
        branch_proc = git(project, ["symbolic-ref", "--short", "HEAD"], timeout=8)
        current_branch = (branch_proc.stdout or "").strip()
        if branch_proc.returncode != 0 or current_branch != branch:
            return save("blocked_wrong_branch",
                        last_error=f"head={current_branch or 'detached'}"[:80])
        head_proc = git(project, ["rev-parse", "--verify", "HEAD"], timeout=8)
        head = (head_proc.stdout or "").strip() if head_proc.returncode == 0 else ""
        if not head:
            return save("blocked_missing_head", last_error="no_local_head")

        if target == head:
            if state.get("deployed_sha") == target:
                sync_ops()
                return save("idle")
            healthy = False
            try:
                healthy = bool(ops.health_ok(project))
            except Exception as exc:
                state["last_error"] = type(exc).__name__
            if healthy:
                state.pop("pending_sha", None)
                sync_ops()
                return save("baseline_synced", deployed_sha=target,
                            previous_sha=state.get("previous_sha", ""),
                            last_error="")
            return save("baseline_unhealthy", deployed_sha=state.get(
                "deployed_sha", ""), last_error=state.get(
                    "last_error", "health_check_failed"))

        if state.get("blocked_sha") == target:
            return save("blocked_previous_failure",
                        last_error=state.get("last_error", "blocked_sha"))

        dirty = git(project, ["status", "--porcelain", "--untracked-files=no"],
                    timeout=10)
        if dirty.returncode != 0 or (dirty.stdout or "").strip():
            return save("blocked_dirty_worktree",
                        last_error="tracked_worktree_changes")

        ancestor = git(project, ["merge-base", "--is-ancestor", head, target],
                       timeout=10)
        if ancestor.returncode != 0:
            return save("blocked_non_fast_forward",
                        last_error="target_not_descendant")

        try:
            merged = git(project, ["merge", "--ff-only", target], timeout=20)
        except subprocess.TimeoutExpired:
            return save("merge_failed", last_error="merge_timeout")
        if merged.returncode != 0:
            return save("merge_failed", last_error="fast_forward_failed")
        state["pending_sha"] = target
        state["previous_sha"] = head
        save("restarting")

        restart_error = ""
        healthy = False
        try:
            ops.restart(project)
            healthy = bool(ops.health_ok(project))
        except Exception as exc:
            restart_error = type(exc).__name__
        if healthy:
            state.pop("pending_sha", None)
            sync_ops()
            return save("deployed", deployed_sha=target, previous_sha=head,
                        deployed_at=float(now_fn()), last_error="",
                        blocked_sha=None)

        # Roll back the fast-forward merge and restart the previous code.
        rollback_error = ""
        rollback_healthy = False
        try:
            reset = git(project, ["reset", "--hard", head], timeout=20)
            if reset.returncode != 0:
                rollback_error = "reset_failed"
            else:
                ops.restart(project)
                rollback_healthy = bool(ops.health_ok(project))
        except Exception as exc:
            rollback_error = type(exc).__name__
        detail = restart_error or "health_check_failed"
        if rollback_error:
            detail = f"{detail};rollback={rollback_error}"
        state.pop("pending_sha", None)
        return save("rolled_back", deployed_sha=head, previous_sha=head,
                    blocked_sha=target, last_rollback_at=float(now_fn()),
                    last_error=detail[:180],
                    rollback_healthy=rollback_healthy)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir",
                        default=os.environ.get("QQ_BRIDGE_DEPLOY_PROJECT",
                                               str(DEFAULT_PROJECT)))
    parser.add_argument("--state-dir",
                        default=os.environ.get("QQ_BRIDGE_DEPLOY_STATE_DIR",
                                               str(DEFAULT_STATE_DIR)))
    parser.add_argument("--remote",
                        default=os.environ.get("QQ_BRIDGE_DEPLOY_REMOTE",
                                               DEFAULT_REMOTE))
    parser.add_argument("--branch",
                        default=os.environ.get("QQ_BRIDGE_DEPLOY_BRANCH",
                                               DEFAULT_BRANCH))
    parser.add_argument("--ops-install-dir",
                        default=os.environ.get(
                            "QQ_BRIDGE_OPS_INSTALL_DIR",
                            str(DEFAULT_OPS_INSTALL_DIR)))
    parser.add_argument("--sync-ops-only", action="store_true")
    parser.add_argument("--bootstrap-ops", action="store_true")
    parser.add_argument("--diagnose-git-config", action="store_true")
    parser.add_argument("--cleanup-stale-git-locks", action="store_true")
    parser.add_argument("--confirm-cleanup", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--fetch-timeout", type=float, default=8.0)
    parser.add_argument("--wait-seconds", type=float,
                        default=float(os.environ.get(
                            "QQ_BRIDGE_DEPLOY_WAIT_SECONDS",
                            DEFAULT_WAIT_SECONDS)))
    parser.add_argument("--poll-seconds", type=float,
                        default=float(os.environ.get(
                            "QQ_BRIDGE_DEPLOY_POLL_SECONDS",
                            DEFAULT_POLL_SECONDS)))
    args = parser.parse_args(argv)
    project = Path(args.project_dir)
    state_dir = Path(args.state_dir)
    ops_install_dir = Path(args.ops_install_dir)
    if args.bootstrap_ops:
        result = bootstrap_ops_only(project, state_dir, ops_install_dir)
        print(json.dumps({
            "state": result.get("state"),
            "changed": result.get("changed", 0),
            "files": result.get("files", len(OPS_SYNC_FILES)),
            "drift_detected": bool(result.get("drift_detected")),
            "verified": bool(result.get("verified")),
            "mode_ok": bool(result.get("mode_ok")),
            "regular": result.get("regular", 0),
            "executable": result.get("executable", 0),
            "content_match": result.get("content_match", 0),
            "source_digest": result.get("source_digest", ""),
            "installed_digest": result.get("installed_digest", ""),
            "error": result.get("error", ""),
        }, ensure_ascii=False))
        return 0 if (result.get("state") in ("synced", "updated")
                     and result.get("verified")) else 1
    if args.sync_ops_only:
        result = sync_ops_only(project, state_dir, ops_install_dir)
        print(json.dumps({
            "state": result.get("state"),
            "changed": result.get("changed", 0),
            "files": result.get("files", len(OPS_SYNC_FILES)),
            "drift_detected": bool(result.get("drift_detected")),
            "verified": bool(result.get("verified")),
            "mode_ok": bool(result.get("mode_ok")),
            "source_digest": result.get("source_digest", ""),
            "installed_digest": result.get("installed_digest", ""),
            "error": result.get("error", ""),
        }, ensure_ascii=False))
        return 0 if result.get("state") in ("synced", "updated") else 1
    if args.diagnose_git_config:
        print(json.dumps(
            git_config_health(project, state_dir), ensure_ascii=False))
        return 0
    if args.cleanup_stale_git_locks:
        result = cleanup_stale_git_locks(
            project, state_dir, confirm=args.confirm_cleanup)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("state") in ("cleaned", "noop") else 1
    if args.dry_run:
        fetched, err = fetch_branch(project, args.remote, args.branch,
                                    args.fetch_timeout, state_dir=state_dir)
        print(json.dumps({
            "fetched": fetched,
            "error": "" if fetched else classify_fetch_error(err),
        }, ensure_ascii=False))
        return 0
    ops = LiveOps(project, wait_seconds=args.wait_seconds,
                  poll_seconds=args.poll_seconds)
    state = deploy_once(project, remote=args.remote, branch=args.branch,
                        state_dir=state_dir, ops=ops,
                        fetch_timeout=args.fetch_timeout,
                        poll_seconds=args.poll_seconds,
                        wait_seconds=args.wait_seconds,
                        ops_install_dir=ops_install_dir)
    print("deploy:", state.get("last_result"),
          "sha=", str(state.get("deployed_sha") or "")[:12],
          "error=", state.get("last_error", ""),
          "ops_sync=", (state.get("ops_sync") or {}).get("state", ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
