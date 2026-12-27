#!/usr/bin/env bash
# One-click tests.  Usage:
#   bash test.sh            # all offline layers
#   bash test.sh web        # one plugin (unittest -k)
#   bash test.sh decision   # judge chain + fake events
#   bash test.sh replay     # replay metrics (--sweep to scan)
# Runs in a temp copy with the sanitized repo config so the live
# config/state/.env are never touched.
set -u
cd "$(dirname "$0")"
if [ "${1:-}" = "replay" ]; then
  exec python3 tests/replay.py "${@:2}"
fi
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
tar --exclude=.git --exclude='*.env' --exclude='.env*' --exclude=state-backups \
    --exclude=logs --exclude=backups --exclude=inbox --exclude=outbox --exclude=events --exclude=actions --exclude=proactive --exclude=done \
    --exclude=.venv --exclude=.venv-decision --exclude=state --exclude=__pycache__ \
    --exclude=deploy_key -cf - . | (cd "$TMP" && tar -xf -)
# Prefer the committed (sanitized) config over the live one, but only
# overwrite when git actually produced it: in an archive extract without
# .git, redirecting straight onto config.json would truncate it to empty.
if git show HEAD:config.json > "$TMP/config.json.git" 2>/dev/null && [ -s "$TMP/config.json.git" ]; then
  mv "$TMP/config.json.git" "$TMP/config.json"
else
  rm -f "$TMP/config.json.git"
fi
cd "$TMP"
export PYTHONDONTWRITEBYTECODE=1 QQ_BRIDGE_HOME="$TMP"
fail=0
run() { echo "== $*"; timeout 300 python3 "$@" || fail=1; }
case "${1:-all}" in
  all)
    run tests/test_features.py
    run tests/test_security.py
    run tests/test_deploy_ops.py
    run -m unittest tests.test_web_fetch tests.test_log_redaction_static
    run -m unittest tests.test_plugins tests.test_integration tests.test_tool_policy tests.test_daemon_helpers tests.test_outbound tests.test_retract_handler tests.test_retract_process tests.test_cve_watch tests.test_sdk_log_audit tests.test_self_heal
    run tests/replay.py
    ;;
  decision)
    run -m unittest tests.test_integration
    run -m unittest -k Judge tests.test_plugins
    ;;
  *)
    run -m unittest -k "$1" tests.test_plugins tests.test_integration
    ;;
esac
[ "$fail" = 0 ] && echo "ALL PASS" || echo "FAILURES above (plugin/path in test names)"
exit "$fail"
