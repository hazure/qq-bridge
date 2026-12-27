#!/usr/bin/env python3
"""Pluggable decision backends for qq-bridge.

The Laya judgment layer must not hard-depend on torch: on platforms
without a prebuilt torch wheel (Termux ARM64, minimal containers) the
daemon falls back to an explicit rules backend instead of refusing to
start or silently skipping every group message.

Priority at startup:
  1. ``torch``       local torch/laya runtime + cached model weights
  2. ``onnx``        exported ONNX runtime model + onnxruntime
  3. ``rules_only``  deterministic alias/@/keyword rules (stdlib only)

The selected backend name is written to state/runtime_mode.json (and
state/decision_backend.json) for /api/status and every decision log
entry records it, so replay vs online differences stay visible.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

from features import log_exception_summary

logger = logging.getLogger("qq-bridge")

BASE = Path(__file__).resolve().parent
MODEL_ID = os.environ.get("LAYA_MODEL", "convaiinnovations/laya-multilingual")


def scrubbed_env(extra=None) -> dict:
    """Child-process env without bridge secrets/API tokens."""
    env = {}
    for key, value in os.environ.items():
        up = key.upper()
        if any(m in up for m in ("SECRET", "KEY", "TOKEN", "PASSWORD",
                                 "PASSWD", "CREDENTIAL")):
            continue
        env[key] = value
    if extra:
        env.update(extra)
    return env


class DecisionBackend:
    """Common interface: async judge(state, kind, threshold, cfg)."""

    name = "base"

    async def judge(self, state: str, *, kind: str = "reply",
                    threshold: Optional[float] = None,
                    cfg: Optional[dict] = None) -> dict:
        raise NotImplementedError

    async def close(self) -> None:
        return None


class TorchBackend(DecisionBackend):
    """Existing Laya subprocess (torch/transformers) behind the interface."""

    name = "torch"

    def __init__(self, base: Path = BASE, state_dir: Optional[Path] = None,
                 model_id: str = MODEL_ID) -> None:
        self.base = Path(base)
        self.state_dir = Path(state_dir) if state_dir else self.base / "state"
        self.model_id = model_id
        self._proc = None
        self._lock = None

    @staticmethod
    def _interpreter(base: Path) -> Path:
        venv_py = base / ".venv-decision" / "bin" / "python"
        if venv_py.exists():
            return venv_py
        venv_py_win = base / ".venv-decision" / "Scripts" / "python.exe"
        return venv_py_win if venv_py_win.exists() else Path(sys.executable)

    @classmethod
    def _runtime_has_torch(cls, interpreter: Path) -> bool:
        try:
            proc = subprocess.run(
                [str(interpreter), "-c", "import torch, laya"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=20, check=False)
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    @staticmethod
    def _model_cached(state_dir: Path, model_id: str) -> bool:
        cache = Path(state_dir) / "laya-cache"
        if not cache.is_dir():
            return False
        flat = model_id.replace("/", "--")
        candidates = [
            cache / "hub" / f"models--{flat}",
            cache / f"models--{flat}",
            cache / model_id,
        ]
        for path in candidates:
            if path.is_dir() and any(path.iterdir()):
                return True
        try:
            return any(cache.rglob("config.json"))
        except OSError:
            return False

    @classmethod
    def available(cls, base: Path = BASE,
                  state_dir: Optional[Path] = None,
                  model_id: str = MODEL_ID) -> bool:
        base = Path(base)
        state_dir = Path(state_dir) if state_dir else base / "state"
        if not cls._model_cached(state_dir, model_id):
            return False
        return cls._runtime_has_torch(cls._interpreter(base))

    async def judge(self, state: str, *, kind: str = "reply",
                    threshold: Optional[float] = None,
                    cfg: Optional[dict] = None) -> dict:
        import asyncio
        cfg = cfg or {}
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            proc = self._proc
            if proc is None or proc.returncode is not None:
                env = scrubbed_env({"HF_HUB_OFFLINE": "1",
                                    "TRANSFORMERS_OFFLINE": "1"})
                proc = await asyncio.create_subprocess_exec(
                    str(self._interpreter(self.base)),
                    str(self.base / "decision_judge.py"),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=env,
                )
                self._proc = proc
                try:
                    ready = await asyncio.wait_for(
                        proc.stdout.readline(), timeout=180)
                except Exception:
                    self._proc = None
                    proc.kill()
                    await proc.wait()
                    raise
                logger.info("local decision judge ready: %s",
                            ready.decode("utf-8", "replace").strip())
            req_id = time.monotonic_ns()
            req = json.dumps({
                "id": req_id,
                "state": state,
                "kind": kind,
                "threshold": (float(threshold) if threshold is not None
                              else float(cfg.get("local_decision_threshold",
                                                 0.5))),
            }, ensure_ascii=False) + "\n"
            try:
                proc.stdin.write(req.encode("utf-8"))
                await proc.stdin.drain()
                line = await asyncio.wait_for(
                    proc.stdout.readline(), timeout=60)
            except Exception:
                self._proc = None
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
                raise
            if not line:
                self._proc = None
                raise RuntimeError("decision judge exited")
            resp = json.loads(line.decode("utf-8"))
            if resp.get("id") != req_id:
                self._proc = None
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
                raise RuntimeError("decision judge response out of sync")
            resp["backend"] = self.name
            return resp

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:
                pass


class OnnxBackend(DecisionBackend):
    """ONNX Runtime backend for an exported Laya model.

    Export not shipped yet; available() stays false until a model file
    and onnxruntime are both present, so selection cleanly falls back
    to rules_only on platforms without torch.
    """

    name = "onnx"

    def __init__(self, model_path: Path, state_dir: Optional[Path] = None):
        self.model_path = Path(model_path)
        self.state_dir = Path(state_dir) if state_dir else self.model_path.parent

    @classmethod
    def available(cls, base: Path = BASE,
                  state_dir: Optional[Path] = None) -> bool:
        state_dir = Path(state_dir) if state_dir else Path(base) / "state"
        candidates = []
        env_model = os.environ.get("QQ_BRIDGE_ONNX_MODEL", "").strip()
        if env_model:
            candidates.append(Path(env_model))
        candidates += [state_dir / "models" / "laya.onnx",
                       Path(base) / "models" / "laya.onnx"]
        model = next((p for p in candidates
                      if p.is_file() and p.stat().st_size > 0), None)
        if model is None:
            return False
        return importlib.util.find_spec("onnxruntime") is not None

    async def judge(self, state: str, *, kind: str = "reply",
                    threshold: Optional[float] = None,
                    cfg: Optional[dict] = None) -> dict:
        raise RuntimeError(
            "ONNX decision backend is not wired yet: export the Laya "
            "model to models/laya.onnx + tokenizer before enabling")


class RulesBackend(DecisionBackend):
    """Pure-stdlib fallback: alias/@ detection + keyword thresholds.

    Keeps the bot usable without torch; explicitly named rules_only so
    logs and /api/status never pretend the Laya model is running.
    """

    name = "rules_only"

    QUESTION_WORDS = (
        "吗", "呢", "怎么", "为什么", "啥", "什么", "谁", "哪", "多少",
        "几点", "帮", "请问", "能不能", "可不可以", "是不是", "有没有",
        "如何", "?", "？",
    )

    def __init__(self, base: Path = BASE, state_dir: Optional[Path] = None):
        self.base = Path(base)
        self.state_dir = Path(state_dir) if state_dir else self.base / "state"

    @staticmethod
    def _content(state: str) -> str:
        lines = [ln.strip() for ln in str(state or "").splitlines()
                 if ln.strip()]
        return lines[-1] if lines else ""

    @staticmethod
    def _aliases(cfg: Optional[dict]) -> list:
        cfg = cfg or {}
        aliases = cfg.get("bot_aliases")
        if isinstance(aliases, list):
            return [str(a) for a in aliases if str(a).strip()]
        try:
            import features
            return list(features.BUILTIN_BOT_ALIASES)
        except Exception:
            return []

    def decide_rules(self, state: str, cfg: Optional[dict] = None) -> tuple:
        content = self._content(state)
        low = content.lower()
        aliases = self._aliases(cfg)
        alias_hit = any(a and a.lower() in low for a in aliases)
        at_hit = False
        if "@" in content:
            mentions = [part for part in content.split("@")[1:] if part]
            at_hit = not mentions or any(
                any(a and part.lower().startswith(a.lower())
                    for a in aliases)
                for part in mentions)
        if alias_hit or at_hit:
            return 0.85, "rules_alias_or_at"
        if any(word in content for word in self.QUESTION_WORDS):
            return 0.55, "rules_question_keyword"
        return 0.10, "rules_default_chat"

    async def judge(self, state: str, *, kind: str = "reply",
                    threshold: Optional[float] = None,
                    cfg: Optional[dict] = None) -> dict:
        started = time.time()
        cfg = cfg or {}
        if kind == "moderation":
            return {"reply": False, "prob": 0.0, "choice": "skip",
                    "path": "rules_moderation_off", "ms": 0,
                    "backend": self.name}
        if kind == "affection":
            return {"reply": False, "prob": 0.0, "choice": "skip",
                    "intent": "none", "severity": 0, "joke_prob": 0.0,
                    "path": "rules_affection_off", "ms": 0,
                    "backend": self.name}
        prob, path = self.decide_rules(state, cfg)
        eff_threshold = (float(threshold) if threshold is not None
                         else float(cfg.get("local_decision_threshold", 0.5)))
        reply = prob >= eff_threshold
        return {
            "reply": reply,
            "prob": round(prob, 3),
            "choice": "reply" if reply else "skip",
            "path": path,
            "ms": round((time.time() - started) * 1000, 1),
            "backend": self.name,
        }


def select_backend(cfg: Optional[dict] = None, *, base: Path = BASE,
                   state_dir: Optional[Path] = None,
                   offline_safe: bool = False) -> DecisionBackend:
    """Choose the highest-priority available backend, never raising."""
    base = Path(base)
    state_dir = Path(state_dir) if state_dir else base / "state"
    if offline_safe or os.environ.get("QQ_BRIDGE_OFFLINE_SAFE") == "1":
        return RulesBackend(base, state_dir)
    forced = os.environ.get("QQ_BRIDGE_DECISION_BACKEND", "").strip()
    if forced == "rules_only":
        return RulesBackend(base, state_dir)
    try:
        if forced in ("", "torch") and TorchBackend.available(
                base=base, state_dir=state_dir):
            return TorchBackend(base=base, state_dir=state_dir)
        if forced in ("", "onnx") and OnnxBackend.available(
                base=base, state_dir=state_dir):
            model = (Path(os.environ["QQ_BRIDGE_ONNX_MODEL"])
                     if os.environ.get("QQ_BRIDGE_ONNX_MODEL")
                     else state_dir / "models" / "laya.onnx")
            return OnnxBackend(model, state_dir=state_dir)
    except Exception as exc:
        log_exception_summary(
            logger, "decision backend probe failed; using rules_only", exc)
    return RulesBackend(base, state_dir)


def record_backend(state_dir: Path, name: str,
                   extra: Optional[dict] = None) -> None:
    """Persist the active backend for /api/status and diagnostics."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    from features import _read_json, _write_json_atomic
    status = _read_json(state_dir / "runtime_mode.json", {})
    if not isinstance(status, dict):
        status = {}
    status["decision_backend"] = name
    if extra:
        status.update(extra)
    _write_json_atomic(state_dir / "runtime_mode.json", status)
    _write_json_atomic(state_dir / "decision_backend.json",
                       {"decision_backend": name,
                        "at": time.time()})
