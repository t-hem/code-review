#!/bin/sh
# Stop direct pushes to the base branch from one checkout: install-hook.sh <checkout>
set -eu
hook="$(git -C "$1" rev-parse --path-format=absolute --git-path hooks)/pre-push"
if [ -e "$hook" ] && ! grep -q "code-review pre-push hook" "$hook"; then
    echo "$hook exists and isn't ours. Nothing was changed." >&2
    exit 1
fi
mkdir -p "$(dirname "$hook")"
cp "$(dirname "$0")/pre-push" "$hook"
chmod +x "$hook"
echo "installed $hook"
