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
from pathlib import Path

from features import log_exception_summary, safe_exception_summary
from plugin_core import JudgeChain, ToolRegistry

logger = logging.getLogger("qq-bridge.plugins")

BRIDGE_VERSION = "1.0"
_LOADED = {"tools": None, "judges": None, "report": []}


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
    for child in sorted(base.iterdir()):
        meta_file = child / "plugin.json"
        if not child.is_dir() or not meta_file.exists():
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception as exc:
            error_type, error_summary = safe_exception_summary(exc)
            logger.warning(
                "plugin %s bad plugin.json error_type=%s summary=%s",
                child.name, error_type, error_summary)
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
    for meta in discover():
        name = meta["name"]
        if not _compatible(meta.get("bridge_version", "")):
            logger.warning("plugin %s needs bridge %s, have %s; "
                           "skipped", name,
                           meta.get("bridge_version"), BRIDGE_VERSION)
            report.append((name, "incompatible"))
            continue
        try:
            module = importlib.import_module(f"plugins.{name}")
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
        except Exception as exc:
            log_exception_summary(
                logger, "plugin %s failed; isolated", exc, name)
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
