from __future__ import annotations

from dataclasses import replace
import http.client
import json
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from landrop import config, desktop, single_instance, windows_tray
from landrop.service_controller import ServiceController, ServiceError, ServiceState
from landrop.settings_dialog import parse_port


HOST = "127.0.0.1"
ROOT = Path(__file__).resolve().parents[1]


def response(state, query=None, *, write=False):
    client = http.client.HTTPConnection(HOST, state.port, timeout=3)
    url = urlsplit(state.local_url)
    suffix = "?" + (url.query if query is None else query)
    try:
        if write:
            client.request("POST", "/api/files" + suffix, b"test", {"X-File-Name": "file.bin"})
        else:
            client.request("GET", "/api/info" + suffix)
        with client.getresponse() as reply:
            reply.read()
            return reply.status
    finally:
        client.close()


class TestConfig(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "配置" / "settings.json"
        self.shared = self.root / "共享 目录"
        self.settings = config.Settings(shared_dir=str(self.shared), preferred_port=0,
                                        preferred_ip=HOST, read_only=True, theme="dark")

    def test_missing_has_safe_defaults_and_no_writes(self):
        defaults, invalid = config.load_settings(self.path)
        self.assertEqual(defaults, config.Settings())
        self.assertIsNone(defaults.preferred_port)
        self.assertTrue(defaults.minimize_to_tray)
        self.assertFalse(defaults.open_browser_on_start)
        self.assertEqual(defaults.theme, "system")
        self.assertFalse(invalid)
        self.assertFalse(self.path.parent.exists())

    def test_unicode_roundtrip_whitelists_fields(self):
        config.save_settings(self.path, self.settings, self.shared)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"config_version", "shared_dir", "preferred_port", "preferred_ip",
                                     "read_only", "minimize_to_tray", "open_browser_on_start", "theme"})
        data.update(token="private", url="http://test/?token=private", history=["private"], future=True)
        self.path.write_text(json.dumps(data), encoding="utf-8")
        actual, invalid = config.load_settings(self.path)
        self.assertEqual(actual, self.settings)
        self.assertFalse(invalid)
        config.save_settings(self.path, actual, self.shared)
        self.assertNotIn("private", self.path.read_text(encoding="utf-8"))
        self.assertIn("共享", self.path.read_text(encoding="utf-8"))

    def test_invalid_fields_keep_healthy_settings(self):
        self.path.parent.mkdir()
        for port in (-1, 65536, 1.0, True, "9000", []):
            data = dict(preferred_port=port, preferred_ip="256.0.0.1", read_only=True,
                        minimize_to_tray=1, open_browser_on_start="yes", theme=[], shared_dir="../files")
            self.path.write_text(json.dumps(data), encoding="utf-8")
            loaded, invalid = config.load_settings(self.path)
            self.assertEqual(loaded, config.Settings(read_only=True))
            self.assertIn("preferred_port", invalid)
            self.assertIn("preferred_ip", invalid)

    def test_corruption_is_reported_and_preserved(self):
        self.path.parent.mkdir()
        for raw in (b"{", b"[]", b"\xff", b'{"config_version":-1}'):
            self.path.write_bytes(raw)
            with self.assertRaises(config.ConfigError):
                config.load_settings(self.path)
            self.assertEqual(self.path.read_bytes(), raw)

    def test_same_directory_replace_failure_and_cleanup(self):
        config.save_settings(self.path, self.settings, self.shared)
        original = self.path.read_bytes()

        def fail(source, target):
            self.assertEqual(Path(source).parent, self.path.parent)
            self.assertEqual(Path(target), self.path)
            self.assertEqual(json.loads(Path(source).read_text(encoding="utf-8"))["theme"], "system")
            raise PermissionError

        with patch("landrop.config.os.replace", side_effect=fail), self.assertRaises(config.ConfigError):
            config.save_settings(self.path, config.Settings(), self.shared)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_shared_tree_never_contains_settings(self):
        for path, shared in ((self.shared / "settings.json", self.shared),
                             (self.shared / "sub" / "config.json", self.root / "other"),
                             (self.path, self.path.parent / "nested")):
            with self.assertRaises(config.ConfigError):
                config.save_settings(path, self.settings, shared)
        self.assertFalse(self.shared.exists())

    def test_program_directory_and_internal_files_are_never_shared(self):
        path = self.root / "config" / "settings.json"
        for folder in (self.root, self.root.parent, self.root / "_internal", self.root / "landrop"):
            with self.subTest(folder=folder), self.assertRaises(config.ConfigError):
                config.check_location(path, folder, self.root)
        with self.assertRaises(config.ConfigError):
            config.check_location(self.root / "settings.json", self.shared, self.root)
        config.check_location(path, self.root / "landrop_shared", self.root)

    def test_portable_installed_and_explicit_paths_are_distinct(self):
        portable = self.root / "portable"
        self.assertEqual(config.default_path(portable), portable / "config" / "settings.json")
        self.assertNotEqual(config.default_path(portable), config.default_path(user_dir=self.root))
        with patch.dict(os.environ, {"LANDROP_CONFIG": str(self.root / "env.json")}, clear=True):
            self.assertEqual(desktop.parse_options([], portable).path, self.root / "env.json")
            self.assertEqual(desktop.parse_options(["--config", str(self.path)], portable).path, self.path)

    def test_settings_environment_and_explicit_precedence(self):
        saved = replace(self.settings, preferred_port=8000, open_browser_on_start=True)
        with patch.dict(os.environ, {}, clear=True):
            values = desktop.desktop_config([], self.root, saved)
            self.assertFalse(values["auto_port_fallback"])
            self.assertTrue(values["open"])
            self.assertEqual(values["preferred_ip"], HOST)
            self.assertEqual(values["shared_dir"], str(self.shared))
            self.assertTrue(desktop.desktop_config([], self.root)["auto_port_fallback"])
            self.assertFalse(desktop.desktop_config([], self.root)["read_only"])
        env = {"LANDROP_PORT": "9123", "LANDROP_IP": "127.0.0.2", "LANDROP_DIR": "env",
               "LANDROP_READ_ONLY": "0", "LANDROP_OPEN": "false"}
        with patch.dict(os.environ, env, clear=True):
            options = desktop.parse_options([], self.root)
            values = options.runtime(saved)
            self.assertEqual((values["port"], values["lan_ip"], values["shared_dir"]), (9123, "127.0.0.2", "env"))
            self.assertFalse(values["read_only"] or values["open"])
            flags = ["--port", "0", "--ip", HOST, "--dir", "cli", "--read-only", "--open"]
            values = desktop.desktop_config(flags, self.root, saved)
            self.assertEqual((values["port"], values["lan_ip"], values["shared_dir"]), (0, HOST, "cli"))
            self.assertTrue(values["read_only"] and values["open"])
            self.assertFalse(values["auto_port_fallback"])

    def test_cli_keeps_independent_defaults(self):
        from landrop import __main__ as cli
        parser = cli.build_parser()
        values = cli.resolve_runtime_config(parser, parser.parse_args([]), {"LANDROP_CONFIG": str(self.path)})
        self.assertEqual(values["port"], 8000)
        self.assertTrue(values["auto_port_fallback"])
        self.assertFalse(values["read_only"])
        self.assertEqual(values["shared_dir"], "./landrop_shared")

    def test_dialog_port_validation(self):
        for value in ("-1", "65536", "1.5", "abc", "9" * 5000):
            with self.assertRaises(config.ConfigError):
                parse_port(value)
        self.assertIsNone(parse_port("   "))
        self.assertEqual(parse_port("0"), 0)
        self.assertEqual(parse_port("8000"), 8000)
        self.assertEqual(parse_port(" 65535 "), 65535)


