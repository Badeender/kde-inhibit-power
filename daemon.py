#!/usr/bin/python3
"""Rule-based KDE PowerDevil inhibition -> TuneD and optional LACT holds."""
from __future__ import annotations

import argparse
import fnmatch
import json
import logging
import os
import signal
import socket
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Loaded only when the daemon actually starts, so --check-config also works on
# machines where the D-Bus Python bindings are not installed.
dbus = None
DBusGMainLoop = None
GLib = None

LOG = logging.getLogger("kde-inhibit-power")

# PowerDevil (session bus)
PD_SERVICE = "org.kde.Solid.PowerManagement"
PD_PATH = "/org/kde/Solid/PowerManagement/PolicyAgent"
PD_IFACE = "org.kde.Solid.PowerManagement.PolicyAgent"
DBUS_PROPERTIES = "org.freedesktop.DBus.Properties"
DBUS_DAEMON = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"

# tuned-ppd / Power Profiles compatibility API (system bus)
PP_SERVICE = "net.hadess.PowerProfiles"
PP_PATH = "/net/hadess/PowerProfiles"
PP_IFACE = "net.hadess.PowerProfiles"

ALLOWED_PROFILES = {"performance", "power-saver", "none"}
PROFILE_PRIORITY_DEFAULTS = {"performance": 20, "power-saver": 10, "none": 0}


@dataclass(frozen=True)
class Inhibition:
    what: str
    who: str
    why: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.what, self.who, self.why)


@dataclass(frozen=True)
class Rule:
    label: str
    match: str
    match_type: str
    profile: str
    priority: int
    order: int
    lact_profile: str | None = None

    def matches(self, value: str) -> bool:
        candidate = value.casefold()
        pattern = self.match.casefold()
        if self.match_type == "exact":
            return candidate == pattern
        if self.match_type == "contains":
            return pattern in candidate
        if self.match_type == "glob":
            return fnmatch.fnmatchcase(candidate, pattern)
        return False


@dataclass(frozen=True)
class Decision:
    profile: str
    source: str
    rule_label: str
    matched_value: str
    lact_profile: str | None = None


@dataclass(frozen=True)
class Config:
    default_profile: str
    profile_priority: dict[str, int]
    application_rules: tuple[Rule, ...]
    reason_rules: tuple[Rule, ...]


def default_config_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return config_home / "kde-inhibit-power" / "config.toml"


def load_dbus_dependencies() -> None:
    global dbus, DBusGMainLoop, GLib
    try:
        import dbus as dbus_module
        from dbus.mainloop.glib import DBusGMainLoop as mainloop_class
        from gi.repository import GLib as glib_module
    except ImportError as exc:
        raise RuntimeError(
            "The system Python is missing dbus-python or PyGObject. On Bazzite, "
            "these should be present because tuned-ppd uses them; run this daemon "
            "with /usr/bin/python3."
        ) from exc
    dbus = dbus_module
    DBusGMainLoop = mainloop_class
    GLib = glib_module


