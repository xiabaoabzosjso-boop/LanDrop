"""Round 9 automated tests for v1.1.0 port auto-fallback, env vars, clipboard pin, and UI assets."""

from __future__ import annotations

from html.parser import HTMLParser
import http.client
import io
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from landrop import __version__
from landrop import __main__ as landrop_main
from landrop.__main__ import build_parser, main as cli_main, resolve_runtime_config
from landrop.server import LanDropServer, create_server
from landrop.storage import MAX_CLIPBOARD_ITEMS, ClipboardStore

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _Round9CspAuditParser(HTMLParser):
    """HTML parser verifying zero inline event handler attributes."""

    def __init__(self) -> None:
        super().__init__()
        self.inline_event_attrs: list[tuple[str, str]] = []
        self.inline_scripts: list[str] = []
        self._in_inline_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_names = {k.lower() for k, _ in attrs}
        for name, _ in attrs:
            if name.lower().startswith("on"):
                self.inline_event_attrs.append((tag, name))
        if tag.lower() == "script" and "src" not in attr_names:
            self._in_inline_script = True

    def handle_data(self, data: str) -> None:
        if self._in_inline_script and data.strip():
            self.inline_scripts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script":
            self._in_inline_script = False


def _occupy_free_port() -> tuple[socket.socket, int]:
    """Bind a default TCP socket without SO_REUSEADDR and listen on a free port < 65535."""
    for _ in range(16):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        if port < 65535:
            return sock, port
        sock.close()
    raise RuntimeError("Could not allocate a test port below 65535")


