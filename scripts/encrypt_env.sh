#!/usr/bin/env bash
# Encrypt .env -> .env.gpg for bootstrap.py.
# Usage:
#   scripts/encrypt_env.sh                 # symmetric (passphrase prompt)
#   scripts/encrypt_env.sh <gpg-key-id>    # asymmetric to a public key
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$ROOT/.env"
OUT_FILE="$ROOT/.env.gpg"
command -v gpg >/dev/null || { echo "gpg not found; install gnupg" >&2; exit 1; }
[ -f "$ENV_FILE" ] || { echo "missing $ENV_FILE" >&2; exit 1; }
if [ "${1:-}" != "" ]; then
  gpg --batch --yes --trust-model always --encrypt \
      --recipient "$1" --output "$OUT_FILE" "$ENV_FILE"
  echo "encrypted .env -> .env.gpg (recipient $1)"
else
  gpg --yes --symmetric --cipher-algo AES256 \
      --output "$OUT_FILE" "$ENV_FILE"
  echo "encrypted .env -> .env.gpg (symmetric)"
fi
chmod 600 "$OUT_FILE"
echo "verify with: .venv/bin/python bootstrap.py --check"
echo "then remove plaintext .env if you no longer need it"
