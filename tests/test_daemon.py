from __future__ import annotations

import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

PROJECT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("kde_inhibit_power_daemon", PROJECT / "daemon.py")
assert SPEC is not None and SPEC.loader is not None
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)


class FakeMainLoop:
    def run(self) -> None:
        pass

    def quit(self) -> None:
        pass


class FakeGLib:
    SOURCE_REMOVE = False
    scheduled: list[tuple[int, object]] = []

    @classmethod
    def MainLoop(cls) -> FakeMainLoop:
        return FakeMainLoop()

    @classmethod
    def timeout_add_seconds(cls, seconds: int, callback: object) -> int:
        source_id = len(cls.scheduled) + 1
        cls.scheduled.append((seconds, callback))
        return source_id

    @classmethod
    def source_remove(cls, source_id: int) -> bool:
        cls.scheduled = [item for item in cls.scheduled if item[0] != source_id]
        return True


class ConfigAndDecisionTests(unittest.TestCase):
    def test_current_config_assigns_requested_lact_profiles(self) -> None:
        config = module.load_config(PROJECT / "config.toml")
        inhibition = module.Inhibition("", "FAHClient", "Folding@home")
        decision = module.choose_decision((inhibition,), config)
        self.assertIsNotNone(decision)
        self.assertEqual(decision.profile, "power-saver")
        self.assertEqual(decision.lact_profile, "powersave")

        game = module.Inhibition("", "Some game", "game is running")
        decision = module.choose_decision((game,), config)
        self.assertIsNotNone(decision)
        self.assertEqual(decision.profile, "performance")
        self.assertEqual(decision.lact_profile, "gaming")

        video = module.Inhibition("", "Browser", "video playback")
        decision = module.choose_decision((video,), config)
        self.assertIsNotNone(decision)
        self.assertEqual(decision.lact_profile, None)

    def test_old_config_without_lact_profile_remains_valid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(
                'default_profile = "none"\n'
                '[[application_rules]]\n'
                'name = "Old rule"\n'
                'match = "App"\n'
                'profile = "power-saver"\n'
            )
            config = module.load_config(path)
        decision = module.choose_decision(
            (module.Inhibition("", "App", "reason"),), config
        )
        self.assertIsNotNone(decision)
        self.assertIsNone(decision.lact_profile)

    def test_invalid_empty_lact_profile_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(
                '[[application_rules]]\n'
                'name = "Bad rule"\n'
                'match = "App"\n'
                'profile = "power-saver"\n'
                'lact_profile = "   "\n'
            )
            with self.assertRaises(ValueError):
                module.load_config(path)


class LactSocketTests(unittest.TestCase):
    def test_hold_and_release_use_one_persistent_socket(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            socket_path = str(Path(directory) / "lactd.sock")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(socket_path)
            server.listen(1)
            received: list[dict[str, object]] = []

            def serve() -> None:
                connection, _ = server.accept()
                with connection:
                    reader = connection.makefile("rb")
                    for response_data in (4242, None):
                        line = reader.readline()
                        received.append(json.loads(line))
                        connection.sendall(
                            json.dumps({"status": "ok", "data": response_data}).encode()
                            + b"\n"
                        )

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            with mock.patch.dict(os.environ, {"LACT_DAEMON_SOCKET_PATH": socket_path}):
                client = module.LactClient()
                self.assertEqual(client.hold_profile("gaming"), 4242)
                client.release_profile(4242)
                client.close()
            thread.join(timeout=2)
            server.close()

            self.assertEqual(
                received,
                [
                    {"command": "hold_profile", "args": {"name": "gaming"}},
                    {"command": "release_profile", "args": {"cookie": 4242}},
                ],
            )

    def test_missing_lact_does_not_prevent_regular_profile_decision(self) -> None:
        module.GLib = FakeGLib
        FakeGLib.scheduled = []
        config = module.load_config(PROJECT / "config.toml")
        daemon = module.Daemon(config)
        daemon.inhibitions = (
            module.Inhibition("", "FAHClient", "Folding@home"),
        )
        regular_profile_calls: list[tuple[str, str]] = []
        daemon._set_profile = lambda profile, reason: regular_profile_calls.append((profile, reason))  # type: ignore[method-assign]

        with mock.patch.object(module.LactClient, "connect", side_effect=OSError("not installed")):
            daemon._evaluate()

        self.assertEqual(len(regular_profile_calls), 1)
        self.assertEqual(regular_profile_calls[0][0], "power-saver")
        self.assertIsNone(daemon.lact_hold_cookie)
        self.assertEqual(len(FakeGLib.scheduled), 1)
        self.assertEqual(FakeGLib.scheduled[0][0], 30)

    def test_switching_lact_profiles_acquires_new_hold_before_releasing_old(self) -> None:
        module.GLib = FakeGLib
        FakeGLib.scheduled = []
        config = module.load_config(PROJECT / "config.toml")
        daemon = module.Daemon(config)

        class FakeLactClient:
            def __init__(self) -> None:
                self.connected = False
                self.calls: list[tuple[str, object]] = []
                self.closed = False
                self.next_cookie = 100

            def connect(self) -> None:
                self.connected = True

            def hold_profile(self, name: str) -> int:
                self.calls.append(("hold", name))
                cookie = self.next_cookie
                self.next_cookie += 1
                return cookie

            def release_profile(self, cookie: int) -> None:
                self.calls.append(("release", cookie))

            def close(self) -> None:
                self.closed = True
                self.connected = False

        fake_client = FakeLactClient()
        with mock.patch.object(module, "LactClient", return_value=fake_client):
            daemon._set_lact_profile("powersave", "Folding rule")
            daemon._set_lact_profile("gaming", "Game rule")
            self.assertFalse(fake_client.closed)
            daemon._set_lact_profile(None, "rule no longer requests LACT")

        self.assertEqual(
            fake_client.calls,
            [("hold", "powersave"), ("hold", "gaming"), ("release", 100), ("release", 101)],
        )
        self.assertTrue(fake_client.closed)
        self.assertIsNone(daemon.lact_hold_cookie)

    def test_rules_without_lact_profile_never_connect_to_lact(self) -> None:
        module.GLib = FakeGLib
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(
                '[[application_rules]]\n'
                'name = "Old rule"\n'
                'match = "App"\n'
                'profile = "power-saver"\n'
            )
            config = module.load_config(path)
        daemon = module.Daemon(config)
        daemon.inhibitions = (module.Inhibition("", "App", "reason"),)
        daemon._set_profile = lambda _profile, _reason: None  # type: ignore[method-assign]

        with mock.patch.object(module.LactClient, "connect") as connect:
            daemon._evaluate()
        connect.assert_not_called()
        self.assertIsNone(daemon.lact_client)


if __name__ == "__main__":
    unittest.main()