class TestRound9PortAutoFallback(unittest.TestCase):
    """Verify Windows SO_REUSEADDR fix and port occupation auto-fallback."""

    def test_allow_reuse_address_matches_platform(self) -> None:
        self.assertEqual(LanDropServer.allow_reuse_address, os.name != "nt")

    def test_create_server_rejects_invalid_port_and_negative_tries(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            for bad_port in (-1, 65536):
                with self.assertRaises(ValueError):
                    create_server(
                        host="127.0.0.1",
                        port=bad_port,
                        shared_dir=tmpdir,
                        quiet=True,
                        auto_port_fallback=True,
                    )
            with self.assertRaises(ValueError):
                create_server(
                    host="127.0.0.1",
                    port=8000,
                    shared_dir=tmpdir,
                    quiet=True,
                    auto_port_fallback=True,
                    max_port_tries=-1,
                )

    def test_create_server_auto_port_fallback_and_strict_failure(self) -> None:
        blocker, busy_port = _occupy_free_port()
        server: LanDropServer | None = None
        server_thread: threading.Thread | None = None
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                # Without auto_port_fallback, binding the occupied port must fail with OSError
                with self.assertRaises(OSError):
                    create_server(
                        host="127.0.0.1",
                        port=busy_port,
                        shared_dir=tmpdir,
                        token="strict-fail-token",
                        quiet=True,
                        auto_port_fallback=False,
                    )

                # With auto_port_fallback=True, server binds a subsequent free port and serves /api/info
                server = create_server(
                    host="127.0.0.1",
                    port=busy_port,
                    shared_dir=tmpdir,
                    token="fallback-ok-token",
                    quiet=True,
                    auto_port_fallback=True,
                    max_port_tries=20,
                )
                actual_port = server.server_address[1]
                self.assertGreater(actual_port, busy_port)
                self.assertLessEqual(actual_port, min(65535, busy_port + 20))

                server_thread = threading.Thread(
                    target=server.serve_forever,
                    kwargs={"poll_interval": 0.1},
                    daemon=True,
                )
                server_thread.start()

                conn = http.client.HTTPConnection("127.0.0.1", actual_port, timeout=5)
                try:
                    conn.request("GET", "/api/info", headers={"X-LanDrop-Token": "fallback-ok-token"})
                    resp = conn.getresponse()
                    raw = resp.read()
                    self.assertEqual(resp.status, 200)
                    info = json.loads(raw.decode("utf-8"))
                    self.assertEqual(info["port"], actual_port)
                    self.assertEqual(info["version"], __version__)
                finally:
                    conn.close()
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
            if server_thread is not None:
                server_thread.join(timeout=5.0)
                self.assertFalse(server_thread.is_alive())
            blocker.close()

    def test_cli_explicit_port_busy_exits_nonzero_without_fallback(self) -> None:
        blocker, busy_port = _occupy_free_port()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                stderr_buf = io.StringIO()
                with patch("sys.stderr", stderr_buf):
                    exit_code = cli_main(
                        [
                            "--host",
                            "127.0.0.1",
                            "--port",
                            str(busy_port),
                            "--dir",
                            tmpdir,
                            "--no-qr",
                        ]
                    )
                self.assertNotEqual(exit_code, 0)
                self.assertIn(str(busy_port), stderr_buf.getvalue())
        finally:
            blocker.close()

    def test_cli_default_port_auto_fallback_banner_notice(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            created_servers: list[LanDropServer] = []
            ready_event = threading.Event()
            orig_create_server = landrop_main.create_server

            def spy_create_server(**kwargs: object) -> LanDropServer:
                self.assertTrue(kwargs.get("auto_port_fallback"))
                self.assertEqual(kwargs.get("port"), 8000)
                # Bind ephemeral port 0 behind the scenes to avoid conflicting with host port 8000
                patched_kwargs = dict(kwargs)
                patched_kwargs["port"] = 0
                patched_kwargs["auto_port_fallback"] = False
                patched_kwargs["quiet"] = True
                srv = orig_create_server(**patched_kwargs)
                created_servers.append(srv)
                ready_event.set()
                return srv

            stdout_buf = io.StringIO()
            clean_env = {
                k: v for k, v in os.environ.items() if not k.startswith("LANDROP_")
            }
            with (
                patch.dict(os.environ, clean_env, clear=True),
                patch.object(landrop_main, "create_server", side_effect=spy_create_server),
                patch("sys.stdout", stdout_buf),
            ):
                exit_codes: list[int] = []

                def run_cli() -> None:
                    exit_codes.append(
                        cli_main(["--host", "127.0.0.1", "--dir", tmpdir, "--no-qr"])
                    )

                cli_thread = threading.Thread(target=run_cli, daemon=True)
                cli_thread.start()
                try:
                    self.assertTrue(ready_event.wait(timeout=3.0))
                    time.sleep(0.05)
                finally:
                    if created_servers:
                        created_servers[0].shutdown()
                    cli_thread.join(timeout=5.0)
                    self.assertFalse(cli_thread.is_alive())

            self.assertEqual(exit_codes, [0])
            self.assertEqual(len(created_servers), 1)
            banner = stdout_buf.getvalue()
            actual_port = created_servers[0].server_address[1]
            self.assertIn(str(actual_port), banner)
            self.assertIn("8000", banner)


class TestRound9EnvAndCliPrecedence(unittest.TestCase):
    """Verify LANDROP_* environment variables, blank handling, errors, and CLI precedence."""

    def test_env_variables_apply_and_blank_falls_back_to_defaults(self) -> None:
        parser = build_parser()

        # Blank whitespace values are treated as unset
        blank_env = {
            "LANDROP_HOST": "   ",
            "LANDROP_PORT": "\t ",
            "LANDROP_DIR": "",
            "LANDROP_TOKEN": "   ",
            "LANDROP_IP": " ",
            "LANDROP_READ_ONLY": "   ",
        }
        cfg_blank = resolve_runtime_config(parser, parser.parse_args([]), environ=blank_env)
        self.assertEqual(cfg_blank["host"], "0.0.0.0")
        self.assertEqual(cfg_blank["port"], 8000)
        self.assertTrue(cfg_blank["auto_port_fallback"])
        self.assertEqual(cfg_blank["shared_dir"], "./landrop_shared")
        self.assertIsNone(cfg_blank["token"])
        self.assertIsNone(cfg_blank["lan_ip"])
        self.assertFalse(cfg_blank["read_only"])

        # Populated env vars apply
        for truthy in ("1", "true", "YES"):
            with self.subTest(read_only_env=truthy):
                populated_env = {
                    "LANDROP_HOST": "127.0.0.1",
                    "LANDROP_PORT": "9123",
                    "LANDROP_DIR": "/tmp/landrop_env_dir",
                    "LANDROP_TOKEN": "env-secret-token",
                    "LANDROP_IP": "192.168.10.22",
                    "LANDROP_READ_ONLY": truthy,
                }
                cfg_env = resolve_runtime_config(
                    parser, parser.parse_args([]), environ=populated_env
                )
                self.assertEqual(cfg_env["host"], "127.0.0.1")
                self.assertEqual(cfg_env["port"], 9123)
                self.assertFalse(cfg_env["auto_port_fallback"])
                self.assertEqual(cfg_env["shared_dir"], "/tmp/landrop_env_dir")
                self.assertEqual(cfg_env["token"], "env-secret-token")
                self.assertEqual(cfg_env["lan_ip"], "192.168.10.22")
                self.assertTrue(cfg_env["read_only"])

    def test_cli_flags_override_env_variables(self) -> None:
        parser = build_parser()
        env = {
            "LANDROP_HOST": "0.0.0.0",
            "LANDROP_PORT": "9001",
            "LANDROP_DIR": "./env_dir",
            "LANDROP_TOKEN": "env-token",
            "LANDROP_IP": "192.168.1.10",
            "LANDROP_READ_ONLY": "1",
        }
        args = parser.parse_args(
            [
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--dir",
                "./cli_dir",
                "--token",
                "cli-token",
                "--ip",
                "10.0.0.8",
                "--no-read-only",
            ]
        )
        cfg = resolve_runtime_config(parser, args, environ=env)
        self.assertEqual(cfg["host"], "127.0.0.1")
        self.assertEqual(cfg["port"], 0)
        self.assertFalse(cfg["auto_port_fallback"])
        self.assertEqual(cfg["shared_dir"], "./cli_dir")
        self.assertEqual(cfg["token"], "cli-token")
        self.assertEqual(cfg["lan_ip"], "10.0.0.8")
        self.assertFalse(cfg["read_only"])

    def test_invalid_env_port_rejected_and_cli_main_applies_env(self) -> None:
        for bad_port in ("not-a-number", "-1", "65536"):
            with self.subTest(bad_port=bad_port):
                stderr_buf = io.StringIO()
                with (
                    patch.dict(os.environ, {"LANDROP_PORT": bad_port}, clear=False),
                    patch("sys.stderr", stderr_buf),
                    self.assertRaises(SystemExit) as ctx,
                ):
                    cli_main([])
                self.assertNotEqual(ctx.exception.code, 0)
                self.assertIn("LANDROP_PORT", stderr_buf.getvalue())

        with tempfile.TemporaryDirectory() as tmpdir:
            created_servers: list[LanDropServer] = []
            ready_event = threading.Event()
            orig_create_server = landrop_main.create_server

            def spy_create_server(**kwargs: object) -> LanDropServer:
                srv = orig_create_server(**kwargs, quiet=True)
                created_servers.append(srv)
                ready_event.set()
                return srv

            env_vars = {
                "LANDROP_HOST": "127.0.0.1",
                "LANDROP_PORT": "0",
                "LANDROP_DIR": tmpdir,
                "LANDROP_TOKEN": "env-live-token",
                "LANDROP_READ_ONLY": "1",
            }
            stdout_buf = io.StringIO()
            with (
                patch.dict(os.environ, env_vars, clear=False),
                patch.object(landrop_main, "create_server", side_effect=spy_create_server),
                patch("sys.stdout", stdout_buf),
            ):
                exit_codes: list[int] = []

                def run_cli() -> None:
                    exit_codes.append(cli_main(["--no-qr"]))

                cli_thread = threading.Thread(target=run_cli, daemon=True)
                cli_thread.start()
                try:
                    self.assertTrue(ready_event.wait(timeout=3.0))
                    time.sleep(0.05)
                finally:
                    if created_servers:
                        created_servers[0].shutdown()
                    cli_thread.join(timeout=5.0)
                    self.assertFalse(cli_thread.is_alive())

            self.assertEqual(exit_codes, [0])
            self.assertEqual(len(created_servers), 1)
            srv = created_servers[0]
            self.assertEqual(srv.token, "env-live-token")
            self.assertTrue(srv.read_only)
            self.assertEqual(srv.shared_dir, Path(tmpdir).resolve())


class TestRound9ClipboardPinAndEviction(unittest.TestCase):
    """Verify clipboard pinning, eviction protection, auth, and read-only enforcement."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.token = "round9-pin-token"
        self.server = LanDropServer(
            ("127.0.0.1", 0),
            shared_dir=self._tmpdir.name,
            token=self.token,
            quiet=True,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
        )
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)
        self.assertFalse(self.thread.is_alive())
        self._tmpdir.cleanup()

    def _http_request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        port: int | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, resp.read()
        finally:
            conn.close()

    def test_clipboard_store_unit_pin_ordering_and_all_pinned_eviction(self) -> None:
        store = ClipboardStore(max_items=5)
        items = [store.add_item(f"msg-{i}", "127.0.0.1") for i in range(5)]
        for item in items:
            self.assertFalse(item["pinned"])

        self.assertIsNone(store.toggle_pin("missing-id"))

        # Pin all 5 items, then add one more: oldest pinned must be evicted, new kept
        for item in items:
            toggled = store.toggle_pin(str(item["id"]))
            self.assertIsNotNone(toggled)
            self.assertTrue(toggled["pinned"])

        extra = store.add_item("msg-new", "127.0.0.1")
        listed = store.list_items()
        self.assertEqual(len(listed), 5)
        self.assertEqual([row["text"] for row in listed], ["msg-4", "msg-3", "msg-2", "msg-1", "msg-new"])
        self.assertEqual(listed[-1]["id"], extra["id"])

    def test_pin_endpoint_auth_404_empty_body_sse_and_55_item_eviction_protection(self) -> None:
        # Create one note
        st_create, _, raw_create = self._http_request(
            "POST",
            "/api/clipboard",
            body=json.dumps({"text": "important pinned note"}).encode("utf-8"),
            headers={"X-LanDrop-Token": self.token, "Content-Type": "application/json"},
        )
        self.assertEqual(st_create, 201)
        pinned_item = json.loads(raw_create.decode("utf-8"))
        pinned_id = str(pinned_item["id"])
        self.assertFalse(pinned_item["pinned"])

        # Missing / invalid token -> 401
        st_no_auth, _, _ = self._http_request("POST", f"/api/clipboard/{pinned_id}/pin", body=b"")
        self.assertEqual(st_no_auth, 401)
        st_bad_auth, _, _ = self._http_request(
            "POST",
            f"/api/clipboard/{pinned_id}/pin",
            body=b"",
            headers={"X-LanDrop-Token": "wrong-token"},
        )
        self.assertEqual(st_bad_auth, 401)

        # Nonexistent ID -> 404
        st_404, _, _ = self._http_request(
            "POST",
            "/api/clipboard/does-not-exist/pin",
            body=b"",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_404, 404)

        # Subscribe to SSE before pinning
        sse_conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            sse_conn.request(
                "GET",
                "/api/events",
                headers={"X-LanDrop-Token": self.token},
            )
            sse_resp = sse_conn.getresponse()
            self.assertEqual(sse_resp.status, 200)

            def read_sse_frame() -> str:
                lines: list[str] = []
                while True:
                    raw_line = sse_resp.fp.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8").rstrip("\r\n")
                    if line == "":
                        joined = "\n".join(lines)
                        if "event:" in joined:
                            return joined
                        lines.clear()
                        continue
                    lines.append(line)
                return ""

            hello_frame = read_sse_frame()
            self.assertIn("event: connected", hello_frame)

            # Empty body / Content-Length: 0 pin -> 200
            st_pin, _, raw_pin = self._http_request(
                "POST",
                f"/api/clipboard/{pinned_id}/pin",
                body=b"",
                headers={"X-LanDrop-Token": self.token, "Content-Length": "0"},
            )
            self.assertEqual(st_pin, 200)
            pin_resp_obj = json.loads(raw_pin.decode("utf-8"))
            self.assertTrue(pin_resp_obj["pinned"])

            update_frame = read_sse_frame()
            self.assertIn("event: update", update_frame)
            self.assertIn('"clipboard"', update_frame)
        finally:
            sse_conn.close()

        # Write 55 ordinary items; pinned item must survive and remain #1 out of 50
        for idx in range(MAX_CLIPBOARD_ITEMS + 5):
            st_add, _, _ = self._http_request(
                "POST",
                "/api/clipboard",
                body=json.dumps({"text": f"ordinary-{idx:02d}"}).encode("utf-8"),
                headers={"X-LanDrop-Token": self.token, "Content-Type": "application/json"},
            )
            self.assertEqual(st_add, 201)

        st_list, _, raw_list = self._http_request(
            "GET",
            "/api/clipboard",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_list, 200)
        items = json.loads(raw_list.decode("utf-8"))["items"]
        self.assertEqual(len(items), MAX_CLIPBOARD_ITEMS)
        self.assertEqual(items[0]["id"], pinned_id)
        self.assertEqual(items[0]["text"], "important pinned note")
        self.assertTrue(items[0]["pinned"])
        # Remaining 49 slots hold ordinary-54 down to ordinary-06
        self.assertEqual(
            [row["text"] for row in items[1:]],
            [f"ordinary-{idx:02d}" for idx in range(54, 5, -1)],
        )

        # Unpin with absent body (no Content-Length) -> 200 and restored to oldest position
        st_unpin, _, raw_unpin = self._http_request(
            "POST",
            f"/api/clipboard/{pinned_id}/pin",
            body=None,
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_unpin, 200)
        self.assertFalse(json.loads(raw_unpin.decode("utf-8"))["pinned"])

        st_list2, _, raw_list2 = self._http_request(
            "GET",
            "/api/clipboard",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_list2, 200)
        items2 = json.loads(raw_list2.decode("utf-8"))["items"]
        self.assertEqual(len(items2), MAX_CLIPBOARD_ITEMS)
        self.assertEqual(items2[-1]["id"], pinned_id)
        self.assertFalse(items2[-1]["pinned"])
        self.assertEqual(items2[0]["text"], "ordinary-54")

    def test_pin_blocked_in_read_only_mode_with_403(self) -> None:
        with tempfile.TemporaryDirectory() as ro_dir:
            ro_server = LanDropServer(
                ("127.0.0.1", 0),
                shared_dir=ro_dir,
                token="ro-pin-token",
                quiet=True,
                read_only=True,
            )
            seeded = ro_server.clipboard_store.add_item("readonly note", "127.0.0.1")
            ro_thread = threading.Thread(
                target=ro_server.serve_forever,
                kwargs={"poll_interval": 0.1},
                daemon=True,
            )
            ro_thread.start()
            try:
                st_403, _, raw_403 = self._http_request(
                    "POST",
                    f"/api/clipboard/{seeded['id']}/pin",
                    body=b"",
                    headers={"X-LanDrop-Token": "ro-pin-token"},
                    port=ro_server.server_address[1],
                )
                self.assertEqual(st_403, 403)
                self.assertEqual(json.loads(raw_403.decode("utf-8")), {"error": "read-only mode"})
                self.assertFalse(ro_server.clipboard_store.list_items()[0]["pinned"])
            finally:
                ro_server.shutdown()
                ro_server.server_close()
                ro_thread.join(timeout=5.0)
                self.assertFalse(ro_thread.is_alive())


class TestRound9ReleaseVersionDocsAndFrontend(unittest.TestCase):
    """Verify v1.1.0 release version, docs, FAQ, and CSP-safe v1.1.0 UI features."""

    def test_version_1_1_0_docs_and_cli_help(self) -> None:
        self.assertGreaterEqual(tuple(map(int, __version__.split("."))), (1, 1, 0))
        pyproject = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn(f'version = "{__version__}"', pyproject)

        changelog = (PROJECT_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("1.1.0", changelog)

        readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("v1.1.0", readme)
        self.assertIn("常见问题 FAQ", readme)
        for env_name in (
            "LANDROP_HOST",
            "LANDROP_PORT",
            "LANDROP_DIR",
            "LANDROP_TOKEN",
            "LANDROP_IP",
            "LANDROP_READ_ONLY",
        ):
            self.assertIn(env_name, readme)

        proc = subprocess.run(
            [sys.executable, "-m", "landrop", "--help"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("LANDROP_PORT", proc.stdout)

    def test_frontend_v1_1_0_features_and_csp_safety(self) -> None:
        static_dir = PROJECT_ROOT / "landrop" / "static"
        index_html = (static_dir / "index.html").read_text(encoding="utf-8")
        style_css = (static_dir / "style.css").read_text(encoding="utf-8")
        app_js = (static_dir / "app.js").read_text(encoding="utf-8")

        # Strict CSP & zero-CDN audit
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>", index_html, re.IGNORECASE))
        self.assertIsNone(re.search(r"\bon[a-z]+\s*=", index_html, re.IGNORECASE))
        parser = _Round9CspAuditParser()
        parser.feed(index_html)
        parser.close()
        self.assertEqual(parser.inline_event_attrs, [])
        self.assertEqual(parser.inline_scripts, [])

        for asset_text in (index_html, style_css, app_js):
            lowered = asset_text.lower()
            self.assertNotIn("http://", lowered)
            self.assertNotIn("https://", lowered)
            self.assertNotIn('src="//', lowered)
            self.assertNotIn('href="//', lowered)
            self.assertNotIn("url(//", lowered)
        self.assertNotIn("innerHTML", app_js)
        self.assertNotIn("javascript:", app_js.lower())
        self.assertNotIn("eval(", app_js)
        self.assertNotIn("new Function", app_js)

        # Dual view + lazy thumbnail grid + upload retry + clipboard pin markers
        for elem_id in ("view-list-btn", "view-grid-btn"):
            self.assertIn(elem_id, index_html)
            self.assertIn(elem_id, app_js)

        self.assertIn("landrop_file_view", app_js)
        self.assertIn("MAX_CONCURRENT_UPLOADS = 2", app_js)
        self.assertIn("排队中", app_js)
        self.assertIn("重试", app_js)
        self.assertIn("/pin", app_js)
        self.assertIn("置顶", app_js)
        self.assertIn("取消置顶", app_js)
        self.assertIn('loading = "lazy"', app_js)
        self.assertIn("object-fit: cover", style_css)
        self.assertIn(".file-list.is-grid", style_css)
        self.assertIn(".clip-item.is-pinned", style_css)


if __name__ == "__main__":
    unittest.main()
