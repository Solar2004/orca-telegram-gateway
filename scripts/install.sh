#!/bin/sh
# Install orca-tg for the current user: launcher in ~/.local/bin, config skeleton, systemd user unit.
set -eu
repo=$(cd "$(dirname "$0")/.." && pwd)
conf="${XDG_CONFIG_HOME:-$HOME/.config}/orca-telegram-gateway"
mkdir -p "$HOME/.local/bin" "$conf/secrets" "$HOME/.config/systemd/user"
chmod 700 "$conf" "$conf/secrets"
ln -sf "$repo/bin/orca-tg" "$HOME/.local/bin/orca-tg"
if [ ! -e "$conf/config.toml" ]; then
  cp "$repo/config.example.toml" "$conf/config.toml"
  echo "created $conf/config.toml – edit it"
fi
cp "$repo/systemd/orca-telegram-gateway.service" "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
echo "installed. Next: put tokens in $conf/secrets/<name>.token (chmod 600), edit config.toml, run 'orca-tg check',"
echo "then: systemctl --user enable --now orca-telegram-gateway"