def _validate_profile(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    profile = value.strip().lower()
    if profile == "balanced":
        raise ValueError(
            f"{field}='balanced' is not supported by tuned-ppd HoldProfile. "
            "Use 'none' to release this daemon's hold and leave the base profile alone."
        )
    if profile not in ALLOWED_PROFILES:
        raise ValueError(
            f"{field} must be one of: performance, power-saver, none (got {value!r})"
        )
    return profile


def _validate_lact_profile(value: Any, field: str) -> str | None:
    """Validate an optional LACT profile name without changing its case."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string when specified")
    # LACT profile names are user-defined and may be case-sensitive.
    return value.strip()


def _load_rules(raw_rules: Any, section: str) -> tuple[Rule, ...]:
    if not isinstance(raw_rules, list):
        raise ValueError(f"{section} must be an array of tables")

    rules: list[Rule] = []
    for index, item in enumerate(raw_rules, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"{section}[{index}] must be a table")
        match = item.get("match")
        if not isinstance(match, str) or not match:
            raise ValueError(f"{section}[{index}].match must be a non-empty string")
        match_type = item.get("match_type", "exact")
        if match_type not in {"exact", "contains", "glob"}:
            raise ValueError(
                f"{section}[{index}].match_type must be exact, contains, or glob"
            )
        profile = _validate_profile(item.get("profile"), f"{section}[{index}].profile")
        lact_profile = _validate_lact_profile(
            item.get("lact_profile"), f"{section}[{index}].lact_profile"
        )
        priority = item.get("priority", 0)
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValueError(f"{section}[{index}].priority must be an integer")
        label = item.get("name", f"{section} #{index}: {match}")
        if not isinstance(label, str) or not label:
            raise ValueError(f"{section}[{index}].name must be a non-empty string")
        rules.append(
            Rule(
                label=label,
                match=match,
                match_type=match_type,
                profile=profile,
                priority=priority,
                order=index,
                lact_profile=lact_profile,
            )
        )
    return tuple(rules)


def load_config(path: Path) -> Config:
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError as exc:
        raise ValueError(f"Configuration file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Invalid TOML in {path}: {exc}") from exc

    default_profile = _validate_profile(raw.get("default_profile", "none"), "default_profile")

    priorities_raw = raw.get("profile_priority", {})
    if not isinstance(priorities_raw, dict):
        raise ValueError("[profile_priority] must be a table")
    priorities = dict(PROFILE_PRIORITY_DEFAULTS)
    for name, value in priorities_raw.items():
        profile = _validate_profile(name, f"profile_priority key {name!r}")
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"profile_priority.{name} must be an integer")
        priorities[profile] = value

    return Config(
        default_profile=default_profile,
        profile_priority=priorities,
        application_rules=_load_rules(raw.get("application_rules", []), "application_rules"),
        reason_rules=_load_rules(raw.get("reason_rules", []), "reason_rules"),
    )


def _select_from_rules(
    inhibitions: tuple[Inhibition, ...], rules: tuple[Rule, ...], source: str,
    priorities: dict[str, int],
) -> Decision | None:
    # Higher rule priority wins; profile priority breaks ties; config order is final tie-break.
    candidates: list[tuple[tuple[int, int, int, int], Decision]] = []
    for rule in rules:
        for inhibition_index, inhibition in enumerate(inhibitions):
            value = inhibition.who if source == "application" else inhibition.why
            if rule.matches(value):
                rank = (
                    rule.priority,
                    priorities.get(rule.profile, 0),
                    -rule.order,
                    -inhibition_index,
                )
                candidates.append(
                    (
                        rank,
                        Decision(
                            profile=rule.profile,
                            source=source,
                            rule_label=rule.label,
                            matched_value=value,
                            lact_profile=rule.lact_profile,
                        ),
                    )
                )
    if not candidates:
        return None
    return max(candidates, key=lambda candidate: candidate[0])[1]


def choose_decision(inhibitions: tuple[Inhibition, ...], config: Config) -> Decision | None:
    """Return None with no inhibitions; otherwise application > reason > default."""
    if not inhibitions:
        return None

    decision = _select_from_rules(
        inhibitions, config.application_rules, "application", config.profile_priority
    )
    if decision is not None:
        return decision

    decision = _select_from_rules(
        inhibitions, config.reason_rules, "reason", config.profile_priority
    )
    if decision is not None:
        return decision

    return Decision(
        profile=config.default_profile,
        source="default",
        rule_label="default_profile",
        matched_value="",
    )


class LactAPIError(RuntimeError):
    """A valid LACT socket response reported an API-level error."""


class LactClient:
    """Small persistent client for LACT's newline-delimited JSON socket API.

    LACT ties temporary profile holds to the lifetime of the client connection,
    so this socket must remain open for as long as a hold is active.
    """

    SOCKET_TIMEOUT_SECONDS = 3.0
    MAX_RESPONSE_BYTES = 1024 * 1024

    def __init__(self) -> None:
        self.sock: socket.socket | None = None
        self.receive_buffer = bytearray()
        self.socket_path: str | None = None

    @staticmethod
    def _candidate_paths() -> tuple[str, ...]:
        configured = os.environ.get("LACT_DAEMON_SOCKET_PATH")
        if configured:
            return (configured,)

        paths = ["/run/lactd.sock"]
        if hasattr(os, "getuid") and os.getuid() != 0:
            paths.append(f"/run/user/{os.getuid()}/lactd.sock")
        return tuple(paths)

    @property
    def connected(self) -> bool:
        return self.sock is not None

    def connect(self) -> None:
        if self.sock is not None:
            return

        errors: list[str] = []
        for path in self._candidate_paths():
            candidate = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            candidate.settimeout(self.SOCKET_TIMEOUT_SECONDS)
            try:
                candidate.connect(path)
            except OSError as exc:
                errors.append(f"{path}: {exc}")
                candidate.close()
                continue
            self.sock = candidate
            self.socket_path = path
            self.receive_buffer.clear()
            LOG.info("Connected to LACT daemon at %s", path)
            return

        detail = "; ".join(errors) if errors else "no socket path configured"
        raise OSError(f"Could not connect to LACT daemon ({detail})")

    def _read_response_line(self) -> bytes:
        assert self.sock is not None
        while b"\n" not in self.receive_buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("LACT closed the socket connection")
            self.receive_buffer.extend(chunk)
            if len(self.receive_buffer) > self.MAX_RESPONSE_BYTES:
                raise ValueError("LACT response exceeded 1 MiB")

        line_end = self.receive_buffer.index(b"\n")
        line = bytes(self.receive_buffer[:line_end])
        del self.receive_buffer[: line_end + 1]
        return line

    def request(self, command: str, args: dict[str, Any]) -> Any:
        self.connect()
        assert self.sock is not None
        request = json.dumps(
            {"command": command, "args": args}, separators=(",", ":")
        ).encode("utf-8") + b"\n"
        self.sock.sendall(request)
        response_line = self._read_response_line()
        try:
            response = json.loads(response_line)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid JSON response from LACT: {exc}") from exc
        if not isinstance(response, dict):
            raise ValueError("LACT returned a non-object response")
        if response.get("status") != "ok":
            detail = response.get("error") or response.get("message") or response
            raise LactAPIError(f"LACT {command} failed: {detail}")
        return response.get("data")

    def hold_profile(self, name: str) -> int:
        data = self.request("hold_profile", {"name": name})
        # Current LACT returns the cookie directly as `data`. Accept an object
        # wrapper as well for forward compatibility with alternate API builds.
        if isinstance(data, dict):
            data = data.get("cookie")
        if isinstance(data, bool) or not isinstance(data, int) or data < 0:
            raise ValueError(f"LACT returned an invalid hold cookie: {data!r}")
        return data

    def release_profile(self, cookie: int) -> None:
        self.request("release_profile", {"cookie": cookie})

    def close(self) -> None:
        sock, self.sock = self.sock, None
        self.socket_path = None
        self.receive_buffer.clear()
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()


def _to_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def parse_active_inhibitions(rows: Any) -> tuple[Inhibition, ...]:
    """Parse PolicyAgentInhibition D-Bus structs: (what, who, why, mode, flags)."""
    parsed: list[Inhibition] = []
    for row in rows:
        try:
            if len(row) >= 5:
                what, who, why = row[0], row[1], row[2]
            elif len(row) >= 3:
                # Defensive compatibility with a shortened tuple representation.
                what, who, why = row[0], row[1], row[2]
            elif len(row) == 2:
                # Older ListInhibitions API returns [who, why].
                what, who, why = "", row[0], row[1]
            else:
                LOG.warning("Ignoring unexpected inhibition row: %r", row)
                continue
            parsed.append(Inhibition(_to_text(what), _to_text(who), _to_text(why)))
        except (TypeError, IndexError):
            LOG.warning("Ignoring malformed inhibition row: %r", row)
    return tuple(parsed)


class Daemon:
    def __init__(self, config: Config, dry_run: bool = False) -> None:
        self.config = config
        self.dry_run = dry_run
        self.session_bus: dbus.Bus | None = None
        self.system_bus: dbus.Bus | None = None
        self.loop = GLib.MainLoop()
        self.inhibitions: tuple[Inhibition, ...] = ()
        self.last_fingerprint: tuple[tuple[str, str, str], ...] | None = None
        self.hold_cookie: int | None = None
        self.held_profile: str | None = None
        self.expected_release_cookies: set[int] = set()
        self.manual_override = False
        self.refresh_scheduled = False
        self.profile_service_available = False
        self.dry_run_profile: str | None = None

        # LACT is an independent, optional backend. It is only contacted when
        # the winning rule explicitly specifies lact_profile.
        self.lact_client: LactClient | None = None
        self.lact_hold_cookie: int | None = None
        self.lact_held_profile: str | None = None
        self.lact_desired_profile: str | None = None
        self.lact_retry_source: int | None = None
        self.lact_io_watch: int | None = None
        self.lact_unavailable_logged = False
        self.dry_run_lact_profile: str | None = None

    def start(self) -> None:
        assert DBusGMainLoop is not None and GLib is not None and dbus is not None
        DBusGMainLoop(set_as_default=True)
        self.session_bus = dbus.SessionBus()
        self.system_bus = dbus.SystemBus()

        # Observe PowerDevil's current and legacy change notifications.
        self.session_bus.add_signal_receiver(
            self.on_powerdevil_properties_changed,
            signal_name="PropertiesChanged",
            dbus_interface=DBUS_PROPERTIES,
            bus_name=PD_SERVICE,
            path=PD_PATH,
            arg0=PD_IFACE,
        )
        self.session_bus.add_signal_receiver(
            self.on_legacy_inhibitions_changed,
            signal_name="InhibitionsChanged",
            dbus_interface=PD_IFACE,
            bus_name=PD_SERVICE,
            path=PD_PATH,
        )
        self.session_bus.add_signal_receiver(
            self.on_powerdevil_owner_changed,
            signal_name="NameOwnerChanged",
            dbus_interface=DBUS_DAEMON,
            bus_name=DBUS_DAEMON,
            path=DBUS_PATH,
            arg0=PD_SERVICE,
        )

        # tuned-ppd announces when one of the profile holds is released. A manual
        # profile selection cancels all holds, and this lets us respect that choice.
        self.system_bus.add_signal_receiver(
            self.on_profile_released,
            signal_name="ProfileReleased",
            dbus_interface=PP_IFACE,
            bus_name=PP_SERVICE,
            path=PP_PATH,
        )
        self.system_bus.add_signal_receiver(
            self.on_profile_service_owner_changed,
            signal_name="NameOwnerChanged",
            dbus_interface=DBUS_DAEMON,
            bus_name=DBUS_DAEMON,
            path=DBUS_PATH,
            arg0=PP_SERVICE,
        )

        self.profile_service_available = self._has_owner(self.system_bus, PP_SERVICE)
        LOG.info("Started; tuned-ppd available: %s", self.profile_service_available)
        self.refresh_inhibitions()

        signal.signal(signal.SIGTERM, self._signal_stop)
        signal.signal(signal.SIGINT, self._signal_stop)
        self.loop.run()

    @staticmethod
    def _has_owner(bus: dbus.Bus, service: str) -> bool:
        try:
            daemon = dbus.Interface(
                bus.get_object(DBUS_DAEMON, DBUS_PATH), DBUS_DAEMON
            )
            return bool(str(daemon.GetNameOwner(service)))
        except dbus.DBusException:
            return False

    def _schedule_refresh(self) -> None:
        if not self.refresh_scheduled:
            self.refresh_scheduled = True
            GLib.idle_add(self._run_scheduled_refresh)

    def _run_scheduled_refresh(self) -> bool:
        self.refresh_scheduled = False
        self.refresh_inhibitions()
        return GLib.SOURCE_REMOVE

    def on_powerdevil_properties_changed(
        self, interface_name: str, changed: Any, invalidated: Any
    ) -> None:
        if str(interface_name) != PD_IFACE:
            return
        if "ActiveInhibitions" in changed or "ActiveInhibitions" in invalidated:
            self._schedule_refresh()

    def on_legacy_inhibitions_changed(self, *_args: Any) -> None:
        # Older PowerDevil API; re-query the whole list instead of parsing deltas.
        self._schedule_refresh()

    def on_powerdevil_owner_changed(
        self, _name: str, _old_owner: str, new_owner: str
    ) -> None:
        if not str(new_owner):
            LOG.warning("PowerDevil disappeared; releasing our hold until it returns")
            # Service disappearance is not proof that the inhibitions actually
            # cleared. In particular, preserve a manual-override latch across a
            # PowerDevil restart; clear it only after a successful empty query.
            self.inhibitions = ()
            self.last_fingerprint = None
            self._set_profile("none", "PowerDevil unavailable")
            self._set_lact_profile(None, "PowerDevil unavailable")
        else:
            LOG.info("PowerDevil appeared; refreshing inhibition state")
            self._schedule_refresh()

    def on_profile_service_owner_changed(
        self, _name: str, _old_owner: str, new_owner: str
    ) -> None:
        if not str(new_owner):
            LOG.warning("tuned-ppd disappeared; its holds are no longer available")
            self.profile_service_available = False
            self.hold_cookie = None
            self.held_profile = None
        else:
            LOG.info("tuned-ppd appeared; profile holds are available again")
            self.profile_service_available = True
            self._schedule_refresh()

    def on_profile_released(self, cookie: Any) -> None:
        released = int(cookie)
        if released in self.expected_release_cookies:
            self.expected_release_cookies.discard(released)
            return
        if self.hold_cookie == released:
            self.hold_cookie = None
            self.held_profile = None
            self.manual_override = True
            LOG.warning(
                "Our profile hold was cancelled outside this daemon; respecting the "
                "manual profile choice until all current inhibitions clear"
            )

    def _read_inhibitions(self) -> tuple[Inhibition, ...]:
        assert self.session_bus is not None
        obj = self.session_bus.get_object(PD_SERVICE, PD_PATH)
        properties = dbus.Interface(obj, DBUS_PROPERTIES)
        try:
            rows = properties.Get(PD_IFACE, "ActiveInhibitions")
            return parse_active_inhibitions(rows)
        except dbus.DBusException as property_error:
            LOG.debug("ActiveInhibitions property unavailable: %s", property_error)

        # Compatibility path for PowerDevil versions that only expose the old method.
        policy = dbus.Interface(obj, PD_IFACE)
        try:
            rows = policy.ListInhibitions()
            return parse_active_inhibitions(rows)
        except dbus.DBusException as method_error:
            raise RuntimeError(
                "PowerDevil exposes neither ActiveInhibitions nor ListInhibitions: "
                f"{method_error}"
            ) from method_error

    def refresh_inhibitions(self) -> None:
        try:
            current = self._read_inhibitions()
        except (dbus.DBusException, RuntimeError) as exc:
            LOG.warning("Could not read PowerDevil inhibitions: %s", exc)
            return

        fingerprint = tuple(sorted(item.key for item in current))
        if fingerprint != self.last_fingerprint:
            self.last_fingerprint = fingerprint
            self.inhibitions = current
            LOG.info("Active inhibitions: %d", len(current))
            for item in current:
                LOG.info("  who=%r why=%r what=%r", item.who, item.why, item.what)
        else:
            self.inhibitions = current
        self._evaluate()

    def _evaluate(self) -> None:
        decision = choose_decision(self.inhibitions, self.config)
        if decision is None:
            if self.manual_override:
                LOG.info("All inhibitions cleared; automatic profile handling re-armed")
            self.manual_override = False
            self._set_profile("none", "no active inhibitions")
            self._set_lact_profile(None, "no active inhibitions")
            return

        reason = f"{decision.source}: {decision.rule_label}"
        LOG.info(
            "Decision: source=%s rule=%r profile=%s lact_profile=%r matched=%r inhibitions=%d",
            decision.source,
            decision.rule_label,
            decision.profile,
            decision.lact_profile,
            decision.matched_value,
            len(self.inhibitions),
        )

        # Keep the two backends independent: a TuneD manual override must not
        # prevent a rule explicitly requesting a LACT profile from applying.
        self._set_lact_profile(decision.lact_profile, reason)

        if self.manual_override:
            LOG.info("Manual TuneD override is active; leaving the user's power profile untouched")
            return

        self._set_profile(decision.profile, reason)

    def _profile_interface(self) -> Any:
        assert self.system_bus is not None
        obj = self.system_bus.get_object(PP_SERVICE, PP_PATH)
        return dbus.Interface(obj, PP_IFACE)

    def _release_our_hold(self, reason: str) -> None:
        if self.hold_cookie is None:
            return
        cookie = self.hold_cookie
        self.hold_cookie = None
        self.held_profile = None
        if not self.profile_service_available:
            return
        self.expected_release_cookies.add(cookie)
        try:
            self._profile_interface().ReleaseProfile(dbus.UInt32(cookie), timeout=5)
            LOG.info("Released our profile hold (%s)", reason)
        except dbus.DBusException as exc:
            self.expected_release_cookies.discard(cookie)
            LOG.debug("Profile hold %d was already gone or could not be released: %s", cookie, exc)

    def _set_profile(self, profile: str, reason: str) -> None:
        if self.dry_run:
            if profile == "none":
                if self.dry_run_profile is not None:
                    LOG.info("DRY RUN: would release %s hold (%s)", self.dry_run_profile, reason)
                    self.dry_run_profile = None
            elif self.dry_run_profile != profile:
                if self.dry_run_profile is None:
                    LOG.info("DRY RUN: would hold %s (%s)", profile, reason)
                else:
                    LOG.info("DRY RUN: would replace %s hold with %s (%s)", self.dry_run_profile, profile, reason)
                self.dry_run_profile = profile
            return

        if profile == "none":
            self._release_our_hold(reason)
            return
        if self.hold_cookie is not None and self.held_profile == profile:
            return
        if not self.profile_service_available:
            LOG.warning("Cannot request %s: tuned-ppd is not available", profile)
            return

        self._release_our_hold("replacing it with a different rule")
        try:
            cookie = self._profile_interface().HoldProfile(
                dbus.String(profile),
                dbus.String(f"KDE inhibition rule: {reason}"),
                dbus.String("kde-inhibit-power"),
                timeout=5,
            )
            self.hold_cookie = int(cookie)
            self.held_profile = profile
            LOG.info("Held power profile %s (cookie %d)", profile, self.hold_cookie)
        except dbus.DBusException as exc:
            LOG.error("Could not hold power profile %s: %s", profile, exc)

    def _cancel_lact_retry(self) -> None:
        if self.lact_retry_source is not None and GLib is not None:
            try:
                GLib.source_remove(self.lact_retry_source)
            except Exception:
                pass
        self.lact_retry_source = None

    def _schedule_lact_retry(self) -> None:
        if (
            self.dry_run
            or self.lact_desired_profile is None
            or self.lact_retry_source is not None
            or GLib is None
        ):
            return
        # LACT is optional and may be started after this user service. Retry
        # only while a rule actively requests a profile, not continuously.
        self.lact_retry_source = GLib.timeout_add_seconds(30, self._retry_lact_profile)

    def _retry_lact_profile(self) -> bool:
        self.lact_retry_source = None
        if self.lact_desired_profile is not None:
            self._try_apply_lact_profile()
        return GLib.SOURCE_REMOVE

    def _watch_lact_socket(self) -> None:
        if self.lact_io_watch is not None or GLib is None or self.lact_client is None:
            return
        sock = getattr(self.lact_client, "sock", None)
        if sock is None:
            return
        try:
            conditions = GLib.IO_HUP | GLib.IO_ERR
            if hasattr(GLib, "IO_NVAL"):
                conditions |= GLib.IO_NVAL
            self.lact_io_watch = GLib.io_add_watch(
                sock.fileno(), conditions, self._on_lact_socket_event
            )
        except Exception as exc:
            # The socket itself remains usable even if this GLib build cannot
            # watch it; normal request failures still trigger reconnection.
            LOG.debug("Could not watch LACT socket for disconnects: %s", exc)

    def _on_lact_socket_event(self, _fd: int, condition: Any) -> bool:
        conditions = GLib.IO_HUP | GLib.IO_ERR
        if hasattr(GLib, "IO_NVAL"):
            conditions |= GLib.IO_NVAL
        if condition & conditions:
            self.lact_io_watch = None
            LOG.warning("LACT socket disconnected; its temporary hold was released")
            self._discard_lact_connection(remove_watch=False)
            self._schedule_lact_retry()
            return GLib.SOURCE_REMOVE
        return True

    def _discard_lact_connection(self, *, remove_watch: bool = True) -> None:
        if remove_watch and self.lact_io_watch is not None and GLib is not None:
            try:
                GLib.source_remove(self.lact_io_watch)
            except Exception:
                pass
        self.lact_io_watch = None
        client, self.lact_client = self.lact_client, None
        self.lact_hold_cookie = None
        self.lact_held_profile = None
        if client is not None:
            # Dropping this connection causes LACT to release any holds owned
            # by it, including cases where an explicit release failed.
            client.close()

    def _set_lact_profile(self, profile: str | None, reason: str) -> None:
        self.lact_desired_profile = profile

        if self.dry_run:
            if profile is None:
                if self.dry_run_lact_profile is not None:
                    LOG.info(
                        "DRY RUN: would release LACT %s hold (%s)",
                        self.dry_run_lact_profile,
                        reason,
                    )
                    self.dry_run_lact_profile = None
            elif self.dry_run_lact_profile != profile:
                if self.dry_run_lact_profile is None:
                    LOG.info("DRY RUN: would hold LACT profile %s (%s)", profile, reason)
                else:
                    LOG.info(
                        "DRY RUN: would replace LACT %s hold with %s (%s)",
                        self.dry_run_lact_profile,
                        profile,
                        reason,
                    )
                self.dry_run_lact_profile = profile
            return

        if profile is None:
            self._cancel_lact_retry()
            self._release_lact_hold(reason)
            return

        if self.lact_held_profile == profile and self.lact_hold_cookie is not None:
            self._cancel_lact_retry()
            return

        self._cancel_lact_retry()
        self._try_apply_lact_profile()

    def _try_apply_lact_profile(self) -> None:
        profile = self.lact_desired_profile
        if profile is None:
            return

        if self.lact_client is None:
            self.lact_client = LactClient()

        try:
            self.lact_client.connect()
            self._watch_lact_socket()
        except OSError as exc:
            if not self.lact_unavailable_logged:
                LOG.warning(
                    "LACT is unavailable or its socket is inaccessible (%s); "
                    "continuing with regular TuneD power profiles and retrying while needed",
                    exc,
                )
                self.lact_unavailable_logged = True
            self._discard_lact_connection()
            self._schedule_lact_retry()
            return

        old_cookie = self.lact_hold_cookie
        try:
            new_cookie = self.lact_client.hold_profile(profile)
        except LactAPIError as exc:
            # An API-level error usually means an unsupported LACT version or
            # an unknown profile name. Do not repeatedly hammer the socket.
            LOG.error("Could not hold LACT profile %r: %s", profile, exc)
            return
        except (OSError, ConnectionError, TimeoutError, ValueError) as exc:
            LOG.warning("LACT connection failed while requesting %r: %s", profile, exc)
            self._discard_lact_connection()
            self._schedule_lact_retry()
            return

        if old_cookie is not None:
            try:
                # Acquire first, then release the old cookie. LACT's last-write-
                # wins hold semantics avoid briefly restoring the base profile.
                assert self.lact_client is not None
                self.lact_client.release_profile(old_cookie)
            except (LactAPIError, OSError, ConnectionError, TimeoutError, ValueError) as exc:
                LOG.warning(
                    "Could not replace the previous LACT hold cleanly (%s); "
                    "dropping the connection so LACT releases its holds",
                    exc,
                )
                self._discard_lact_connection()
                self._schedule_lact_retry()
                return

        self.lact_hold_cookie = new_cookie
        self.lact_held_profile = profile
        self.lact_unavailable_logged = False
        LOG.info("Held LACT profile %s (cookie %d)", profile, new_cookie)

    def _release_lact_hold(self, reason: str) -> None:
        self._cancel_lact_retry()
        if self.lact_client is None:
            self.lact_hold_cookie = None
            self.lact_held_profile = None
            return

        cookie = self.lact_hold_cookie
        if cookie is not None and self.lact_client.connected:
            try:
                self.lact_client.release_profile(cookie)
                LOG.info("Released LACT profile hold (%s)", reason)
            except (LactAPIError, OSError, ConnectionError, TimeoutError, ValueError) as exc:
                LOG.debug(
                    "Could not explicitly release LACT hold %d; closing the connection "
                    "will release it automatically: %s",
                    cookie,
                    exc,
                )

        # LACT associates holds with the client connection. Closing after the
        # explicit release also guarantees cleanup if the request failed.
        self._discard_lact_connection()

    def _signal_stop(self, _signum: int, _frame: Any) -> None:
        GLib.idle_add(self._stop)

    def _stop(self) -> bool:
        LOG.info("Stopping; releasing our profile holds")
        self._release_our_hold("daemon stopping")
        self._set_lact_profile(None, "daemon stopping")
        self.loop.quit()
        return GLib.SOURCE_REMOVE


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=default_config_path())
    parser.add_argument(
        "--check-config", action="store_true", help="validate the config and exit"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="log decisions without changing power profiles"
    )
    parser.add_argument("--debug", action="store_true", help="enable debug logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        config = load_config(args.config)
    except ValueError as exc:
        LOG.error("%s", exc)
        return 2

    if args.check_config:
        print(f"Configuration OK: {args.config}")
        print(
            f"{len(config.application_rules)} application rules, "
            f"{len(config.reason_rules)} reason rules, "
            f"{sum(rule.lact_profile is not None for rule in (*config.application_rules, *config.reason_rules))} LACT-enabled rules, "
            f"default={config.default_profile}"
        )
        return 0

    try:
        load_dbus_dependencies()
        Daemon(config, dry_run=args.dry_run).start()
    except RuntimeError as exc:
        LOG.error("%s", exc)
        return 1
    except dbus.DBusException as exc:
        LOG.error("D-Bus startup failed: %s", exc)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
