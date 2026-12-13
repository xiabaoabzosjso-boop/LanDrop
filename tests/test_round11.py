from concurrent.futures import ThreadPoolExecutor
import http.client
import importlib.util
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from landrop import desktop, service_controller
from landrop.qrcode_gen import encode_qr_matrix
from landrop.server import LanDropServer
from landrop.service_controller import ServiceController, ServiceError


ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"


def wait_until(condition):
    deadline = time.monotonic() + 4
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for the server")
        time.sleep(0.01)


def info(state):
    url = urlsplit(state.local_url)
    client = http.client.HTTPConnection(url.hostname, url.port, timeout=3)
    try:
        client.request("GET", "/api/info?" + url.query)
        with client.getresponse() as response:
            if response.status != 200:
                raise AssertionError(f"Unexpected HTTP status {response.status}")
            return json.loads(response.read())
    finally:
        client.close()


class TestServiceController(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "共享 目录"
        self.controller = self.make()

    def make(self, host=HOST, port=0, **kwargs):
        controller = ServiceController(self.path, host=host, port=port, **kwargs)
        self.addCleanup(controller.stop)
        return controller

    def test_first_start_random_port_encoded_token_and_mode(self):
        token = "中文 +?#/口令"
        controller = self.make(read_only=True, token=token)
        self.assertFalse(controller.status().running)
        state = controller.start()
        self.assertTrue(state.running)
        self.assertGreater(state.port, 0)
        self.assertEqual(state.lan_url, state.local_url)
        self.assertEqual(parse_qs(urlsplit(state.local_url).query)["token"], [token])
        self.assertNotIn("token=", repr(state))
        self.assertEqual(state.shared_dir, self.path.resolve())
        actual = info(state)
        self.assertTrue(actual["read_only"])
        self.assertEqual(actual["access_url"], state.lan_url)
        self.assertEqual(actual["port"], state.port)

    def test_simultaneous_starts_bind_once(self):
        with (
            patch.object(service_controller, "create_server", wraps=service_controller.create_server) as create,
            ThreadPoolExecutor(max_workers=8) as pool,
        ):
            states = list(pool.map(lambda _: self.controller.start(), range(16)))
        self.assertEqual(create.call_count, 1)
        self.assertEqual(len(set(states)), 1)
        self.assertEqual(info(states[0])["port"], states[0].port)

    def test_restart_rotates_token_and_stop_releases_port(self):
        first = self.controller.start()
        old_thread = self.controller._thread
        second = self.controller.restart()
        self.assertFalse(old_thread.is_alive())
        self.assertNotEqual(urlsplit(first.lan_url).query, urlsplit(second.lan_url).query)
        self.assertEqual(info(second)["access_url"], second.lan_url)
        stopped = self.controller.stop()
        self.assertEqual(self.controller.stop(), stopped)
        self.assertFalse(stopped.running)
        self.assertEqual((stopped.lan_url, stopped.local_url), ("", ""))
        with socket.socket() as probe:
            if os.name != "nt":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((HOST, second.port))
            probe.listen(1)

    def test_port_fallback_explicit_conflict_and_retry(self):
        with socket.socket() as busy:
            busy.bind((HOST, 0))
            busy.listen(1)
            port = busy.getsockname()[1]
            strict = self.make(port=port, auto_port_fallback=False)
            with self.assertRaisesRegex(ServiceError, str(port)):
                strict.start()
            self.assertFalse(strict.status().running)
            fallback = self.make(port=port, auto_port_fallback=True)
            state = fallback.start()
            self.assertIn(state.port, range(port + 1, port + 21))
            self.assertEqual(info(state)["port"], state.port)
        self.assertEqual(strict.start().port, port)

    def test_directory_switch_preserves_files_and_stopped_state(self):
        self.controller.start()
        original = self.path / "原文件.txt"
        original.write_text("保留", encoding="utf-8")
        other = self.path.parent / "第二个 目录"
        changed = self.controller.change_directory(other)
        self.assertTrue(changed.running)
        self.assertEqual(changed.shared_dir, other.resolve())
        self.assertEqual(info(changed)["storage"]["file_count"], 0)
        self.assertEqual(original.read_text(encoding="utf-8"), "保留")
        self.controller.stop()
        self.assertFalse(self.controller.change_directory(self.path).running)
        self.assertEqual(info(self.controller.start())["storage"]["file_count"], 1)

    def test_failed_directory_check_keeps_active_service(self):
        state = self.controller.start()
        file = self.path / "文件"
        file.touch()
        with self.assertRaises(ServiceError):
            self.controller.change_directory(file)
        with patch("tempfile.TemporaryFile", side_effect=PermissionError):
            with self.assertRaises(ServiceError):
                self.controller.change_directory(self.path.parent)
        self.assertEqual(info(state)["access_url"], state.lan_url)
        self.assertEqual(self.controller.status(), state)

    def test_unwritable_start_and_read_only_fallback(self):
        with patch("tempfile.TemporaryFile", side_effect=PermissionError):
            with self.assertRaises(ServiceError):
                self.controller.start()
            self.assertFalse(self.controller.status().running)
            self.assertTrue(self.make(read_only=True).start().read_only)
        self.assertTrue(self.controller.start().running)

    def test_network_switch_refresh_and_server_qr_allowlist(self):
        ips = ["127.0.0.1", "127.0.0.2"]
        with (
            patch("landrop.server.list_lan_ips", return_value=ips),
            patch("landrop.service_controller.list_lan_ips", return_value=ips) as detect,
            patch("landrop.service_controller._local_addresses", side_effect=lambda srv, found: found),
        ):
            controller = self.make()
            before = controller.start()
            after = controller.refresh_network(ips[1])
            self.assertEqual(after.local_url, before.local_url)
            self.assertEqual(urlsplit(after.lan_url).hostname, ips[1])
            self.assertEqual(info(after)["access_url"], after.lan_url)
            with self.assertRaises(ServiceError):
                controller.refresh_network("203.0.113.51")
            detect.return_value = [ips[0]]
            refreshed = controller.refresh_network()
            self.assertEqual(refreshed.lan_url, before.lan_url)
            self.assertEqual(info(refreshed)["lan_ips"], [ips[0]])
            client = http.client.HTTPConnection(HOST, refreshed.port, timeout=3)
            try:
                client.request("GET", "/api/qr.svg?ip=127.0.0.2&" + urlsplit(refreshed.local_url).query)
                with client.getresponse() as response:
                    self.assertEqual(response.status, 400)
            finally:
                client.close()

    def test_unverified_advertised_address_rejected_before_serving(self):
        controller = self.make(lan_ip="203.0.113.42")
        with self.assertRaises(ServiceError):
            controller.start()
        self.assertFalse(controller.status().running)
        server = Mock(server_address=("0.0.0.0", 0))
        with patch("socket.socket") as probe:
            probe.return_value.__enter__.return_value.bind.side_effect = OSError
            self.assertEqual(service_controller._local_addresses(server, ["203.0.113.42"]), [HOST])

    def test_windows_proxy_does_not_hide_wireless_or_add_an_unbound_address(self):
        server = Mock(server_address=("0.0.0.0", 0))
        interfaces = {"0.0.0.0": True, "192.168.17.1": False, "10.16.0.5": True, "198.18.0.1": False}

        def bind(endpoint):
            if endpoint[0] == "203.0.113.10":
                raise OSError

        with (
            patch.object(service_controller, "_windows_interfaces", return_value=interfaces),
            patch("socket.socket") as probe,
        ):
            probe.return_value.__enter__.return_value.bind.side_effect = bind
            candidates = service_controller._local_addresses(server, ["198.18.0.1", "203.0.113.10"])
            self.assertEqual(candidates, ["10.16.0.5", "192.168.17.1", "198.18.0.1"])
            self.assertEqual(service_controller._local_addresses(Mock(server_address=(HOST, 0)), candidates), [HOST])

    def test_thread_start_failure_closes_bound_socket(self):
        servers = []
        create = service_controller.create_server

        def capture(**kwargs):
            servers.append(create(**kwargs))
            return servers[-1]

        with (
            patch.object(service_controller, "create_server", side_effect=capture),
            patch.object(threading.Thread, "start", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.controller.start()
        self.assertEqual(servers[0].fileno(), -1)
        self.assertTrue(self.controller.start().running)

    def test_unexpected_server_exit_and_recovery_without_console(self):
        with (
            patch.object(sys, "stdout", None),
            patch.object(sys, "stderr", None),
            patch.object(LanDropServer, "serve_forever", side_effect=OSError("private data")),
        ):
            self.controller.start()
            wait_until(lambda: not self.controller.status().running)
            self.assertTrue(self.controller.status().error)
            self.assertNotIn("private data", self.controller.status().error)
        self.assertTrue(self.controller.start().running)

    def test_shutdown_during_sse_and_open_upload(self):
        state = self.controller.start()
        server = self.controller._server
        events = http.client.HTTPConnection(HOST, state.port, timeout=3)
        self.addCleanup(events.close)
        events.request("GET", "/api/events?" + urlsplit(state.local_url).query)
        with events.getresponse() as response, socket.create_connection((HOST, state.port), timeout=3) as client:
            self.assertEqual(response.status, 200)
            client.sendall((
                "POST /api/files HTTP/1.0\r\n"
                f"X-LanDrop-Token: {server.token}\r\n"
                "X-File-Name: test.bin\r\nContent-Length: 999999\r\n\r\nstart"
            ).encode("ascii"))
            wait_until(lambda: any(self.path.glob("*.part")))
            threads = list(server._clients.values())
            self.controller.stop()
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertFalse(server._clients)
        self.assertEqual(server.fileno(), -1)
        self.assertEqual(list(self.path.iterdir()), [])


class TestDesktop(unittest.TestCase):
    def test_headless_import_and_cli_do_not_load_tk(self):
        source = ("import sys; import landrop.__main__, landrop.desktop; "
                  "assert 'tkinter' not in sys.modules and '_tkinter' not in sys.modules")
        subprocess.run([sys.executable, "-B", "-c", source], cwd=ROOT, check=True, timeout=10)

    def test_desktop_defaults_and_explicit_flags(self):
        with patch.dict(os.environ, {"LANDROP_DIR": "", "LANDROP_PORT": "", "LANDROP_IP": ""}):
            config = desktop.desktop_config([], ROOT)
            self.assertFalse(config["open"])
            self.assertEqual(Path(config["shared_dir"]), ROOT / "landrop_shared")
            self.assertTrue(config["auto_port_fallback"])
            config = desktop.desktop_config(["--open", "--port", "0", "--read-only"], ROOT)
            self.assertTrue(config["open"])
            self.assertTrue(config["read_only"])
            self.assertFalse(config["auto_port_fallback"])

    def test_invalid_options_never_print_private_data_without_console(self):
        with patch.object(sys, "stdout", None), patch.object(sys, "stderr", None):
            with self.assertRaises(ServiceError) as caught:
                desktop.desktop_config(["--port", "private-value"])
            self.assertNotIn("private-value", str(caught.exception))
            self.assertIsNone(desktop.desktop_config(["--help"]))

    def test_windowless_launcher_catches_failures_without_stdout_or_stderr(self):
        path = ROOT / "packaging" / "windows" / "desktop_launcher.py"
        spec = importlib.util.spec_from_file_location("desktop_launcher", path)
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        with (
            patch.object(sys, "stdout", None),
            patch.object(sys, "stderr", None),
            patch.object(desktop, "main", side_effect=RuntimeError("sensitive")),
            patch.object(launcher, "show_failure") as alert,
        ):
            self.assertEqual(launcher.launch(), 1)
            alert.assert_called_once_with()

    def test_window_icon_sizes_and_header_logo(self):
        data = desktop.ICON.read_bytes()
        reserved, kind, count = struct.unpack_from("<HHH", data)
        self.assertEqual((reserved, kind), (0, 1))
        sizes = set()
        for i in range(count):
            w, h, _, _, planes, bits, size, offset = struct.unpack_from("<4BHHII", data, 6 + i * 16)
            self.assertEqual((planes, bits), (1, 32))
            frame = data[offset:offset + size]
            self.assertEqual(len(frame), size)
            self.assertEqual(frame[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(struct.unpack_from(">II", frame, 16), (w or 256, h or 256))
            self.assertEqual(w, h)
            sizes.add(w or 256)
        self.assertTrue({16, 32, 48, 256} <= sizes)
        self.assertEqual(struct.unpack_from(">II", desktop._logo_data(60), 16), (60, 60))

    def test_qr_canvas_matches_live_url_and_has_four_white_modules(self):
        with tempfile.TemporaryDirectory() as folder:
            controller = ServiceController(folder, host=HOST, port=0)
            try:
                state = controller.start()
                matrix = encode_qr_matrix(info(state)["access_url"])
                window = Mock(matrix=matrix)
                window.px.side_effect = lambda n: n
                side = (len(matrix) + 8) * 6 + 2
                window.canvas.winfo_width.return_value = side
                window.canvas.winfo_height.return_value = side
                desktop.DesktopWindow._draw_qr(window)
                unit = (side - 8) // (len(matrix) + 8)
                origin = side // 2 - (len(matrix) + 8) * unit // 2 + 4 * unit
                points = set()
                for call in window.canvas.create_rectangle.call_args_list:
                    x, y, right, bottom = call.args
                    self.assertTrue(all(isinstance(n, int) for n in call.args))
                    self.assertEqual((right - x, bottom - y), (unit, unit))
                    self.assertGreaterEqual(min(x, y, side - right, side - bottom), 4 * unit)
                    self.assertEqual(call.kwargs["fill"], "black")
                    points.add((x, y))
                self.assertEqual(points, {(origin + col * unit, origin + row * unit)
                                           for row, line in enumerate(matrix)
                                           for col, dark in enumerate(line) if dark})
                for call in window.canvas.create_line.call_args_list:
                    self.assertTrue(all(0 < coordinate < side for coordinate in call.args))
            finally:
                controller.stop()

    def test_link_targets_and_copy_failure(self):
        window = Mock()
        window.state.local_url = "http://127.0.0.1:5010/?token=test"
        window.state.lan_url = "http://192.168.1.2:5010/?token=test"
        with patch("webbrowser.open", return_value=True) as browser:
            desktop.DesktopWindow.open_page(window)
            browser.assert_called_once_with(window.state.local_url)
        desktop.DesktopWindow.copy_link(window)
        window.root.clipboard_append.assert_called_once_with(window.state.lan_url)
        window._message.assert_called_once_with("已复制连接地址")
        window.root.clipboard_clear.side_effect = RuntimeError("locked")
        desktop.DesktopWindow.copy_link(window)
        window._message.assert_called_with("复制失败，请重试", error=True)

    def test_qr_updates_on_url_changes_and_clears_when_stopped(self):
        window = Mock(busy="", qr_url="", buttons={})
        state = service_controller.ServiceState(ROOT, False)
        for host, port, token in ((HOST, 8000, "a"), (HOST, 8001, "a"), ("10.0.0.5", 8001, "b")):
            url = f"http://{host}:{port}/?token={token}"
            live = service_controller.ServiceState(ROOT, False, port, host, (host,), url, url)
            desktop.DesktopWindow._render(window, live)
            self.assertEqual(window.matrix, encode_qr_matrix(url))
        long_url = url + "x" * 300
        long_state = service_controller.ServiceState(ROOT, False, port, host, (host,), long_url, url)
        desktop.DesktopWindow._render(window, long_state)
        self.assertIsNone(window.matrix)
        desktop.DesktopWindow.copy_link(window)
        window.root.clipboard_append.assert_called_once_with(long_url)
        desktop.DesktopWindow._render(window, state)
        self.assertEqual(window.qr_url, "")
        self.assertIsNone(window.matrix)
