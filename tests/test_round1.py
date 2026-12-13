"""Round 1 automated verification tests for LanDrop."""

from __future__ import annotations

from datetime import datetime
import http.client
import ipaddress
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

from landrop import __version__
from landrop.__main__ import build_parser
from landrop.network import build_access_url, get_lan_ip
from landrop.server import LanDropServer
from landrop.storage import MAX_CLIPBOARD_BYTES, MAX_CLIPBOARD_ITEMS, ClipboardStore


class TestNetworkHelpers(unittest.TestCase):
    """Tests for LAN IPv4 discovery and access URL formatting."""

    def test_get_lan_ip_returns_valid_ipv4(self) -> None:
        ip = get_lan_ip()
        addr = ipaddress.IPv4Address(ip)
        self.assertEqual(addr.version, 4)

    def test_get_lan_ip_fallback_skips_loopback_and_link_local(self) -> None:
        fake_addrinfo = [
            (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("127.0.0.1", 0)),
            (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("169.254.12.34", 0)),
            (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("192.168.50.10", 0)),
        ]
        with (
            patch("landrop.network._probe_udp_route_ip", return_value=None),
            patch("landrop.network.socket.getaddrinfo", return_value=fake_addrinfo),
        ):
            self.assertEqual(get_lan_ip(), "192.168.50.10")

    def test_get_lan_ip_final_fallback_is_loopback(self) -> None:
        with (
            patch("landrop.network._probe_udp_route_ip", return_value=None),
            patch("landrop.network.socket.getaddrinfo", side_effect=OSError("no dns")),
        ):
            self.assertEqual(get_lan_ip(), "127.0.0.1")

    def test_build_access_url_encodes_token(self) -> None:
        url = build_access_url("192.168.1.42", 8000, "ab+c/d=e&f")
        self.assertEqual(
            url,
            "http://192.168.1.42:8000/?token=ab%2Bc%2Fd%3De%26f",
        )


class TestClipboardStoreUnit(unittest.TestCase):
    """Direct unit tests for ClipboardStore limits and ordering."""

    def test_max_items_retention_newest_first(self) -> None:
        store = ClipboardStore()
        for idx in range(MAX_CLIPBOARD_ITEMS + 5):
            store.add_item(f"item-{idx}", "127.0.0.1")
        items = store.list_items()
        self.assertEqual(len(items), MAX_CLIPBOARD_ITEMS)
        self.assertEqual(items[0]["text"], f"item-{MAX_CLIPBOARD_ITEMS + 4}")
        self.assertEqual(items[-1]["text"], "item-5")


