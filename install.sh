#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$HOME/.local/libexec/kde-inhibit-power"
CONFIG_DIR="$HOME/.config/kde-inhibit-power"
UNIT_DIR="$HOME/.config/systemd/user"

install -d -m 0755 "$APP_DIR" "$CONFIG_DIR" "$UNIT_DIR"
install -m 0755 "$ROOT/daemon.py" "$APP_DIR/daemon.py"
install -m 0644 "$ROOT/kde-inhibit-power.service" "$UNIT_DIR/kde-inhibit-power.service"

if [[ ! -e "$CONFIG_DIR/config.toml" ]]; then
    install -m 0644 "$ROOT/config.toml" "$CONFIG_DIR/config.toml"
    echo "Installed example config at $CONFIG_DIR/config.toml"
else
    echo "Kept existing config at $CONFIG_DIR/config.toml"
    echo "To enable the LACT mappings from this release, merge the lact_profile entries from $ROOT/config.toml."
fi

/usr/bin/python3 "$APP_DIR/daemon.py" --config "$CONFIG_DIR/config.toml" --check-config
systemctl --user daemon-reload
systemctl --user enable --now kde-inhibit-power.service

echo
echo "Installed and started kde-inhibit-power.service."
echo "Edit: $CONFIG_DIR/config.toml"
echo "After editing: systemctl --user restart kde-inhibit-power.service"
echo "Logs: journalctl --user -u kde-inhibit-power.service -f"