class TestLifecycle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "files"
        self.service = ServiceController(self.path, host=HOST, port=0)
        self.addCleanup(self.service.stop)

    def test_repeat_stop_and_start_and_resource_release(self):
        for _ in range(5):
            state = self.service.start()
            self.assertEqual(self.service.start(), state)
            old = self.service._thread
            self.assertEqual(response(state), 200)
            self.assertEqual(self.service.stop(), self.service.stop())
            self.assertFalse(old.is_alive())
            with socket.socket() as check:
                if os.name != "nt":
                    check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                check.bind((HOST, state.port))
                check.listen(1)

    def test_token_rotation_revokes_fixed_token_clients_and_upload(self):
        with socket.socket() as probe:
            probe.bind((HOST, 0))
            port = probe.getsockname()[1]
        service = ServiceController(self.path, host=HOST, port=port, token="fixed")
        self.addCleanup(service.stop)
        state = service.start()
        server = service._server
        old = urlsplit(state.local_url).query
        events = http.client.HTTPConnection(HOST, port, timeout=3)
        self.addCleanup(events.close)
        events.request("GET", "/api/events?" + old)
        with events.getresponse() as stream, socket.create_connection((HOST, port), timeout=3) as client:
            self.assertEqual(stream.status, 200)
            client.sendall(b"POST /api/files HTTP/1.0\r\nX-LanDrop-Token: fixed\r\n"
                           b"X-File-Name: tmp.bin\r\nContent-Length: 50000\r\n\r\nstart")
            end = time.monotonic() + 4
            while not list(self.path.glob("*.part")) and time.monotonic() < end:
                time.sleep(0.01)
            self.assertTrue(list(self.path.glob("*.part")))
            threads = list(server._clients.values())
            current = service.rotate_token()
        self.assertEqual(current.port, port)
        self.assertNotEqual(current.lan_url, state.lan_url)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(list(self.path.iterdir()), [])
        self.assertEqual(response(current, old), 401)
        self.assertEqual(response(current, old, write=True), 401)
        self.assertEqual(response(current), 200)
        self.assertEqual(response(service.restart(), old), 401)

    def test_apply_read_only_and_change_directory(self):
        state = self.service.start()
        self.assertEqual(response(state, write=True), 201)
        updated = self.service.reconfigure(read_only=True)
        self.assertEqual(response(updated, write=True), 403)
        self.assertEqual(response(updated), 200)
        other = self.path.parent / "next"
        other.mkdir()
        changed = self.service.reconfigure(shared_dir=other, read_only=False)
        self.assertEqual(changed.shared_dir, other)
        self.assertEqual(response(changed, write=True), 201)
        self.assertEqual((self.path / "file.bin").read_bytes(), b"test")

    def test_port_conflict_or_save_failure_restores_old_service(self):
        before = self.service.start()
        with socket.socket() as busy:
            busy.bind((HOST, 0))
            busy.listen(1)
            persist = Mock()
            with self.assertRaises(ServiceError):
                self.service.reconfigure(port=busy.getsockname()[1], auto_port_fallback=False, persist=persist)
            persist.assert_not_called()
        self.assertEqual(response(self.service.status()), 200)
        with self.assertRaises(config.ConfigError):
            self.service.reconfigure(read_only=True, persist=Mock(side_effect=config.ConfigError("失败")))
        after = self.service.status()
        self.assertFalse(after.read_only)
        self.assertEqual(after.shared_dir, before.shared_dir)
        self.assertEqual(response(after, write=True), 201)

    def test_disappeared_directory_is_not_silently_recreated(self):
        self.service.start()
        self.path.rmdir()
        with self.assertRaises(ServiceError):
            self.service.refresh_network()
        self.assertFalse(self.service.status().running)
        self.assertFalse(self.path.exists())
        saved = ServiceController(self.path, host=HOST, port=0, require_existing=True)
        self.addCleanup(saved.stop)
        with self.assertRaises(ServiceError):
            saved.start()
        self.assertFalse(self.path.exists())

    def test_stale_saved_adapter_falls_back_with_warning(self):
        saved = ServiceController(self.path, host=HOST, port=0, preferred_ip="192.0.2.3")
        self.addCleanup(saved.stop)
        state = saved.start()
        self.assertEqual(state.lan_ip, HOST)
        self.assertIn("网卡", state.warning)
        self.assertEqual(response(state), 200)

    def test_config_path_rejected_at_start_and_directory_switch(self):
        conf = self.path / "config" / "settings.json"
        service = ServiceController(self.path, host=HOST, port=0, config_path=conf)
        self.addCleanup(service.stop)
        with self.assertRaises(ServiceError):
            service.start()
        self.assertFalse(self.path.exists())
        service.change_directory(self.path.parent / "other")
        state = service.start()
        with self.assertRaises(ServiceError):
            service.change_directory(self.path)
        self.assertEqual(response(state), 200)

    def test_preferences_only_do_not_restart_or_expose_random_token(self):
        state = self.service.start()
        server = self.service._server
        persist = Mock()
        self.assertEqual(self.service.reconfigure(persist=persist), state)
        self.assertIs(server, self.service._server)
        persist.assert_called_once_with()
        before = server.get_info()
        self.service.reconfigure(read_only=True)
        after = self.service._server.get_info()
        self.assertNotEqual(after["instance_id"], before["instance_id"])
        self.assertTrue(after["random_token"])
        self.assertEqual(after["sync_version"], before["sync_version"])


