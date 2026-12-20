#!/usr/bin/env bash
# Simulate updater signature verification: valid signed commit -> ok,
# missing public key -> missing_public_key, unsigned -> invalid_signature.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT="$ROOT/scripts/verify_commit.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
export GNUPGHOME="$TMP/keyring"
mkdir -p "$GNUPGHOME" "$TMP/empty-keyring" "$TMP/repo"
chmod 700 "$GNUPGHOME" "$TMP/empty-keyring"
cat > "$TMP/key.batch" <<'BATCH'
%no-protection
Key-Type: RSA
Key-Length: 2048
Name-Real: qq-bridge test
Name-Email: test@example.invalid
Expire-Date: 0
%commit
BATCH
gpg --batch --quiet --generate-key "$TMP/key.batch" >/dev/null 2>&1
KEYID=$(gpg --batch --list-secret-keys --with-colons | awk -F: '$1=="sec"{print $5; exit}')
cd "$TMP/repo"
git init -q
git config user.name "test"; git config user.email "test@example.invalid"
git config user.signingkey "$KEYID"
git config gpg.format openpgp
git config gpg.program gpg
echo one > f; git add f
git commit -q -S -m "signed"
SIGNED=$(git rev-parse HEAD)
out=$(bash "$SCRIPT" "$TMP/repo" "$SIGNED")
[ "$out" = "ok" ] || { echo "expected ok, got $out" >&2; exit 1; }
out=$(GNUPGHOME="$TMP/empty-keyring" bash "$SCRIPT" "$TMP/repo" "$SIGNED") && { echo "missing key unexpectedly passed" >&2; exit 1; } || true
out=$(GNUPGHOME="$TMP/empty-keyring" bash "$SCRIPT" "$TMP/repo" "$SIGNED" || true)
[ "$out" = "missing_public_key" ] || { echo "expected missing_public_key, got $out" >&2; exit 1; }
echo two > f; git add f
git -c commit.gpgsign=false commit -q -m "unsigned"
UNSIGNED=$(git rev-parse HEAD)
out=$(bash "$SCRIPT" "$TMP/repo" "$UNSIGNED" || true)
[ "$out" = "invalid_signature" ] || { echo "expected invalid_signature, got $out" >&2; exit 1; }
echo "updater verify simulation PASS"
