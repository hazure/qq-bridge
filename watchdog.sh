#!/usr/bin/env bash
# Watchdog for qq-bridge on Altare: restart on death / wedged heartbeat,
# rate-limited, and run the hourly auto-updater.
# Env overrides (for tests): BRIDGE_DIR, WATCHDOG_INTERVAL, HEARTBEAT_STALE_S,
# START_GRACE_S, MAX_RESTARTS_PER_HOUR, UPDATE_INTERVAL_S, START_CMD
set -u
BRIDGE_DIR="${BRIDGE_DIR:-/root/qq-bridge}"
cd "$BRIDGE_DIR" || exit 1
mkdir -p state logs
umask 077
LOG="logs/watchdog.log"
INTERVAL="${WATCHDOG_INTERVAL:-30}"
STALE="${HEARTBEAT_STALE_S:-300}"
GRACE="${START_GRACE_S:-180}"
MAXR="${MAX_RESTARTS_PER_HOUR:-5}"
UPDATE_EVERY="${UPDATE_INTERVAL_S:-3600}"
auto_update_disabled(){ [ "${QQ_BRIDGE_DISABLE_AUTO_UPDATE:-0}" = "1" ] \
  || [ -e /etc/qq-bridge/AUTO_UPDATE_DISABLED ] \
  || [ -e state/AUTO_UPDATE_DISABLED ]; }
START_CMD="${START_CMD:-cd $BRIDGE_DIR/current && setsid $BRIDGE_DIR/.venv/bin/python bootstrap.py >> $BRIDGE_DIR/logs/bridge.log 2>&1 & echo \$! > $BRIDGE_DIR/state/bridge.pid}"
log(){ echo "[$(date '+%F %T')] $*" >> "$LOG"; }

# single instance
exec 9>>state/.maintenance.lock || exit 75
if ! python3 - <<'PY'
import fcntl
try:
    fcntl.flock(9, fcntl.LOCK_SH | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit(75)
PY
then
  log 'maintenance lock unavailable, watchdog startup deferred (75)'
  exit 75
fi
if [ -f state/watchdog.pid ] && kill -0 "$(cat state/watchdog.pid 2>/dev/null)" 2>/dev/null \
   && [ "$(cat state/watchdog.pid)" != "$$" ]; then
  log "watchdog already running pid $(cat state/watchdog.pid), exit"; exit 0
fi
echo $$ > state/watchdog.pid
log "watchdog started pid $$ interval=${INTERVAL}s stale=${STALE}s max_restarts/h=${MAXR}"

bridge_pid(){ cat state/bridge.pid 2>/dev/null || echo ""; }
pid_alive(){ local p; p=$(bridge_pid); [ -n "$p" ] && kill -0 "$p" 2>/dev/null; }
heartbeat_age(){
  python3 - <<'PY' 2>/dev/null || echo 999999
import json,time
try:
    print(int(time.time()-float(json.load(open("state/heartbeat.json"))["ts"])))
except Exception:
    print(999999)
PY
}
runtime_mode(){
  python3 - <<'PY' 2>/dev/null || echo online
import json
try:
    d=json.load(open("state/runtime_mode.json"))
    print(d.get("runtime_mode") or d.get("mode") or "online")
except Exception:
    print("online")
PY
}
restarts_last_hour(){
  local now cutoff n=0 t
  now=$(date +%s); cutoff=$((now-3600))
  [ -f state/watchdog_restarts.log ] || { echo 0; return; }
  while read -r t; do [ -n "$t" ] && [ "$t" -ge "$cutoff" ] 2>/dev/null && n=$((n+1)); done < state/watchdog_restarts.log
  echo "$n"
}
start_bridge(){
  log "starting bridge"
  eval "$START_CMD" 9>&-
  date +%s > state/bridge_started_at
  sleep 3
  if pid_alive; then
    local mode; mode=$(runtime_mode)
    if [ "$mode" = "offline_safe" ]; then
      log "bridge running pid $(bridge_pid) mode=offline_safe (liveness=heartbeat only, gateway_ready not required)"
    else
      log "bridge running pid $(bridge_pid) mode=$mode"
    fi
  else
    log "bridge failed to start"
  fi
}
restart_bridge(){
  local reason="$1" n; n=$(restarts_last_hour)
  if [ "$n" -ge "$MAXR" ]; then
    log "RESTART LIMIT: $n restarts in last hour (reason: $reason); holding off until window clears / daily check"
    echo "$(date -Is) restart limit $n/h: $reason" > state/WATCHDOG_ALERT
    return 1
  fi
  backoff=$(( (1 << n) * 5 )); [ "$backoff" -gt 120 ] && backoff=120
  log "restarting bridge: $reason (restart #$((n+1)) this hour, backoff ${backoff}s)"
  sleep "$backoff"
  date +%s >> state/watchdog_restarts.log
  local p; p=$(bridge_pid)
  if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then
    # bridge runs in its own session/process group (setsid): kill group,
    # watchdog/updater are in different groups and unaffected
    kill -TERM "-$p" 2>/dev/null || kill -TERM "$p" 2>/dev/null
    sleep 5
    kill -9 "-$p" 2>/dev/null || kill -9 "$p" 2>/dev/null
    command -v pkill >/dev/null && pkill -9 -f decision_judge.py; pkill -9 -f "python app.py" 2>/dev/null; command -v pkill >/dev/null && pkill -9 -f "python bootstrap.py" 2>/dev/null
  fi
  start_bridge
}

last_update=0
[ -f state/last_update_check ] && last_update=$(cat state/last_update_check 2>/dev/null || echo 0)
while true; do
  now=$(date +%s)
  started=0; [ -f state/bridge_started_at ] && started=$(cat state/bridge_started_at 2>/dev/null || echo 0)
  age=$((now-started))
  if ! pid_alive; then
    # only count as crash-restart if it had been started before / grace passed
    if [ "$started" -eq 0 ]; then start_bridge; else restart_bridge "process dead"; fi
  elif [ "$age" -gt "$GRACE" ]; then
    hb=$(heartbeat_age)
    if [ "$hb" -gt "$STALE" ]; then
      cpu=$(awk '{print $14+$15}' /proc/$(bridge_pid)/stat 2>/dev/null || echo "?")
      restart_bridge "heartbeat stale ${hb}s (dead-loop suspected, cpu_ticks=$cpu)"
    fi
  fi
  if ! auto_update_disabled && [ $((now-last_update)) -ge "$UPDATE_EVERY" ] && [ -x ./updater.sh ]; then
    last_update=$now; echo "$now" > state/last_update_check
    log "running updater"
    BRIDGE_DIR="$BRIDGE_DIR" setsid nice -n -5 bash ./updater.sh >> logs/updater.log 2>&1 \
      && log "updater ok" || log "updater failed/rolled back (see logs/updater.log)"
  fi
  sleep "$INTERVAL"
done
