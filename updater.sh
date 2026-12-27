#!/usr/bin/env bash
# Atomic auto-updater for qq-bridge.
# - Runs independent of bridge: own session (setsid by caller), raised priority.
# - New code prepared in releases/<commit>/, compile+smoke tested, then
#   `current` symlink swapped atomically (rename). Running code never
#   overwritten in place.
# - Health check: heartbeat fresh + gateway READY + judge warmed up (180s).
# - Failure: kill -9 bridge process group, swap back to previous release,
#   re-check; if that fails try older releases; last resort write
#   state/UPDATE_ALERT and leave bridge on last known-good.
# - state/update_state.json records phase; interrupted update is detected
#   and rolled back on next updater/watchdog start.
# Env overrides (tests): BRIDGE_DIR REPO_DIR HEALTH_TIMEOUT_S START_CMD KILL_GRACE_S
set -u
umask 077
BRIDGE_DIR="${BRIDGE_DIR:-/root/qq-bridge}"
REPO_DIR="${REPO_DIR:-/root/qq-bridge-repo}"
if [ "${QQ_BRIDGE_DISABLE_AUTO_UPDATE:-0}" = "1" ] \
   || [ -e /etc/qq-bridge/AUTO_UPDATE_DISABLED ]; then
  echo "[$(date '+%F %T')] automatic updates disabled by operator; refusing update"
  exit 0
fi
HEALTH_TIMEOUT="${HEALTH_TIMEOUT_S:-180}"
KILL_GRACE="${KILL_GRACE_S:-5}"
cd "$BRIDGE_DIR" || exit 1
mkdir -p logs state releases
renice -n -5 -p $$ >/dev/null 2>&1 || true
log(){ echo "[$(date '+%F %T')] $*"; }
if [ "${QQ_BRIDGE_DISABLE_AUTO_UPDATE:-0}" = "1" ] \
   || [ -e /etc/qq-bridge/AUTO_UPDATE_DISABLED ] \
   || [ -e state/AUTO_UPDATE_DISABLED ]; then
  log "automatic updates disabled by operator; refusing update"
  exit 0
fi
SHARED="state logs inbox outbox events actions proactive done .venv .venv-decision .env .env.gpg config.json"
START_CMD="${START_CMD:-cd $BRIDGE_DIR/current && setsid $BRIDGE_DIR/.venv/bin/python bootstrap.py >> $BRIDGE_DIR/logs/bridge.log 2>&1 & echo \$! > $BRIDGE_DIR/state/bridge.pid}"

