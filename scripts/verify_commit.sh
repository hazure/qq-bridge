#!/usr/bin/env bash
# Verify a git commit signature and classify the failure reason.
# Usage: scripts/verify_commit.sh <repo-dir> <commit>
# stdout: ok | missing_public_key | invalid_signature
set -u
repo="${1:?repo dir required}"
commit="${2:?commit required}"
err=$(git -C "$repo" verify-commit "$commit" 2>&1)
if [ $? -eq 0 ]; then
  echo "ok"
  exit 0
fi
if echo "$err" | grep -qiE "No public key|public key not found|Can't check signature"; then
  echo "missing_public_key"
else
  echo "invalid_signature"
fi
exit 1
