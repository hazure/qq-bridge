#!/usr/bin/env bash
# Offline-safe lifecycle regression:
#   empty secrets start -> heartbeat+degraded API -> SIGTERM ->
#   clean_exit present and crash.log has no new "unclean" entry.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON_BIN:-python3}"
TMP="$(mktemp -d)"
PID=""
cleanup() {
  if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
    kill -9 "$PID" 2>/dev/null || true
  fi
  rm -rf "$TMP"
}
trap cleanup EXIT
tar -C "$ROOT" \
  --exclude=.git --exclude='*.env' --exclude='.env*' --exclude=state --exclude=state-backups --exclude=backups --exclude='deploy_key*' \
  --exclude=logs --exclude=__pycache__ --exclude=.venv \
  --exclude=.venv-decision --exclude=inbox --exclude=outbox \
  --exclude=events --exclude=actions --exclude=proactive --exclude=done \
  --exclude=.coverage -cf - . | (cd "$TMP" && tar -xf -)
cd "$TMP"
mkdir -p state logs
PORT="$("$PY" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"
QQBOT_APP_ID= QQBOT_APP_SECRET= DEEPSEEK_API_KEY= \
  QQ_BRIDGE_OFFLINE_SAFE=0 QQ_BRIDGE_HOME="$TMP" \
  PORT="$PORT" FEEDBACK_API_TOKEN="lifecycle-token-0123456789" \
  "$PY" bootstrap.py > logs/lifecycle.out 2>&1 &
PID=$!
ready=0
for _ in $(seq 1 30); do
  if [ ! -d "/proc/$PID" ] && ! kill -0 "$PID" 2>/dev/null; then
    break
  fi
  if "$PY" - "$PORT" <<'PYCHK' >/dev/null 2>&1
import json, sys, urllib.request
port = int(sys.argv[1])
req = urllib.request.Request(
    f"http://127.0.0.1:{port}/api/status",
    headers={"Authorization": "Bearer lifecycle-token-0123456789"})
with urllib.request.urlopen(req, timeout=2) as resp:
    data = json.loads(resp.read().decode())
assert data.get("status") == "degraded", data
assert data.get("runtime_mode") == "offline_safe", data
assert data.get("decision_backend") == "rules_only", data
assert data.get("heartbeat_fresh") is True, data
PYCHK
  then
    ready=1
    break
  fi
  sleep 1
done
if [ "$ready" != "1" ]; then
  echo "lifecycle: offline status never became ready" >&2
  cat logs/lifecycle.out >&2 || true
  exit 1
fi
kill -TERM "$PID"
for _ in $(seq 1 20); do
  if ! kill -0 "$PID" 2>/dev/null; then break; fi
  sleep 0.5
done
if kill -0 "$PID" 2>/dev/null; then
  echo "lifecycle: process did not exit on SIGTERM" >&2
  exit 1
fi
set +e
wait "$PID"
rc=$?
set -e
PID=""
if [ "$rc" -ne 0 ]; then
  echo "lifecycle: expected exit 0, got $rc" >&2
  cat logs/lifecycle.out >&2 || true
  exit 1
fi
[ -f state/clean_exit ] || { echo "lifecycle: missing state/clean_exit" >&2; exit 1; }
if [ -f state/crash.log ] && grep -q "unclean" state/crash.log; then
  echo "lifecycle: crash.log recorded an unclean exit" >&2
  exit 1
fi
"$PY" - <<'PYCHK'
import json
from pathlib import Path
rt = json.loads(Path("state/runtime_mode.json").read_text(encoding="utf-8"))
assert rt.get("runtime_mode") == "offline_safe", rt
hb = json.loads(Path("state/heartbeat.json").read_text(encoding="utf-8"))
assert hb.get("runtime_mode") == "offline_safe", hb
assert hb.get("decision_backend") == "rules_only", hb
PYCHK
echo "lifecycle offline smoke PASS"

# Rejected .env values must stay disabled through the app hand-off.
echo 'FEEDBACK_API_TOKEN=short-fixture' > .env
unset FEEDBACK_API_TOKEN
QQBOT_APP_ID= QQBOT_APP_SECRET= DEEPSEEK_API_KEY= QQ_BRIDGE_HOME="$TMP" \
  PORT="$PORT" "$PY" bootstrap.py > logs/short.out 2>&1 &
PID=$!
"$PY" - "$PORT" <<'PYCHK'
import http.client, sys, time
from pathlib import Path
for _ in range(50):
    conn = http.client.HTTPConnection('127.0.0.1', int(sys.argv[1]), timeout=2)
    try:
        conn.request('GET', '/', headers={})
        assert conn.getresponse().read() == b'qq-bridge alive'
        break
    except ConnectionRefusedError:
        time.sleep(.1)
    finally:
        conn.close()
else:
    raise AssertionError('health unavailable')
conn.request('GET', '/api/status', headers={'Authorization':'Bearer short-fixture'})
assert conn.getresponse().status == 403
conn.close()
log = Path('logs/short.out').read_text()
assert '长度不足 16' in log and '请重新生成' in log and 'short-fixture' not in log
PYCHK
kill -TERM "$PID"
wait "$PID"
PID=""
echo 'short token lifecycle PASS'
