#!/usr/bin/env bash
# One-time install on Altare (root): deploy key, clone private repo,
# register watchdog in .sandbox/start.sh, start watchdog (which starts bridge).
# Run from /root/qq-bridge after unzipping altare-watchdog.zip there.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
export DEBIAN_FRONTEND=noninteractive
echo "[1/5] packages (git, procps)"
command -v git >/dev/null && command -v pkill >/dev/null || {
  apt-get update -qq; apt-get install -y -qq git procps ca-certificates >/dev/null; }
echo "[2/5] deploy key"
mkdir -p ~/.ssh; chmod 700 ~/.ssh
if [ -f deploy_key ]; then
  install -m 600 deploy_key ~/.ssh/qq-bridge-deploy
  rm -f deploy_key
fi
cat > ~/.ssh/config <<'EOF'
Host github-qq-bridge
  HostName github.com
  User git
  IdentityFile ~/.ssh/qq-bridge-deploy
  IdentitiesOnly yes
  StrictHostKeyChecking accept-new
EOF
chmod 600 ~/.ssh/config
echo "[3/5] clone/update repo -> /root/qq-bridge-repo"
if [ -d /root/qq-bridge-repo/.git ]; then
  git -C /root/qq-bridge-repo fetch -q origin && git -C /root/qq-bridge-repo reset -q --hard origin/main
else
  git clone -q git@github-qq-bridge:hazure/qq-bridge.git /root/qq-bridge-repo
fi
echo "repo at $(git -C /root/qq-bridge-repo rev-parse --short HEAD)"
echo "[4/5] autostart chain .sandbox/start.sh -> watchdog -> bridge"
mkdir -p /root/.sandbox /.sandbox 2>/dev/null || true
for d in /root/.sandbox /.sandbox; do
  [ -d "$d" ] || continue
  cat > "$d/start.sh" <<'EOF'
#!/bin/bash
cd /root/qq-bridge && bash start.sh
EOF
  chmod +x "$d/start.sh"
done
echo "[4.5/5] release layout: releases/<commit> + current symlink (shared state/.env/venvs)"
mkdir -p releases state logs inbox outbox events actions proactive done
SHORT=$(git -C /root/qq-bridge-repo rev-parse --short=12 HEAD)
if [ ! -d "releases/$SHORT" ]; then
  mkdir -p "releases/$SHORT.tmp"
  git -C /root/qq-bridge-repo archive HEAD | tar -x -C "releases/$SHORT.tmp"
  for d in state logs inbox outbox events actions proactive done .venv .venv-decision .env .env.gpg; do
    ln -sfn "../../$d" "releases/$SHORT.tmp/$d"; done
  touch "releases/$SHORT.tmp/.prepared"
  mv "releases/$SHORT.tmp" "releases/$SHORT"
fi
ln -s "releases/$SHORT" .current.tmp && mv -Tf .current.tmp current
python3 -c "import json,time;json.dump({'phase':'idle','current':'$SHORT','pending':'','previous':'','ts':time.time()},open('state/update_state.json','w'))"
# stop pre-watchdog bridge (watchdog will restart from current/); brief gap
if [ -f state/bridge.pid ]; then kill "$(cat state/bridge.pid)" 2>/dev/null || true; sleep 3; kill -9 "$(cat state/bridge.pid)" 2>/dev/null || true; fi
echo "[5/5] start watchdog via start.sh"
bash start.sh
sleep 8
echo "watchdog pid: $(cat state/watchdog.pid 2>/dev/null || echo none)"
echo "bridge pid:   $(cat state/bridge.pid 2>/dev/null || echo none)"
tail -5 logs/watchdog.log 2>/dev/null || true
echo "install-watchdog done"
