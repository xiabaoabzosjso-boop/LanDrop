"""Round 6 automated tests for multi-NIC IP switching, batch delete, clipboard clear, and UI."""

from __future__ import annotations

import http.client
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.parse
import xml.etree.ElementTree as ET

from landrop import __version__
from landrop.__main__ import build_parser, main as cli_main
from landrop.network import get_lan_ip, list_lan_ips, rank_lan_ips
from landrop.server import LanDropServer
from landrop.storage import CHUNK_SIZE, ClipboardStore

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestMultiNicNetworkRanking(unittest.TestCase):
    """Unit tests for multi-NIC IPv4 filtering, deduplication, and priority ranking."""

    def test_rank_lan_ips_deduplicates_filters_and_orders_by_lan_priority(self) -> None:
        raw = [
            "127.0.0.1",
            "169.254.10.2",
            "198.18.0.1",
            "172.20.0.5",
            "10.0.0.8",
            "192.168.1.50",
            "192.168.1.50",
        ]
        ranked = rank_lan_ips(raw)
        self.assertEqual(
            ranked,
            ["192.168.1.50", "10.0.0.8", "172.20.0.5", "198.18.0.1"],
        )
        self.assertNotIn("127.0.0.1", ranked)
        self.assertNotIn("169.254.10.2", ranked)
        self.assertEqual(ranked[0], "192.168.1.50")
        self.assertEqual(ranked[-1], "198.18.0.1")

    def test_rank_lan_ips_handles_invalid_and_empty_with_loopback_fallback(self) -> None:
        self.assertEqual(
            rank_lan_ips(["127.0.1.1", "169.254.1.2", "0.0.0.0", "224.0.0.1", "bad-ip", "::1"]),
            ["127.0.0.1"],
        )
        self.assertEqual(rank_lan_ips([]), ["127.0.0.1"])

    def test_list_lan_ips_and_get_lan_ip_combine_udp_and_getaddrinfo(self) -> None:
        fake_addrinfo = [
            (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("127.0.0.1", 0)),
            (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("169.254.42.9", 0)),
            (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("172.17.0.1", 0)),
            (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("192.168.31.88", 0)),
            (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("10.0.0.12", 0)),
        ]
        with (
            patch("landrop.network._probe_udp_route_ip", return_value="198.18.0.1"),
            patch("landrop.network.socket.getaddrinfo", return_value=fake_addrinfo),
        ):
            ips = list_lan_ips()
            self.assertEqual(
                ips,
                ["192.168.31.88", "10.0.0.12", "172.17.0.1", "198.18.0.1"],
            )
            self.assertEqual(get_lan_ip(), "192.168.31.88")


class TestClipboardStoreClear(unittest.TestCase):
    """Direct unit tests for ClipboardStore.clear()."""

    def test_clear_returns_count_and_empties_store(self) -> None:
        store = ClipboardStore()
        self.assertEqual(store.clear(), 0)
        store.add_item("first", "127.0.0.1")
        store.add_item("second", "127.0.0.1")
        self.assertEqual(store.clear(), 2)
        self.assertEqual(store.list_items(), [])
        self.assertEqual(store.clear(), 0)


