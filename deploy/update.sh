#!/bin/sh
# Install or update the running service from master on GitHub. Work in progress elsewhere never reaches it.
set -eu
app="$HOME/.local/opt/code-review"
[ -d "$app/.git" ] || git clone -q "$(git -C "$(dirname "$0")" remote get-url origin)" "$app"
git -C "$app" fetch -q origin master
git -C "$app" checkout -q --force --detach origin/master
(cd "$app" && uv sync -q --locked --no-dev)
unit="$HOME/.config/systemd/user/code-review.service"
# A reload briefly holds up everything that asks systemd something, such as Switchboard, so only when it is needed.
if ! cmp -s "$app/deploy/code-review.service" "$unit"; then
    mkdir -p "$(dirname "$unit")"
    cp "$app/deploy/code-review.service" "$unit"
    systemctl --user daemon-reload
    systemctl --user enable -q --no-reload code-review.service
fi
systemctl --user restart code-review.service
echo "running $(git -C "$app" rev-parse --short HEAD)"