class TestRound1Server(unittest.TestCase):
    """Integration tests against a live LanDropServer bound to port 0."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.token = "test-secret+token/123="
        self.server = LanDropServer(
            ("127.0.0.1", 0),
            shared_dir=self._tmpdir.name,
            token=self.token,
            quiet=True,
        )
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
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

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        req_headers = dict(headers or {})
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body,
            headers=req_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as err:
            try:
                return err.code, dict(err.headers.items()), err.read()
            finally:
                err.close()

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"X-LanDrop-Token": self.token}
        if extra:
            headers.update(extra)
        return headers

    def test_auth_required_on_all_api_endpoints(self) -> None:
        endpoints = [
            ("GET", "/api/info", None),
            ("GET", "/api/clipboard", None),
            ("POST", "/api/clipboard", json.dumps({"text": "hello"}).encode("utf-8")),
            ("DELETE", "/api/clipboard/nonexistent", None),
            ("GET", "/api/unknown", None),
        ]
        for method, path, body in endpoints:
            status, _, data = self._request(method, path, body=body)
            self.assertEqual(status, 401, f"Expected 401 without token on {method} {path}")
            self.assertIn("error", json.loads(data.decode("utf-8")))

            status_bad, _, _ = self._request(
                method,
                path,
                body=body,
                headers={"X-LanDrop-Token": "wrong-token"},
            )
            self.assertEqual(status_bad, 401, f"Expected 401 with bad token on {method} {path}")

            encoded_bad = urllib.parse.quote("wrong-token", safe="")
            status_bad_q, _, _ = self._request(
                method,
                f"{path}?token={encoded_bad}",
                body=body,
            )
            self.assertEqual(status_bad_q, 401)

    def test_auth_accepts_header_and_query_token_and_info_endpoint(self) -> None:
        status, headers, data = self._request("GET", "/api/info", headers=self._auth_headers())
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        info = json.loads(data.decode("utf-8"))
        self.assertEqual(info["version"], __version__)
        self.assertEqual(info["port"], self.port)
        ipaddress.IPv4Address(info["lan_ip"])
        self.assertTrue(info["hostname"])

        encoded_token = urllib.parse.quote(self.token, safe="")
        status_q, _, data_q = self._request("GET", f"/api/info?token={encoded_token}")
        self.assertEqual(status_q, 200)
        self.assertEqual(json.loads(data_q.decode("utf-8"))["port"], self.port)

    def test_clipboard_roundtrip_unicode_multiline_markdown_and_xss(self) -> None:
        samples = [
            "你好，LanDrop 局域网剪贴板测试！",
            "第一行\n    缩进四个空格\n\t制表符缩进\n末尾行",
            "# Markdown 标题\n\n- 列表项 1\n- `inline code`\n\n```python\nprint('ok')\n```",
            "<script>alert(1)</script><img src=x onerror=alert('xss')>",
        ]
        created_ids: list[str] = []
        for text in samples:
            body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
            status, headers, resp_bytes = self._request(
                "POST",
                "/api/clipboard",
                body=body,
                headers=self._auth_headers({"Content-Type": "application/json"}),
            )
            self.assertEqual(status, 201)
            self.assertEqual(headers.get("Cache-Control"), "no-store")
            item = json.loads(resp_bytes.decode("utf-8"))
            self.assertEqual(item["text"], text)
            self.assertEqual(item["sender"], "127.0.0.1")
            self.assertTrue(item["id"])
            datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
            created_ids.append(item["id"])

        status_list, _, list_bytes = self._request(
            "GET",
            "/api/clipboard",
            headers=self._auth_headers(),
        )
        self.assertEqual(status_list, 200)
        items = json.loads(list_bytes.decode("utf-8"))["items"]
        self.assertEqual([item["text"] for item in items], list(reversed(samples)))
        self.assertEqual([item["id"] for item in items], list(reversed(created_ids)))

    def test_clipboard_validation_and_size_limits(self) -> None:
        invalid_payloads = [
            b"",
            b"{invalid json",
            b"[]",
            b"{}",
            json.dumps({"text": None}).encode("utf-8"),
            json.dumps({"text": 123}).encode("utf-8"),
            json.dumps({"text": ""}).encode("utf-8"),
            json.dumps({"text": "   \n\t  "}).encode("utf-8"),
        ]
        for payload in invalid_payloads:
            status, _, _ = self._request(
                "POST",
                "/api/clipboard",
                body=payload,
                headers=self._auth_headers({"Content-Type": "application/json"}),
            )
            self.assertEqual(status, 400, f"Expected 400 for payload {payload!r}")

        # Missing and malformed Content-Length via raw socket
        for raw_req in (
            (
                f"POST /api/clipboard HTTP/1.0\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"X-LanDrop-Token: {self.token}\r\n"
                f"\r\n"
            ).encode("ascii"),
            (
                f"POST /api/clipboard HTTP/1.0\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"X-LanDrop-Token: {self.token}\r\n"
                f"Content-Length: not-a-number\r\n"
                f"\r\n"
            ).encode("ascii"),
        ):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                sock.sendall(raw_req)
                raw_resp = sock.recv(4096).decode("utf-8", errors="replace")
            self.assertTrue(raw_resp.startswith("HTTP/1.0 400"))

        # Oversized Content-Length rejected with 413 immediately without reading body
        oversized_header_req = (
            f"POST /api/clipboard HTTP/1.0\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"X-LanDrop-Token: {self.token}\r\n"
            f"Content-Length: 10000000\r\n"
            f"\r\n"
        ).encode("ascii")
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(oversized_header_req)
            raw_resp = sock.recv(4096).decode("utf-8", errors="replace")
        self.assertTrue(raw_resp.startswith("HTTP/1.0 413"))

        # Exact 1 MiB UTF-8 succeeds
        exact_1mib = json.dumps({"text": "a" * MAX_CLIPBOARD_BYTES}).encode("utf-8")
        status_exact, _, _ = self._request(
            "POST",
            "/api/clipboard",
            body=exact_1mib,
            headers=self._auth_headers({"Content-Type": "application/json"}),
        )
        self.assertEqual(status_exact, 201)

        # Exceeding 1 MiB UTF-8 returns 413 (ASCII & multi-byte UTF-8)
        over_ascii = json.dumps({"text": "a" * (MAX_CLIPBOARD_BYTES + 1)}).encode("utf-8")
        status_over_ascii, _, _ = self._request(
            "POST",
            "/api/clipboard",
            body=over_ascii,
            headers=self._auth_headers({"Content-Type": "application/json"}),
        )
        self.assertEqual(status_over_ascii, 413)

        over_utf8_chars = "中" * ((MAX_CLIPBOARD_BYTES // 3) + 1)
        over_utf8 = json.dumps({"text": over_utf8_chars}, ensure_ascii=False).encode("utf-8")
        status_over_utf8, _, _ = self._request(
            "POST",
            "/api/clipboard",
            body=over_utf8,
            headers=self._auth_headers({"Content-Type": "application/json"}),
        )
        self.assertEqual(status_over_utf8, 413)

    def test_delete_clipboard_item_and_404(self) -> None:
        body = json.dumps({"text": "to be deleted"}).encode("utf-8")
        status, _, data = self._request(
            "POST",
            "/api/clipboard",
            body=body,
            headers=self._auth_headers({"Content-Type": "application/json"}),
        )
        self.assertEqual(status, 201)
        item_id = json.loads(data.decode("utf-8"))["id"]

        del_status, _, del_data = self._request(
            "DELETE",
            f"/api/clipboard/{item_id}",
            headers=self._auth_headers(),
        )
        self.assertEqual(del_status, 200)
        self.assertTrue(json.loads(del_data.decode("utf-8"))["deleted"])

        del_again_status, _, _ = self._request(
            "DELETE",
            f"/api/clipboard/{item_id}",
            headers=self._auth_headers(),
        )
        self.assertEqual(del_again_status, 404)

        _, _, list_bytes = self._request(
            "GET",
            "/api/clipboard",
            headers=self._auth_headers(),
        )
        self.assertEqual(json.loads(list_bytes.decode("utf-8"))["items"], [])

    def test_static_resources_mime_and_no_external_cdn(self) -> None:
        routes = [
            ("/", "text/html; charset=utf-8"),
            ("/static/index.html", "text/html; charset=utf-8"),
            ("/static/style.css", "text/css; charset=utf-8"),
            ("/static/app.js", "application/javascript; charset=utf-8"),
        ]
        for path, expected_mime in routes:
            status, headers, content = self._request("GET", path)
            self.assertEqual(status, 200, f"Expected 200 on {path}")
            self.assertEqual(headers.get("Content-Type"), expected_mime)
            text = content.decode("utf-8")
            self.assertNotIn("http://", text.lower())
            self.assertNotIn("https://", text.lower())
            if path.endswith(".js"):
                self.assertNotIn("innerHTML", text)

    def test_static_path_traversal_blocked_raw_http_client(self) -> None:
        traversal_paths = [
            "/static/../server.py",
            "/static/%2e%2e/server.py",
            "/static/%2e%2e%2f__init__.py",
            "/static/..%5cserver.py",
            "/static//etc/passwd",
        ]
        for raw_path in traversal_paths:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                conn.request("GET", raw_path)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace")
                self.assertIn(resp.status, (403, 404), f"Traversal not blocked: {raw_path}")
                self.assertNotIn("LanDropServer", body)
            finally:
                conn.close()

    def test_concurrent_post_clipboard_10_threads(self) -> None:
        thread_count = 10
        per_thread = 5
        barrier = threading.Barrier(thread_count)
        errors: list[BaseException] = []
        statuses: list[int] = []
        lock = threading.Lock()

        def worker(worker_id: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                for idx in range(per_thread):
                    payload = json.dumps(
                        {"text": f"worker-{worker_id}-msg-{idx}"}
                    ).encode("utf-8")
                    status, _, _ = self._request(
                        "POST",
                        "/api/clipboard",
                        body=payload,
                        headers=self._auth_headers({"Content-Type": "application/json"}),
                    )
                    with lock:
                        statuses.append(status)
            except BaseException as exc:  # pragma: no cover - captured for assertion
                with lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(i,))
            for i in range(thread_count)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(statuses), thread_count * per_thread)
        self.assertTrue(all(code == 201 for code in statuses))

        status, _, data = self._request(
            "GET",
            "/api/clipboard",
            headers=self._auth_headers(),
        )
        self.assertEqual(status, 200)
        items = json.loads(data.decode("utf-8"))["items"]
        expected_texts = {
            f"worker-{w}-msg-{i}"
            for w in range(thread_count)
            for i in range(per_thread)
        }
        actual_texts = {item["text"] for item in items}
        self.assertEqual(len(items), thread_count * per_thread)
        self.assertEqual(actual_texts, expected_texts)


class TestCliParser(unittest.TestCase):
    """Verify CLI parser defaults and options."""

    def test_defaults_and_port_zero(self) -> None:
        parser = build_parser()
        defaults = parser.parse_args([])
        self.assertEqual(defaults.host, "0.0.0.0")
        self.assertEqual(defaults.port, 8000)
        self.assertEqual(defaults.dir, "./landrop_shared")
        self.assertIsNone(defaults.token)

        custom = parser.parse_args(
            ["--host", "127.0.0.1", "--port", "0", "--dir", str(Path(".")), "--token", "abc"]
        )
        self.assertEqual(custom.host, "127.0.0.1")
        self.assertEqual(custom.port, 0)
        self.assertEqual(custom.token, "abc")


if __name__ == "__main__":
    unittest.main()