class TestRound6Server(unittest.TestCase):
    """Integration tests for Round 6 server endpoints and security constraints."""

    def setUp(self) -> None:
        self._outer_tmpdir = tempfile.TemporaryDirectory()
        self.shared_dir = Path(self._outer_tmpdir.name) / "shared"
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        self.token = "round6-secret+token/666="
        self.candidate_ips = ["192.168.1.50", "10.0.0.8", "172.20.0.5"]
        with patch("landrop.server.list_lan_ips", return_value=list(self.candidate_ips)):
            self.server = LanDropServer(
                ("127.0.0.1", 0),
                shared_dir=self.shared_dir,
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
        self._outer_tmpdir.cleanup()

    def _http_request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            chunks: list[bytes] = []
            while True:
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                chunks.append(chunk)
            return resp.status, resp_headers, b"".join(chunks)
        finally:
            conn.close()

    def _upload_file(self, filename: str, data: bytes) -> dict[str, object]:
        headers = {
            "X-LanDrop-Token": self.token,
            "X-File-Name": urllib.parse.quote(filename, safe=""),
            "Content-Length": str(len(data)),
        }
        status, _, raw = self._http_request("POST", "/api/files", body=data, headers=headers)
        self.assertEqual(status, 201)
        return json.loads(raw.decode("utf-8"))

    @staticmethod
    def _read_sse_event(
        resp: http.client.HTTPResponse,
        timeout: float = 2.0,
    ) -> tuple[str | None, str | None, str | None]:
        deadline = time.monotonic() + timeout
        event_name: str | None = None
        data_lines: list[str] = []
        comment_line: str | None = None
        while time.monotonic() < deadline:
            raw_line = resp.readline()
            if not raw_line:
                return None, None, None
            line = raw_line.decode("utf-8").rstrip("\r\n")
            if line == "":
                if event_name is not None or data_lines:
                    return event_name, "\n".join(data_lines), None
                if comment_line is not None:
                    return None, None, comment_line
                continue
            if line.startswith(":"):
                comment_line = line
                continue
            if line.startswith("event:"):
                event_name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].strip())
        raise TimeoutError("Timed out waiting for SSE event")

    def test_version_and_info_includes_lan_ips_and_override_ip(self) -> None:
        version_tuple = tuple(int(part) for part in __version__.split("."))
        self.assertGreaterEqual(version_tuple, (0, 3, 0))
        st, _, raw = self._http_request(
            "GET",
            "/api/info",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st, 200)
        info = json.loads(raw.decode("utf-8"))
        self.assertEqual(info["version"], __version__)
        self.assertEqual(info["lan_ip"], "192.168.1.50")
        self.assertEqual(info["lan_ips"], self.candidate_ips)

        # Explicit lan_ip override keeps itself in lan_ips whitelist
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch("landrop.server.list_lan_ips", return_value=["192.168.1.50", "10.0.0.8"]),
        ):
            custom_srv = LanDropServer(
                ("127.0.0.1", 0),
                shared_dir=tmpdir,
                token="custom-token",
                lan_ip="10.0.0.8",
                quiet=True,
            )
            try:
                custom_info = custom_srv.get_info()
                self.assertEqual(custom_info["lan_ip"], "10.0.0.8")
                self.assertEqual(custom_info["lan_ips"], ["10.0.0.8", "192.168.1.50"])
            finally:
                custom_srv.server_close()

    def test_qr_svg_ip_whitelist_validation(self) -> None:
        # Unauthenticated rejected with 401
        st_401, _, _ = self._http_request("GET", "/api/qr.svg?ip=192.168.1.50")
        self.assertEqual(st_401, 401)

        # Default and every whitelisted candidate IP succeed with valid distinct SVGs
        svgs: dict[str, bytes] = {}
        for ip_param in (None, *self.candidate_ips):
            path = "/api/qr.svg" if ip_param is None else f"/api/qr.svg?ip={ip_param}"
            st, hdrs, body = self._http_request(
                "GET",
                path,
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertEqual(st, 200, f"Expected 200 for {path}")
            self.assertTrue(hdrs.get("content-type", "").startswith("image/svg+xml"))
            root = ET.fromstring(body.decode("utf-8"))
            self.assertTrue(root.tag.endswith("svg"))
            if ip_param is not None:
                svgs[ip_param] = body

        self.assertNotEqual(svgs["192.168.1.50"], svgs["10.0.0.8"])

        # Non-host or invalid IP strings rejected with 400 JSON
        for bad_ip in ("8.8.8.8", "127.0.0.1", "invalid", "", "0.0.0.0", "255.255.255.255", "::1"):
            encoded_ip = urllib.parse.quote(bad_ip, safe="")
            st_bad, hdrs_bad, body_bad = self._http_request(
                "GET",
                f"/api/qr.svg?ip={encoded_ip}",
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertEqual(st_bad, 400, f"Expected 400 for ?ip={bad_ip!r}")
            self.assertTrue(hdrs_bad.get("content-type", "").startswith("application/json"))
            self.assertIn("error", json.loads(body_bad.decode("utf-8")))

        st_dup, _, _ = self._http_request(
            "GET",
            "/api/qr.svg?ip=192.168.1.50&ip=10.0.0.8",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_dup, 400)

    def test_delete_clipboard_clear_all_auth_and_sse(self) -> None:
        # Unauthenticated / bad token -> 401
        st_no, _, _ = self._http_request("DELETE", "/api/clipboard")
        self.assertEqual(st_no, 401)
        st_bad, _, _ = self._http_request(
            "DELETE",
            "/api/clipboard",
            headers={"X-LanDrop-Token": "wrong"},
        )
        self.assertEqual(st_bad, 401)

        encoded_token = urllib.parse.quote(self.token, safe="")
        sse_conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            sse_conn.request("GET", f"/api/events?token={encoded_token}")
            sse_resp = sse_conn.getresponse()
            self.assertEqual(sse_resp.status, 200)
            self._read_sse_event(sse_resp)  # : connected
            self._read_sse_event(sse_resp)  # event: connected

            for idx in range(3):
                body = json.dumps({"text": f"clear-item-{idx}"}).encode("utf-8")
                st_post, _, _ = self._http_request(
                    "POST",
                    "/api/clipboard",
                    body=body,
                    headers={
                        "X-LanDrop-Token": self.token,
                        "Content-Type": "application/json",
                    },
                )
                self.assertEqual(st_post, 201)
                ev_name, _, _ = self._read_sse_event(sse_resp)
                self.assertEqual(ev_name, "update")

            st_clear, _, clear_raw = self._http_request(
                "DELETE",
                "/api/clipboard",
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertEqual(st_clear, 200)
            self.assertEqual(json.loads(clear_raw.decode("utf-8")), {"cleared": 3})

            ev_clear_name, ev_clear_data, _ = self._read_sse_event(sse_resp)
            self.assertEqual(ev_clear_name, "update")
            self.assertEqual(json.loads(ev_clear_data or "{}")["kind"], "clipboard")

            st_list, _, list_raw = self._http_request(
                "GET",
                "/api/clipboard",
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertEqual(st_list, 200)
            self.assertEqual(json.loads(list_raw.decode("utf-8"))["items"], [])
        finally:
            sse_conn.close()

    def test_batch_delete_files_auth_validation_atomic_safety_and_sse(self) -> None:
        sample_body = json.dumps({"files": ["a.txt"]}).encode("utf-8")
        # Auth checks -> 401
        st_no, _, _ = self._http_request(
            "POST",
            "/api/files/batch-delete",
            body=sample_body,
            headers={"Content-Type": "application/json", "Content-Length": str(len(sample_body))},
        )
        self.assertEqual(st_no, 401)
        st_bad, _, _ = self._http_request(
            "POST",
            "/api/files/batch-delete",
            body=sample_body,
            headers={
                "X-LanDrop-Token": "wrong",
                "Content-Type": "application/json",
                "Content-Length": str(len(sample_body)),
            },
        )
        self.assertEqual(st_bad, 401)

        # Bad payloads -> 400
        for bad_payload in (
            b"",
            b"{invalid",
            b"[]",
            b"{}",
            json.dumps({"files": []}).encode("utf-8"),
            json.dumps({"files": "a.txt"}).encode("utf-8"),
            json.dumps({"files": [123]}).encode("utf-8"),
            json.dumps({"files": [""]}).encode("utf-8"),
        ):
            st_400, _, _ = self._http_request(
                "POST",
                "/api/files/batch-delete",
                body=bad_payload,
                headers={
                    "X-LanDrop-Token": self.token,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(bad_payload)),
                },
            )
            self.assertEqual(st_400, 400, f"Expected 400 for payload {bad_payload!r}")

        # Seed files
        self._upload_file("one.txt", b"file-one")
        self._upload_file("two.md", b"# two")
        self._upload_file("good.txt", b"must-survive-evil-batch")

        # Atomic rejection: if ANY entry fails path validation, NO files are deleted
        for evil_entry in ("../server.py", r"..\server.py", "sub/x.txt", "temp.part", ".", "..", ""):
            evil_payload = json.dumps({"files": ["good.txt", evil_entry]}).encode("utf-8")
            st_evil, _, raw_evil = self._http_request(
                "POST",
                "/api/files/batch-delete",
                body=evil_payload,
                headers={
                    "X-LanDrop-Token": self.token,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(evil_payload)),
                },
            )
            self.assertIn(st_evil, (400, 403), f"Expected 400/403 for {evil_entry!r}")
            self.assertNotIn("LanDropServer", raw_evil.decode("utf-8", errors="replace"))
            self.assertTrue(
                (self.shared_dir / "good.txt").is_file(),
                f"good.txt was deleted despite invalid sibling {evil_entry!r}",
            )

        # Valid batch delete with 2 existing + 1 nonexistent triggers SSE files update
        encoded_token = urllib.parse.quote(self.token, safe="")
        sse_conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            sse_conn.request("GET", f"/api/events?token={encoded_token}")
            sse_resp = sse_conn.getresponse()
            self.assertEqual(sse_resp.status, 200)
            self._read_sse_event(sse_resp)  # : connected
            self._read_sse_event(sse_resp)  # event: connected

            req_payload = json.dumps(
                {"files": ["one.txt", "two.md", "does-not-exist.bin"]}
            ).encode("utf-8")
            st_del, _, del_raw = self._http_request(
                "POST",
                "/api/files/batch-delete",
                body=req_payload,
                headers={
                    "X-LanDrop-Token": self.token,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(req_payload)),
                },
            )
            self.assertEqual(st_del, 200)
            result = json.loads(del_raw.decode("utf-8"))
            self.assertEqual(result["deleted"], ["one.txt", "two.md"])
            self.assertEqual(result["not_found"], ["does-not-exist.bin"])

            ev_name, ev_data, _ = self._read_sse_event(sse_resp)
            self.assertEqual(ev_name, "update")
            self.assertEqual(json.loads(ev_data or "{}")["kind"], "files")

            self.assertFalse((self.shared_dir / "one.txt").exists())
            self.assertFalse((self.shared_dir / "two.md").exists())
            self.assertTrue((self.shared_dir / "good.txt").is_file())
        finally:
            sse_conn.close()


class TestCliRound6(unittest.TestCase):
    """CLI tests for --ip option and validation."""

    def test_cli_help_includes_ip_flag(self) -> None:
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
        self.assertIn("--ip", proc.stdout)

    def test_cli_ip_parser_and_invalid_ip_rejection(self) -> None:
        parser = build_parser()
        parsed = parser.parse_args(["--ip", "192.168.1.50"])
        self.assertEqual(parsed.ip, "192.168.1.50")

        for bad_ip in ("not-an-ip", "0.0.0.0", "255.255.255.255", "::1", ""):
            stderr_buf = io.StringIO()
            with patch("sys.stderr", stderr_buf), self.assertRaises(SystemExit) as ctx:
                cli_main(["--ip", bad_ip])
            self.assertNotEqual(ctx.exception.code, 0)
            self.assertIn("--ip", stderr_buf.getvalue())


class TestRound6FrontendAssets(unittest.TestCase):
    """Verify Round 6 UI controls and XSS/CDN safety invariants."""

    def test_frontend_round6_elements_and_safe_linkification(self) -> None:
        static_dir = PROJECT_ROOT / "landrop" / "static"
        index_html = (static_dir / "index.html").read_text(encoding="utf-8")
        style_css = (static_dir / "style.css").read_text(encoding="utf-8")
        app_js = (static_dir / "app.js").read_text(encoding="utf-8")

        for element_id in (
            "theme-toggle-btn",
            "qr-ip-badge",
            "qr-ip-select",
            "file-sort-select",
            "batch-delete-btn",
            "clear-clipboard-btn",
        ):
            self.assertIn(element_id, index_html)
            self.assertIn(element_id, app_js)

        self.assertIn("prefers-color-scheme", style_css)
        self.assertIn("data-theme", style_css)
        self.assertIn("data-theme", app_js)
        self.assertIn("localStorage", app_js)
        self.assertIn("/api/files/batch-delete", app_js)
        self.assertIn("/api/clipboard", app_js)
        self.assertIn("noopener noreferrer", app_js)
        self.assertIn('createElement("a")', app_js)
        self.assertIn("createTextNode", app_js)

        for asset_text in (index_html, style_css, app_js):
            lowered = asset_text.lower()
            self.assertNotIn("http://", lowered)
            self.assertNotIn("https://", lowered)
        self.assertNotIn("innerHTML", app_js)
        self.assertNotIn("javascript:", app_js.lower())


if __name__ == "__main__":
    unittest.main()
