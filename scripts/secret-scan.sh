#!/bin/sh
# Fail if anything that looks like a Telegram bot token (or another secret) is tracked or staged.
# Usage: scripts/secret-scan.sh            (scans tracked + staged files and the whole git history)
set -eu
cd "$(dirname "$0")/.."
pattern='[0-9]{8,10}:[A-Za-z0-9_-]{35}'
status=0
files=$(git ls-files --cached --others --exclude-standard)
for f in $files; do
  case "$f" in *.token|*.env|secrets/*|*/secrets/*) echo "✗ secret-like file would be committed: $f"; status=1;; esac
done
if echo "$files" | xargs -r grep -EnI "$pattern" 2>/dev/null; then
  echo "✗ Telegram token pattern found in the files above"; status=1
fi
if git log -p --all 2>/dev/null | grep -EqI "$pattern"; then
  echo "✗ Telegram token pattern found in git history"; status=1
fi
# Real tokens configured on this machine must not appear anywhere in the tree or history.
conf="${XDG_CONFIG_HOME:-$HOME/.config}/orca-telegram-gateway/secrets"
if [ -d "$conf" ]; then
  for t in "$conf"/*.token; do
    [ -f "$t" ] || continue
    tok=$(tr -d '[:space:]' < "$t")
    [ -n "$tok" ] || continue
    if echo "$files" | xargs -r grep -FqI -- "$tok" 2>/dev/null || git log -p --all | grep -FqI -- "$tok"; then
      echo "✗ a configured token ($(basename "$t")) appears in the repo"; status=1
    fi
  done
fi
[ $status -eq 0 ] && echo "secret scan: clean"
exit $status