state_set(){ # phase current pending previous
  python3 - "$@" <<'PY'
import json,sys,time
phase,cur,pend,prev=sys.argv[1:5]
json.dump({"phase":phase,"current":cur,"pending":pend,"previous":prev,"ts":time.time()},
          open("state/update_state.json","w"))
PY
}
state_get(){ python3 -c "
import json,sys
try: print(json.load(open('state/update_state.json')).get(sys.argv[1],''))
except Exception: print('')
" "$1" 2>/dev/null; }
current_rel(){ basename "$(readlink current 2>/dev/null || echo '')"; }
swap_current(){
  if [ -d current ] && [ ! -L current ]; then mv current "current.dir-bak-$(date +%s)"; fi
  ln -s "releases/$1" .current.tmp && mv -Tf .current.tmp current
}
kill_bridge(){
  local p; p=$(cat state/bridge.pid 2>/dev/null || echo "")
  [ -n "$p" ] || return 0
  kill -TERM "-$p" 2>/dev/null || kill -TERM "$p" 2>/dev/null
  sleep "$KILL_GRACE"
  kill -9 "-$p" 2>/dev/null || kill -9 "$p" 2>/dev/null
  command -v pkill >/dev/null && pkill -9 -f decision_judge.py; pkill -9 -f "python app.py" 2>/dev/null; command -v pkill >/dev/null && pkill -9 -f "python bootstrap.py" 2>/dev/null
  return 0
}
start_bridge(){ eval "$START_CMD"; date +%s > state/bridge_started_at; }
health_check(){
  local mark=$1 waited=0
  while [ "$waited" -lt "$HEALTH_TIMEOUT" ]; do
    sleep 5; waited=$((waited+5))
    local p; p=$(cat state/bridge.pid 2>/dev/null || echo "")
    if [ -z "$p" ] || ! kill -0 "$p" 2>/dev/null; then log "bridge died in health check"; return 1; fi
    local hb; hb=$(python3 -c "
import json,time
try:
 d=json.load(open('state/heartbeat.json')); print(int(time.time()-d['ts']), d.get('gateway_ready'))
except Exception: print(999999, False)" 2>/dev/null)
    local mode; mode=$(python3 -c "
import json
try:
 d=json.load(open('state/runtime_mode.json')); print(d.get('runtime_mode') or d.get('mode') or 'online')
except Exception: print('online')" 2>/dev/null)
    if [ "$mode" = "offline_safe" ] \
       && tail -n +"$((mark+1))" logs/bridge.log 2>/dev/null | grep -q "offline_safe mode" \
       && [ "$(echo $hb | cut -d' ' -f1)" -lt 60 ]; then
      log "healthy after ${waited}s (offline_safe+heartbeat fresh)"; return 0
    fi
    if tail -n +"$((mark+1))" logs/bridge.log 2>/dev/null | grep -q "gateway READY" \
       && tail -n +"$((mark+1))" logs/bridge.log 2>/dev/null | grep -q "judge warmed up" \
       && [ "$(echo $hb | cut -d' ' -f1)" -lt 60 ]; then
      log "healthy after ${waited}s (READY+warmed+heartbeat fresh)"; return 0
    fi
  done
  log "health timeout ${HEALTH_TIMEOUT}s (wedged/dead-loop suspected)"; return 1
}
restart_and_check(){
  kill_bridge
  touch logs/bridge.log; local mark; mark=$(wc -l < logs/bridge.log)
  start_bridge
  health_check "$mark"
}
prepare_release(){ # commit -> releases/<short>
  local commit=$1 short=${1:0:12} dir="releases/${1:0:12}"
  if [ ! -f "$dir/.prepared" ]; then
    rm -rf "$dir.tmp"; mkdir -p "$dir.tmp"
    git -C "$REPO_DIR" archive "$commit" | tar -x -C "$dir.tmp" || return 1
    for s in $SHARED; do ln -sfn "../../$s" "$dir.tmp/$s"; done
    # compile + smoke: import daemon module pieces without starting bridge
    (cd "$dir.tmp" && "$BRIDGE_DIR/.venv/bin/python" -m py_compile daemon.py outbound_sender.py app.py bootstrap.py decision_backend.py qqapi.py admin.py decision_judge.py features.py stickers_gen.py) || { log "compile failed $short"; rm -rf "$dir.tmp"; return 1; }
    (cd "$dir.tmp" && timeout 30 "$BRIDGE_DIR/.venv/bin/python" -c "
import ast,sys
tree=ast.parse(open('daemon.py').read())
names={n.name for n in ast.walk(tree) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}
assert '_guarded_message_event' in names, 'circuit breaker missing'
print('smoke ok')") >/dev/null || { log "smoke failed $short"; rm -rf "$dir.tmp"; return 1; }
    touch "$dir.tmp/.prepared"
    rm -rf "$dir"; mv "$dir.tmp" "$dir"
  fi
  echo "$short"
}

verify_release(){ # commit dir -> 0 if every tracked file hash matches git tree
  local commit=$1 dir=$2 bad=0 checked=0
  while read -r mode type hash path; do
    [ "$type" = "blob" ] || continue
    case " $SHARED " in *" $path "*) continue;; esac
    local actual
    actual=$(git -C "$REPO_DIR" hash-object "$BRIDGE_DIR/$dir/$path" 2>/dev/null || echo MISSING)
    checked=$((checked+1))
    if [ "$actual" != "$hash" ]; then log "hash MISMATCH $path expected=$hash actual=$actual"; bad=$((bad+1)); fi
  done <<EOF
$(git -C "$REPO_DIR" ls-tree -r "$commit")
EOF
  log "hash verify $dir: $checked files checked, $bad mismatch"
  [ "$bad" -eq 0 ]
}
diff_summary(){ # old_commit_or_empty new_commit
  if [ -n "$1" ] && git -C "$REPO_DIR" cat-file -e "$1" 2>/dev/null; then
    log "diff $1 -> $2:"
    git -C "$REPO_DIR" diff --stat "$1" "$2" 2>/dev/null | while IFS= read -r line; do log "  $line"; done
  else
    log "diff: no local commit record, files in $2:"
    git -C "$REPO_DIR" ls-tree -r --name-only "$2" 2>/dev/null | while IFS= read -r line; do log "  $line"; done
  fi
}

# --- recover interrupted update ---
PHASE=$(state_get phase); PEND=$(state_get pending); PREV=$(state_get previous)
if [ "$PHASE" = "pending" ] && [ -n "$PREV" ] && [ -d "releases/$PREV" ]; then
  log "interrupted update detected (pending=$PEND), rolling back to $PREV"
  swap_current "$PREV"; state_set idle "$PREV" "" "$PEND"
  restart_and_check || log "rollback restart unhealthy; watchdog will keep trying"
fi

[ -d "$REPO_DIR/.git" ] || { log "no repo at $REPO_DIR, skip"; exit 0; }
git -C "$REPO_DIR" fetch -q origin 2>/dev/null || { log "fetch failed, skip"; exit 0; }
REMOTE=$(git -C "$REPO_DIR" rev-parse origin/main 2>/dev/null || echo "")
[ -n "$REMOTE" ] || { log "no origin/main, skip"; exit 0; }
CUR=$(current_rel)
if [ "${REMOTE:0:12}" = "$CUR" ]; then log "up to date $REMOTE"; exit 0; fi
SUBJECT=$(git -C "$REPO_DIR" log -1 --format='%h %s (%ci)' "$REMOTE" 2>/dev/null)
log "update available: local=$CUR remote=$REMOTE"
log "remote commit: $SUBJECT"
# Signature gate: scripts/verify_commit.sh runs git verify-commit on REMOTE.
VERIFY_SIGNATURES="${VERIFY_SIGNATURES:-1}"
if [ "$VERIFY_SIGNATURES" = "1" ]; then
  VERIFY_SCRIPT="${VERIFY_SCRIPT:-$(cd "$(dirname "$0")" && pwd)/scripts/verify_commit.sh}"
  VOUT=$(bash "$VERIFY_SCRIPT" "$REPO_DIR" "$REMOTE" 2>&1) || {
    if [ "$VOUT" = "missing_public_key" ]; then
      VREASON="missing public key: import the maintainer signing key (gpg --import <pubkey>)"
    else
      VREASON="invalid or untrusted signature (verify keyring and commit)"
    fi
    log "signature verify FAILED for $REMOTE: $VREASON"
    echo "[$(date '+%F %T')] commit signature verification failed for $REMOTE, update refused: $VREASON" > state/UPDATE_ALERT
    exit 1
  }
  log "commit signature verified: $REMOTE"
fi
diff_summary "$CUR" "$REMOTE"
NEW=$(prepare_release "$REMOTE") || { log "prepare FAILED for $REMOTE, staying on $CUR"; echo "[$(date '+%F %T')] prepare failed $REMOTE, stayed on $CUR" > state/UPDATE_ALERT; exit 1; }
verify_release "$REMOTE" "releases/$NEW" || { log "hash verify FAILED $REMOTE, aborting update, staying on $CUR"; echo "[$(date '+%F %T')] hash mismatch $REMOTE, update aborted, stayed on $CUR" > state/UPDATE_ALERT; exit 1; }
# requirements change?
if ! cmp -s "releases/$CUR/requirements.txt" "releases/$NEW/requirements.txt" 2>/dev/null; then
  log "requirements changed, installing into shared venv"
  .venv/bin/pip install -q -r "releases/$NEW/requirements.txt" || log "pip failed (continuing, health check decides)"
fi
state_set pending "$NEW" "$NEW" "$CUR"
mkdir -p state-backups
  tar -czf "state-backups/state-$(date +%s).tgz" state 2>/dev/null || true
  ls -t state-backups/state-*.tgz 2>/dev/null | tail -n +4 | xargs -r rm -f
  swap_current "$NEW"
log "swapped current -> $NEW, restarting bridge"
if restart_and_check; then
  state_set idle "$NEW" "" "$CUR"
  log "update SUCCESS: now at $REMOTE"
  log "commit: $SUBJECT"
  verify_release "$REMOTE" "releases/$NEW" && log "post-update hash verify OK"
  ls -dt releases/*/ 2>/dev/null | tail -n +6 | xargs -r rm -rf
  exit 0
fi
log "update FAILED: $REMOTE ($SUBJECT) unhealthy (dead-loop/crash suspected), force-kill + rollback to $CUR"
log "bridge log tail:"; tail -n 20 logs/bridge.log 2>/dev/null | while IFS= read -r line; do log "  $line"; done
kill_bridge
swap_current "$CUR"
if restart_and_check; then
  state_set idle "$CUR" "" "$NEW"
  echo "[$(date '+%F %T')] update to $NEW failed health check, rolled back to $CUR OK" > state/UPDATE_ALERT
  log "rollback OK on $CUR"; exit 1
fi
# secondary fallback: older releases, newest first
for old in $(ls -dt releases/*/ 2>/dev/null | sed 's|releases/||;s|/||' | grep -v "^$CUR$" | grep -v "^$NEW$"); do
  log "trying older release $old"
  kill_bridge; swap_current "$old"
  if restart_and_check; then
    state_set idle "$old" "" "$NEW"
    echo "[$(date '+%F %T')] rollback to $CUR failed, recovered on older $old" > state/UPDATE_ALERT
    log "recovered on $old"; exit 1
  fi
done
swap_current "$CUR"
echo "[$(date '+%F %T')] CRITICAL: update $NEW failed and no release healthy; left on $CUR, needs daily-check intervention" > state/UPDATE_ALERT
log "CRITICAL: no healthy release, alert written"
exit 2