class TestWindowIntegration(unittest.TestCase):
    def test_non_windows_import_and_cli_avoid_windows_apis_and_tk(self):
        source = (
            "import sys,ctypes,unittest.mock,landrop.__main__;sys.platform='linux';"
            "from landrop import desktop,windows_tray,single_instance,settings_dialog;"
            "instance=single_instance.SingleInstance();assert instance.acquire();"
            "assert not instance.requested();instance.close();"
            "tray=windows_tray.WindowsTray(None,None);tray.start();tray.stop();"
            "assert tray.api is None and 'tkinter' not in sys.modules"
        )
        subprocess.run([sys.executable, "-B", "-c", source], cwd=ROOT, check=True, timeout=10)

    def test_event_owner_activation_and_release(self):
        api = Mock()
        api.create.side_effect = [(12, False), (13, True), (14, False)]
        primary = single_instance.SingleInstance(api=api)
        secondary = single_instance.SingleInstance(api=api)
        self.assertTrue(primary.acquire())
        self.assertTrue(primary.name.startswith("Local\\"))
        self.assertFalse(secondary.acquire())
        api.signal.assert_called_once_with(13)
        api.close.assert_called_once_with(13)
        api.wait.side_effect = (0, 258)
        self.assertTrue(primary.requested())
        self.assertFalse(primary.requested())
        primary.close()
        primary.close()
        self.assertTrue(secondary.acquire())
        secondary.close()
        self.assertEqual([call.args[0] for call in api.close.call_args_list], [13, 12, 14])

    def test_second_launch_does_not_create_a_window_or_server(self):
        with patch.object(desktop, "SingleInstance") as factory, patch.object(desktop, "_run_window") as launch:
            factory.return_value.acquire.return_value = False
            self.assertEqual(desktop.main([]), 0)
            factory.return_value.close.assert_called_once()
            launch.assert_not_called()

    def test_tray_recreates_icon_routes_actions_and_releases_on_own_thread(self):
        api = Mock(taskbar=0xC070)
        actions = queue.SimpleQueue()
        tray = windows_tray.WindowsTray(desktop.ICON, actions, api)
        threads = []
        api.open.side_effect = lambda *_: threads.append(threading.current_thread())
        api.close.side_effect = lambda: threads.append(threading.current_thread())
        quit_loop = threading.Event()
        api.pump.side_effect = lambda: quit_loop.wait(5)
        api.post.side_effect = lambda msg: (quit_loop.set() if msg == windows_tray.WM_CLOSE else None) or True
        tray.start()
        try:
            self.assertTrue(tray.ready.wait(2))
            tray.update("服务运行中", True, False)
            proc = api.open.call_args.args[1]
            proc(1, windows_tray.WM_REFRESH, 0, 0)
            proc(1, api.taskbar, 0, 0)
            proc(1, windows_tray.WM_TRAY, 1, windows_tray.WM_LBUTTONDBLCLK)
            self.assertEqual(actions.get_nowait(), "show")
            api.menu.return_value = "settings"
            proc(1, windows_tray.WM_TRAY, 1, windows_tray.WM_RBUTTONUP)
            self.assertEqual(actions.get_nowait(), "settings")
            menu = api.menu.call_args.args[0]
            self.assertEqual([item[0] for item in menu], ["show", "page", "folder", "copy", "toggle", "settings", "exit"])
            self.assertEqual(menu[4][1], "停止服务")
            self.assertEqual([call.args[0] for call in api.notify.call_args_list], [0, 1, 0])
            self.assertIn("服务运行中", api.notify.call_args.args[1])
        finally:
            tray.stop()
            tray.stop()
        self.assertFalse(tray.ready.is_set())
        self.assertTrue(actions.empty())
        self.assertEqual(len(threads), 2)
        self.assertIs(threads[0], threads[1])
        self.assertIsNot(threads[0], threading.current_thread())
        self.assertFalse(threads[0].is_alive())

    def test_tray_failure_and_close_preference_never_strand_window(self):
        api = Mock()
        api.notify.return_value = False
        actions = queue.SimpleQueue()
        tray = windows_tray.WindowsTray(desktop.ICON, actions, api)
        tray.start()
        self.assertEqual(actions.get(timeout=2), "unavailable")
        tray.stop()
        api.close.assert_called_once()
        app = Mock(tray=tray, settings=config.Settings())
        desktop.DesktopWindow.request_close(app)
        app.close.assert_called_once()
        app._hide_to_tray.assert_not_called()
        tray.ready.set()
        desktop.DesktopWindow.request_close(app)
        app._hide_to_tray.assert_called_once()
        app.settings = config.Settings(minimize_to_tray=False)
        desktop.DesktopWindow.request_close(app)
        self.assertEqual(app.close.call_count, 2)

    def test_tray_closes_even_on_service_failure_and_repeated_exit(self):
        app = Mock(closing=False, dialog=None, notice_timer=None, busy="")
        app.state = ServiceState(ROOT, False)
        desktop.DesktopWindow.close(app)
        desktop.DesktopWindow.close(app)
        self.assertTrue(app.closing)
        app.pool.submit.assert_called_once_with(app._shutdown)
        app.controller.stop.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            desktop.DesktopWindow._shutdown(app)
        app.tray.stop.assert_called_once()

    def test_foreground_denial_requests_a_taskbar_alert(self):
        user = Mock()
        user.SetForegroundWindow.return_value = False
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(windows_tray.c, "WinDLL", return_value=user, create=True),
        ):
            windows_tray.foreground(123, alert=True)
            user.FlashWindowEx.assert_called_once()
            self.assertEqual(user.FlashWindowEx.call_args.args[0]._obj.hwnd, 123)
            user.SetForegroundWindow.return_value = True
            windows_tray.foreground(123, alert=True)
            user.FlashWindowEx.assert_called_once()

    def test_second_launch_does_not_keep_handle_on_notification_failure(self):
        api = Mock()
        api.create.return_value = (73, True)
        api.signal.return_value = False
        client = single_instance.SingleInstance(api=api)
        with self.assertRaises(OSError):
            client.acquire()
        client.close()
        api.close.assert_called_once_with(73)
