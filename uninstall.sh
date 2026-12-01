#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$HOME/.local/libexec/kde-inhibit-power"
UNIT_FILE="$HOME/.config/systemd/user/kde-inhibit-power.service"

systemctl --user disable --now kde-inhibit-power.service 2>/dev/null || true
rm -f "$UNIT_FILE"
rm -rf "$APP_DIR"
systemctl --user daemon-reload

echo "Removed the daemon and user service. Your config was left untouched at:"
echo "$HOME/.config/kde-inhibit-power/config.toml"
