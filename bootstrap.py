#!/usr/bin/env python3
"""Single bridge entry point: load secrets safely, choose runtime mode.

Loads `.env.gpg` (GPG decrypt in memory, never written to disk) or
plaintext `.env` (compat warning), validates required secrets without
raising, records state/runtime_mode.json, then runs app.py in-process.
Missing/placeholder secrets enter offline_safe mode: the process still
starts, health reports degraded, and all outbound calls are disabled.

Flags:
  --check   validate environment + write runtime_mode.json, then exit 0
"""
from __future__ import annotations

import json
import fcntl
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
ENV_FILE = ROOT / ".env"
ENV_GPG = ROOT / ".env.gpg"
CONFIG_FILE = ROOT / "config.json"
RUNTIME_MODE_FILE = STATE / "runtime_mode.json"

REQUIRED_SECRETS = ("QQBOT_APP_ID", "QQBOT_APP_SECRET", "DEEPSEEK_API_KEY")
SENSITIVE_MARKERS = ("SECRET", "KEY", "TOKEN", "PASSWORD", "PASSWD",
                     "CREDENTIAL")
PLACEHOLDERS = {
    "", "your_key_here", "your_app_id", "your_app_secret", "your-key-here",
    "changeme", "change-me", "placeholder", "none", "null", "todo",
    "replace_me", "replace-me",
}


def _log(message: str) -> None:
    print(f"[bootstrap] {message}", flush=True)


def _parse_env_text(text: str) -> dict:
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def _load_env_values() -> tuple[dict, Optional[str]]:
    """Return (values, source). Never logs values or leaves plaintext temp."""
    if ENV_GPG.is_file():
        if shutil.which("gpg") is None:
            _log("发现 .env.gpg 但未找到 gpg，无法解密；请安装 gnupg")
            return {}, "gpg-missing"
        # Decrypt to memory only: no decrypted temp file ever lands on disk.
        try:
            proc = subprocess.run(
                ["gpg", "--batch", "--quiet", "--decrypt", str(ENV_GPG)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
                check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            _log(f"GPG 解密失败：{type(exc).__name__}")
            return {}, "gpg-error"
        if proc.returncode != 0:
            _log(f"GPG 解密失败，退出码 {proc.returncode}")
            return {}, "gpg-error"
        if ENV_FILE.is_file():
            _log("警告：检测到明文 .env 与 .env.gpg 并存，已使用 .env.gpg；"
                 "建议删除明文 .env")
        return _parse_env_text(proc.stdout.decode("utf-8", "replace")), "gpg"
    if ENV_FILE.is_file():
        _log("警告：正在读取明文 .env，建议迁移到 GPG 加密"
             "（scripts/encrypt_env.sh）")
        try:
            return _parse_env_text(ENV_FILE.read_text(encoding="utf-8")), "plain"
        except OSError as exc:
            _log(f"读取 .env 失败：{exc}")
            return {}, "plain-error"
    return {}, None


def _is_missing(value: Optional[str]) -> bool:
    if value is None:
        return True
    text = str(value).strip()
    if text.lower() in PLACEHOLDERS:
        return True
    low = text.lower()
    return ("your_" in low or low.startswith("replace") or
            low.startswith("<") and low.endswith(">"))


def load_environment() -> dict:
    values, source = _load_env_values()
    loaded = 0
    sensitive = 0
    for key, value in values.items():
        # Respect explicit environment variables, including deliberate empties.
        if key not in os.environ:
            os.environ[key] = value
            loaded += 1
            if any(marker in key.upper() for marker in SENSITIVE_MARKERS):
                sensitive += 1
    from features import register_secret_values
    register_secret_values(
        value for key, value in os.environ.items()
        if any(m in key.upper() for m in SENSITIVE_MARKERS))
    token = os.environ.get("FEEDBACK_API_TOKEN", "")
    if token and len(token.strip()) < 16:
        _log("FEEDBACK_API_TOKEN 长度不足 16 字符，/api/* 接口已禁用，请重新生成")
        os.environ["FEEDBACK_API_TOKEN"] = ""
    _log(f"已加载 {loaded} 个变量，其中 {sensitive} 个为敏感项")
    return {"source": source, "loaded": loaded, "sensitive": sensitive}


def validate_config() -> dict:
    """Optional config must never block startup; fall back to defaults."""
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            _log("config.json 不是对象，使用默认配置继续启动")
            return {}
        return cfg
    except (OSError, ValueError) as exc:
        _log(f"config.json 缺失或不可读（{exc}），使用默认配置继续启动")
        return {}


def select_runtime_mode() -> dict:
    missing = [key for key in REQUIRED_SECRETS
               if _is_missing(os.environ.get(key))]
    offline = bool(missing)
    mode = "offline_safe" if offline else "online"
    if offline:
        _log("缺少必需密钥/仍为占位值：" + ", ".join(missing) +
             " → 进入 offline_safe 模式（禁用所有外部调用）")
        os.environ["QQ_BRIDGE_OFFLINE_SAFE"] = "1"
    else:
        os.environ["QQ_BRIDGE_OFFLINE_SAFE"] = "0"
    os.environ["QQ_BRIDGE_RUNTIME_MODE"] = mode
    decision_backend = "rules_only"
    try:
        from decision_backend import select_backend
        decision_backend = select_backend(offline_safe=offline).name
    except Exception as exc:
        _log(f"decision backend 探测失败（{exc}），使用 rules_only")
    runtime = {
        "mode": mode,
        "runtime_mode": mode,
        "status": "degraded" if offline else "ok",
        "decision_backend": decision_backend,
        "missing_secrets": missing,
        "at": time.time(),
    }
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = RUNTIME_MODE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(runtime, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    os.replace(tmp, RUNTIME_MODE_FILE)
    return runtime


def _run_app() -> None:
    import runpy
    os.chdir(ROOT)
    runpy.run_path(str(ROOT / "app.py"), run_name="qq_bridge_app")


def main(argv: Optional[list] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    check_only = "--check" in argv
    os.chdir(ROOT)
    _log(f"入口启动（root={ROOT}）")
    os.umask(0o077)
    STATE.mkdir(mode=0o700, exist_ok=True)
    guard = (STATE / '.maintenance.lock').open('a')
    try:
        try:
            fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            _log('维护锁已占用，拒绝启动。请在清理完成后重试（退出码 75）')
            return 75
        load_environment()
        validate_config()
        runtime = select_runtime_mode()
        _log(f"runtime_mode={runtime['mode']} "
             f"decision_backend={runtime['decision_backend']} "
             f"status={runtime['status']}")
        if check_only:
            _log("--check 通过")
            return 0
        _run_app()
        return 0
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else (0 if code is None else 1)
    finally:
        guard.close()


if __name__ == "__main__":
    sys.exit(main())
