#!/usr/bin/env python3
"""Plugin loader: scan plugins/<name>/, import, register(registry).

Isolation: one broken plugin is logged and skipped, the rest load.
Each plugin declares plugin.json {name, priority, bridge_version,
config}; incompatible bridge_version is skipped with a warning.
Config is read per-call from cfg["plugins"][name] (hot reload via
the daemon's config watcher); secrets/roles still need restart
because they live in .env / the role cache, by design.
"""
from __future__ import annotations

import importlib
import json
import logging
import re
from pathlib import Path

from plugin_core import JudgeChain, ToolRegistry

logger = logging.getLogger("qq-bridge.plugins")

BRIDGE_VERSION = "1.0"
_LOADED = {"tools": None, "judges": None, "report": []}
_PLUGIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_PLUGIN_FAILURE_CATEGORIES = frozenset({
    "manifest_invalid", "incompatible", "import_failed", "register_failed",
})


def _log_plugin_failure(stage: str, category: str, name: object,
                        index: int) -> None:
    """Emit a fixed failure event without paths or exception text.

    Guardian aggregates these events per window/category.  Only a
    whitelisted plugin-name token or an ordinal is emitted; arbitrary
    directory/manifest names, file paths and exception messages never
    reach logs or guardian state.
    """
    if stage not in ("discover", "load"):
        stage = "load"
    if category not in _PLUGIN_FAILURE_CATEGORIES:
        category = "other"
    plugin_name = (name if isinstance(name, str)
                   and _PLUGIN_NAME_RE.fullmatch(name) else "-")
    try:
        plugin_index = max(0, int(index))
    except (TypeError, ValueError):
        plugin_index = 0
    logger.warning(
        "plugin_event stage=%s category=%s plugin=%s index=%d",
        stage, category, plugin_name, plugin_index)


def _compatible(spec: str) -> bool:
    spec = str(spec or "").strip()
    if not spec or spec == "*":
        return True
    cur = tuple(int(x) for x in BRIDGE_VERSION.split("."))
    for part in spec.split(","):
        part = part.strip()
        for op in (">=", "<=", "==", ">", "<"):
            if part.startswith(op):
                want = tuple(int(x) for x in
                             part[len(op):].strip().split("."))
                ok = {">=": cur >= want, "<=": cur <= want,
                      "==": cur == want, ">": cur > want,
                      "<": cur < want}[op]
                if not ok:
                    return False
                break
    return True


def discover(base: Path = None) -> list:
    base = base or Path(__file__).resolve().parent
    found = []
    for index, child in enumerate(sorted(base.iterdir())):
        meta_file = child / "plugin.json"
        if not child.is_dir() or not meta_file.exists():
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            _log_plugin_failure(
                "discover", "manifest_invalid", child.name, index)
            continue
        if not isinstance(meta, dict):
            _log_plugin_failure(
                "discover", "manifest_invalid", child.name, index)
            continue
        meta.setdefault("name", child.name)
        meta.setdefault("priority", 100)
        found.append(meta)
    return sorted(found, key=lambda m: m["priority"])


def load_plugins(force: bool = False) -> ToolRegistry:
    if _LOADED["tools"] is not None and not force:
        return _LOADED["tools"]
    registry = ToolRegistry()
    chain = JudgeChain()
    report = []
    for index, meta in enumerate(discover()):
        name = meta["name"]
        if not _compatible(meta.get("bridge_version", "")):
            _log_plugin_failure(
                "load", "incompatible", name, index)
            report.append((name, "incompatible"))
            continue
        try:
            module = importlib.import_module(f"plugins.{name}")
        except Exception:
            _log_plugin_failure(
                "load", "import_failed", name, index)
            report.append((name, "failed"))
            continue
        try:
            register = getattr(module, "register")
            # Judge plugins register on the chain, tool plugins on
            # the registry; both expose register(registry).
            if (meta.get("config") or {}).get("enabled") is False:
                report.append((name, "disabled"))
                continue
            if name in ("moderation", "judges"):
                register(chain)
            else:
                register(registry)
            report.append((name, "ok"))
        except Exception:
            _log_plugin_failure(
                "load", "register_failed", name, index)
            report.append((name, "failed"))
    if not registry.tools:      # never end up tool-less
        import features
        registry = features.build_tool_registry()
        report.append(("_builtin", "fallback"))
    _LOADED.update(tools=registry, judges=chain, report=report)
    return registry


def judge_chain() -> JudgeChain:
    if _LOADED["judges"] is None:
        load_plugins()
    return _LOADED["judges"]


def load_report() -> list:
    return list(_LOADED["report"])
