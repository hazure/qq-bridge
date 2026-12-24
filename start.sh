#!/usr/bin/env bash
# Altare sandbox (root Debian 12, 4GiB) start script for qq-bridge full
# build with local Laya decision judge. Idempotent: safe to re-run.
# Usage: bash start.sh            # install if needed, then run bridge
#        bash start.sh --install  # install only, do not run
set -euo pipefail
cd "$(dirname "$0")"
export DEBIAN_FRONTEND=noninteractive

echo "[1/6] system packages"
if ! command -v python3 >/dev/null || ! python3 -c 'import venv' 2>/dev/null; then
  apt-get update -qq
  apt-get install -y -qq python3 python3-venv python3-pip ca-certificates curl unzip >/dev/null
fi
python3 --version

echo "[2/6] runtime dirs"
mkdir -p state logs inbox outbox events actions proactive done
[ -f state/identities.json ] || echo '{}' > state/identities.json

echo "[3/6] bridge venv (.venv)"
# A venv interrupted during ensurepip has python but no pip; recreate it.
[ -x .venv/bin/pip ] || { rm -rf .venv; python3 -m venv .venv; }
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

echo "[4/6] decision venv (.venv-decision, torch CPU ~200MB)"
[ -x .venv-decision/bin/pip ] || { rm -rf .venv-decision; python3 -m venv .venv-decision; }
.venv-decision/bin/pip install -q --upgrade pip || true
# CPU-only torch wheel; without the extra index pip pulls CUDA build (GBs).
# Platforms without a torch wheel (Termux ARM64) keep going: daemon selects
# the explicit rules_only decision backend instead of failing startup.
if ! .venv-decision/bin/pip install -q --extra-index-url https://download.pytorch.org/whl/cpu \
  -r requirements-decision.txt; then
  echo "!! decision env unavailable (torch/laya); will use rules_only fallback"
fi

echo "[5/6] Laya weights -> state/laya-cache (HF convaiinnovations/laya-multilingual, ~647MB, first run only)"
export HF_HOME="$PWD/state/laya-cache"
if [ ! -d "$HF_HOME/hub/models--convaiinnovations--laya-multilingual" ]; then
  .venv-decision/bin/python - <<'PY' || echo "!! Laya weights unavailable; rules_only fallback remains active"
import os
os.environ.setdefault("HF_HOME", os.path.join(os.getcwd(), "state", "laya-cache"))
from huggingface_hub import snapshot_download
snapshot_download("convaiinnovations/laya-multilingual")
print("weights downloaded")
PY
else
  echo "weights already cached, skip download"
fi

echo "[6/6] env check (bootstrap: empty keys enter offline_safe)"
if [ ! -f .env ] && [ ! -f .env.gpg ]; then
  cp .env.example .env; chmod 600 .env
  echo "!! created .env from example - fill QQBOT_APP_ID / QQBOT_APP_SECRET / DEEPSEEK_API_KEY or encrypt to .env.gpg"
fi
[ -f .env ] && chmod 600 .env
.venv/bin/python bootstrap.py --check

if [ "${1:-}" = "--install" ]; then echo "install done"; exit 0; fi

# Autostart chain: .sandbox/start.sh -> start.sh -> watchdog -> bridge.
# Watchdog owns bridge lifecycle (restart on death/wedge, hourly updater).
if [ -f state/watchdog.pid ] && kill -0 "$(cat state/watchdog.pid)" 2>/dev/null; then
  echo "watchdog already running pid $(cat state/watchdog.pid)"; exit 0
fi
# If bridge runs without watchdog (pre-watchdog deploy), adopt: watchdog
# sees live pid + fresh heartbeat and leaves it alone.
echo "starting watchdog (log: logs/watchdog.log)"
nohup bash watchdog.sh >> logs/watchdog-stdout.log 2>&1 &
sleep 5
kill -0 "$(cat state/watchdog.pid 2>/dev/null)" 2>/dev/null \
  && echo "watchdog running pid $(cat state/watchdog.pid), bridge pid $(cat state/bridge.pid 2>/dev/null || echo pending)" \
  || { echo "watchdog died, tail log:"; tail -30 logs/watchdog.log logs/watchdog-stdout.log; exit 1; }
