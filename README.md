# KDE Inhibit Power

An event-driven daemon for KDE Plasma on Bazzite. It reads active KDE PowerDevil inhibitions, evaluates a TOML rule file, and can temporarily request:

- a regular power profile through `tuned-ppd`'s Power Profiles D-Bus API;
- an optional GPU profile through LACT's Unix-socket JSON API.

The two profile backends are independent. Existing rules and configurations that do not specify `lact_profile` continue to control only the regular power profile.

## Install

Extract the archive, open a terminal in the extracted directory, and run:

```bash
./install.sh
```

The installer uses the existing system Python and D-Bus/GLib modules used by `tuned-ppd`. The LACT integration uses Python's standard library; it does not add a Python package dependency. The installer creates a user-level systemd service and starts it.

The installer intentionally keeps an existing config file. To use the example/current config shipped in this archive, copy it into place before restarting:

```bash
install -Dm0644 ./config.toml ~/.config/kde-inhibit-power/config.toml
systemctl --user restart kde-inhibit-power.service
```

## Configure

Edit `~/.config/kde-inhibit-power/config.toml`, then restart the service:

```bash
systemctl --user restart kde-inhibit-power.service
```

A rule may specify `lact_profile` in addition to its required regular `profile`:

```toml
[[reason_rules]]
name = "Game"
match = "game"
match_type = "contains"
profile = "performance"
lact_profile = "gaming"
priority = 100
```

`lact_profile` is optional and must be set on an individual application or reason rule. LACT profile names are passed through exactly as written (including capitalization). A rule without `lact_profile` does not request a LACT profile; if the daemon previously held one, it releases that hold. There is no global/default LACT profile.

The shipped config maps Folding@home to `power-saver` / `powersave`, game reasons to `performance` / `gaming`, and video playback to `power-saver` without a LACT override.

### Evaluation order

1. Find all matching application rules across all active inhibitions. If any match, reason rules are ignored.
2. Otherwise, find matching reason rules.
3. Otherwise, use `default_profile`, but only while at least one inhibition is active.
4. With no active inhibitions, release this daemon's regular and LACT holds.

Within the selected rule category, the highest rule `priority` wins. `profile_priority` breaks ties; if still tied, the earlier rule in the TOML file wins.

`match_type` supports case-insensitive `exact`, `contains`, and shell-style `glob` matching.

## Optional LACT integration

The daemon uses LACT's temporary `hold_profile` and `release_profile` API. It keeps the Unix-socket connection open while a hold is active; releasing the hold (or disconnecting) restores the previous LACT profile. LACT 0.9.1 or newer is required.

The daemon searches `/run/lactd.sock` and, for non-root users, `/run/user/<uid>/lactd.sock`. Set `LACT_DAEMON_SOCKET_PATH` to override the socket path. LACT is optional: if unavailable, regular TuneD profiles continue to work and the daemon retries while a matching rule requests a LACT profile.

## Important limitations

- PowerDevil's `who` value is an application-supplied string and `why` is free-form text. Neither is a verified process identity or standardized activity category.
- The `what` field describes what the inhibition blocks (for example, idle or sleep); it is not a game/video category.
- `tuned-ppd`'s `HoldProfile` accepts only `performance` and `power-saver`. Use `none` to release this daemon's hold and leave the user's base profile untouched.
- A manual power-profile change cancels TuneD profile holds. The daemon respects that choice until all current inhibitions clear. LACT profile holds are independent.

## Observe actual KDE values

Follow the service log:

```bash
journalctl --user -u kde-inhibit-power.service -f
```

Inspect PowerDevil's D-Bus interface:

```bash
busctl --user introspect org.kde.Solid.PowerManagement /org/kde/Solid/PowerManagement/PolicyAgent
busctl --user get-property org.kde.Solid.PowerManagement /org/kde/Solid/PowerManagement/PolicyAgent org.kde.Solid.PowerManagement.PolicyAgent ActiveInhibitions
```

## Test without changing power profiles

Stop the service and run dry-run mode:

```bash
systemctl --user stop kde-inhibit-power.service
~/.local/libexec/kde-inhibit-power/daemon.py --dry-run --debug
```

Validate the configuration without starting the daemon:

```bash
~/.local/libexec/kde-inhibit-power/daemon.py --check-config
```

## Remove

From the extracted project directory:

```bash
./uninstall.sh
```

The uninstall script removes the daemon and service but leaves your TOML config in place.

## Development

The daemon uses Python 3.11 or newer. D-Bus runtime dependencies (`dbus-python` and PyGObject) are imported only when the service starts; configuration validation and unit tests do not require them.

Run tests and validate the shipped config:

```bash
python3 -m unittest discover -s tests -v
python3 daemon.py --config config.toml --check-config
```
