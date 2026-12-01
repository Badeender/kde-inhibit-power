# KDE Inhibit Power

## What is this?

KDE Inhibit Power is a small helper that automatically changes your computer's power mode when apps ask KDE to keep the computer awake.

For example, you can make your computer use **Performance** while a game is running, or **Power Saver** while Folding@home is working. When the app stops asking KDE to stay awake, the helper releases the power-mode override and lets your normal settings take over.

It can also change your **GPU power profile** through [LACT](https://github.com/ilya-zlobintsev/LACT), if LACT is installed and configured. That part is optional.

You choose the rules in a simple text configuration file. The program does not magically know what counts as a game or a video: it matches the application name and reason text that each app sends to KDE.

## Compatibility

**Bazzite with KDE Plasma is the only distribution tested so far, and it works.** Everything else in this section is an estimate based on the desktop, packages and power-management services available on each distribution. These platforms have **not** been tested by this project.

### What the program needs

This program is not a generic Linux power manager. It relies on all of the following:

- **KDE Plasma and PowerDevil**, because it listens to KDE's active "keep awake" requests (also called inhibitions). Other desktop environments do not provide the PowerDevil interface it watches.
- **A Power Profiles D-Bus service** that supports `HoldProfile` and `ReleaseProfile`. The current code connects to the older D-Bus name `net.hadess.PowerProfiles` at `/net/hadess/PowerProfiles`.
- **Python 3.11 or newer**, with `dbus-python` and PyGObject available to the system Python.
- **systemd user services**, because the installer installs and starts a per-user systemd service.

There is one important version detail: upstream `power-profiles-daemon` moved to the newer D-Bus name `org.freedesktop.UPower.PowerProfiles` in version 0.20. The old name was still supported in version 0.21, but its availability in later versions should not be assumed. Recent `tuned-ppd` releases (2.25 and newer) export both the newer name and the older compatibility name, so **`tuned-ppd` 2.25+ is the safest power-profile backend for newer distributions with this version of KDE Inhibit Power**.

You can check whether the required legacy interface is available with:

```bash
busctl --system introspect net.hadess.PowerProfiles /net/hadess/PowerProfiles
```

The output should include `HoldProfile` and `ReleaseProfile`. If that service or those methods are missing, this version of KDE Inhibit Power will not be able to change the regular power profile, even if KDE Plasma itself is installed.

### Distribution estimates

| Distribution | Status | Estimate |
|---|---|---|
| **Bazzite (KDE)** | **Tested — working** | The only confirmed working distribution so far. |
| **Fedora KDE Spin** | Untested — likely compatible | Fedora moved its KDE power-profile integration to TuneD/`tuned-ppd`. That is a good match for the D-Bus interface this program needs. |
| **Kubuntu** | Untested — likely compatible | Kubuntu includes KDE PowerDevil. Older releases such as 24.04 shipped `power-profiles-daemon` 0.21, which retained the legacy D-Bus name. On newer releases, use `tuned-ppd` 2.25+ or first check that the legacy interface above is present. |
| **Debian with KDE Plasma** | Untested — likely compatible | Debian provides PowerDevil and `tuned-ppd` in its package repositories. Debian 13 (Trixie) has `tuned-ppd` 2.25.1, which is new enough to provide the legacy compatibility name. |
| **Linux Mint** | Not compatible by default | The official Linux Mint editions use Cinnamon, MATE or Xfce, not KDE Plasma. This program depends on PowerDevil, so it will not work on a standard Mint installation. It might be possible after manually installing KDE Plasma and a compatible power-profile service, but that setup is untested. |
| **SteamOS** | Unlikely to work out of the box | SteamOS has a KDE Plasma desktop, but its power management is integrated with SteamOS/Steam rather than a typical desktop Linux setup. Valve also removed Desktop Mode's prompt to install `power-profiles-daemon`. The required D-Bus power-profile service may therefore be missing, and adding another power manager could conflict with SteamOS's own controls. Not tested; not recommended without further investigation. |
| **Arch Linux and derivatives** | Untested — likely compatible | Arch provides both PowerDevil and `tuned-ppd` packages. Installing KDE Plasma plus `tuned-ppd` 2.25+ should provide the expected interfaces. Derivatives can differ in their defaults; this estimate assumes a systemd-based installation. |

**Important:** "Likely compatible" does not mean tested. The distribution's default power-profile service, its version, and whether it exposes the legacy D-Bus name matter just as much as the KDE version. LACT is separate and only needed for GPU profile switching.

Sources used for these estimates: [PowerDevil](https://github.com/KDE/powerdevil), the [Power Profiles D-Bus API](https://upower.pages.freedesktop.org/power-profiles-daemon/gdbus-org.freedesktop.UPower.PowerProfiles.html), [Fedora's TuneD default change](https://fedoraproject.org/wiki/Changes/TunedAsTheDefaultPowerProfileManagementDaemon), the [Debian `tuned-ppd` package](https://packages.debian.org/trixie/tuned-ppd), the [Arch `tuned-ppd` package](https://archlinux.org/packages/extra/any/tuned-ppd/), the [Linux Mint edition guide](https://linuxmint-installation-guide.readthedocs.io/en/latest/choose.html), and [Valve's SteamOS Desktop Mode update note](https://store.steampowered.com/news/posts/?enddate=1747876788&feed=steam_community_announcements).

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
- The Power Profiles `HoldProfile` API accepts only `performance` and `power-saver`. Use `none` to release this daemon's hold and leave the user's base profile untouched.
- A manual power-profile change cancels power-profile holds. The daemon respects that choice until all current inhibitions clear. LACT profile holds are independent.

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

Inspect the power-profile service:

```bash
busctl --system introspect net.hadess.PowerProfiles /net/hadess/PowerProfiles
```

For LACT, check the daemon and socket:

```bash
systemctl status lactd
ls -l /run/lactd.sock
```

## Test without changing power profiles

Stop the service and run dry-run mode:

```bash
systemctl --user stop kde-inhibit-power.service
~/.local/libexec/kde-inhibit-power/daemon.py --dry-run --debug
```

Use `Ctrl+C` to exit, then start the service again:

```bash
systemctl --user start kde-inhibit-power.service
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
