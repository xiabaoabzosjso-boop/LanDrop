"""Round 8 automated tests for v1.0.0 security headers, CSP, 429 rate limit, read-only mode, and streaming SHA-256."""

from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import http.client
import io
import json
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.parse
import zipfile

from landrop import __version__
import landrop.__main__ as landrop_main
from landrop.__main__ import build_parser, main as cli_main
from landrop.server import LanDropServer
from landrop.storage import (
    CHUNK_SIZE,
    FileStore,
    InvalidFilenameError,
    PathSecurityError,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _CspAuditHTMLParser(HTMLParser):
    """Collect script tags and inline event/style attributes from an HTML document."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.scripts: list[tuple[dict[str, str | None], str]] = []
        self.inline_event_attrs: list[tuple[str, str]] = []
        self._in_script = False
        self._current_script_attrs: dict[str, str | None] = {}
        self._current_script_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        for attr_name, _ in attrs:
            if attr_name.lower().startswith("on"):
                self.inline_event_attrs.append((tag, attr_name))
        if tag.lower() == "script":
            self._in_script = True
            self._current_script_attrs = attr_map
            self._current_script_chunks = []

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._current_script_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_script:
            self.scripts.append(
                (self._current_script_attrs, "".join(self._current_script_chunks))
            )
            self._in_script = False
            self._current_script_attrs = {}
            self._current_script_chunks = []


class TestRound8FileStoreSha256Unit(unittest.TestCase):
    """Unit tests for FileStore.compute_sha256 streaming and confinement."""

    def test_compute_sha256_empty_multichunk_chinese_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = FileStore(root)

            empty_file = root / "empty.bin"
            empty_file.write_bytes(b"")
            empty_res = store.compute_sha256("empty.bin")
            self.assertEqual(empty_res["name"], "empty.bin")
            self.assertEqual(empty_res["size"], 0)
            self.assertEqual(empty_res["sha256"], hashlib.sha256(b"").hexdigest())

            payload = random.Random(202608).randbytes(CHUNK_SIZE * 3 + 517)
            big_name = "校验样本-测试.bin"
            (root / big_name).write_bytes(payload)
            big_res = store.compute_sha256(big_name)
            self.assertEqual(big_res["name"], big_name)
            self.assertEqual(big_res["size"], len(payload))
            self.assertEqual(big_res["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertRegex(str(big_res["sha256"]), r"^[0-9a-f]{64}$")

            (root / "inprogress.part").write_bytes(b"partial")
            for bad_name in ("", ".", "..", "../secret.txt", r"..\secret.txt", "sub/a.txt", "inprogress.part"):
                if bad_name == "":
                    with self.assertRaises(InvalidFilenameError):
                        store.compute_sha256(bad_name)
                else:
                    with self.assertRaises(PathSecurityError):
                        store.compute_sha256(bad_name)

            with self.assertRaises(FileNotFoundError):
                store.compute_sha256("missing.bin")


class TestRound8SecurityAndSha256Server(unittest.TestCase):
    """Integration tests for security headers, CSP, 429 rate limit, and SHA-256 endpoint."""

    def setUp(self) -> None:
        self._outer_tmpdir = tempfile.TemporaryDirectory()
        self.shared_dir = Path(self._outer_tmpdir.name) / "shared"
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        self.token = "round8-secret+token/100="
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

    def _upload_file(self, filename: str, data: bytes) -> tuple[int, dict[str, str], bytes]:
        headers = {
            "X-LanDrop-Token": self.token,
            "X-File-Name": urllib.parse.quote(filename, safe=""),
            "Content-Length": str(len(data)),
        }
        return self._http_request("POST", "/api/files", body=data, headers=headers)

    def test_security_headers_and_strict_csp_across_responses(self) -> None:
        st_root, hdr_root, html_bytes = self._http_request("GET", "/")
        self.assertEqual(st_root, 200)
        self.assertEqual(hdr_root.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdr_root.get("x-frame-options"), "DENY")
        self.assertEqual(hdr_root.get("referrer-policy"), "no-referrer")
        csp = hdr_root.get("content-security-policy", "")
        for directive in (
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data: blob:",
            "connect-src 'self'",
            "base-uri 'none'",
            "frame-ancestors 'none'",
        ):
            self.assertIn(directive, csp)
        self.assertNotIn("'unsafe-eval'", csp)

        html_text = html_bytes.decode("utf-8")
        parser = _CspAuditHTMLParser()
        parser.feed(html_text)
        parser.close()
        self.assertEqual(parser.inline_event_attrs, [])
        self.assertEqual(len(parser.scripts), 1)
        script_attrs, script_body = parser.scripts[0]
        self.assertEqual(script_attrs.get("src"), "/static/app.js")
        self.assertEqual(script_body.strip(), "")

        for path, hdrs_in, expected_status in (
            ("/api/info", {"X-LanDrop-Token": self.token}, 200),
            ("/api/info", {}, 401),
            ("/static/app.js", {}, 200),
            ("/static/style.css", {}, 200),
        ):
            st, hdrs, _ = self._http_request("GET", path, headers=hdrs_in)
            self.assertEqual(st, expected_status)
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(hdrs.get("x-frame-options"), "DENY")
            self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")

    def test_auth_rate_limit_429_after_15_failures(self) -> None:
        for attempt in range(1, 16):
            st, _, raw = self._http_request(
                "GET",
                "/api/info",
                headers={"X-LanDrop-Token": f"bad-guess-{attempt}"},
            )
            self.assertEqual(st, 401, f"Expected 401 on failure #{attempt}")
            self.assertEqual(json.loads(raw.decode("utf-8")), {"error": "Unauthorized"})

        # 16th attempt triggers 429 Too Many Requests with Retry-After
        st_429, hdr_429, raw_429 = self._http_request(
            "GET",
            "/api/info",
            headers={"X-LanDrop-Token": "bad-guess-16"},
        )
        self.assertEqual(st_429, 429)
        self.assertEqual(hdr_429.get("retry-after"), "60")
        self.assertEqual(hdr_429.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdr_429.get("x-frame-options"), "DENY")
        self.assertEqual(hdr_429.get("referrer-policy"), "no-referrer")
        self.assertEqual(
            json.loads(raw_429.decode("utf-8")),
            {"error": "too many failed attempts"},
        )

        # Even valid token is blocked while rate-limited
        st_locked, hdr_locked, _ = self._http_request(
            "GET",
            "/api/info",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_locked, 429)
        self.assertEqual(hdr_locked.get("retry-after"), "60")

    def test_auth_success_clears_failure_counter_and_window_expires(self) -> None:
        # 10 failures followed by a valid login should reset the counter to 0
        for attempt in range(10):
            st, _, _ = self._http_request(
                "GET",
                "/api/info",
                headers={"X-LanDrop-Token": f"typo-{attempt}"},
            )
            self.assertEqual(st, 401)

        st_ok, _, _ = self._http_request(
            "GET",
            "/api/info",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_ok, 200)

        # Full 15 failures allowed again before 16th hits 429
        for attempt in range(1, 16):
            st, _, _ = self._http_request(
                "GET",
                "/api/info",
                headers={"X-LanDrop-Token": f"after-reset-{attempt}"},
            )
            self.assertEqual(st, 401)
        st_429, _, _ = self._http_request(
            "GET",
            "/api/info",
            headers={"X-LanDrop-Token": "after-reset-16"},
        )
        self.assertEqual(st_429, 429)

        # Verify sliding window expiry unblocks IP on a short-window server
        with tempfile.TemporaryDirectory() as tmpdir:
            short_srv = LanDropServer(
                ("127.0.0.1", 0),
                shared_dir=tmpdir,
                token="short-window-token",
                quiet=True,
                auth_max_failures=2,
                auth_window_seconds=0.2,
            )
            short_port = short_srv.server_address[1]
            short_thread = threading.Thread(
                target=short_srv.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
            short_thread.start()
            try:
                for idx in range(3):
                    conn = http.client.HTTPConnection("127.0.0.1", short_port, timeout=5)
                    try:
                        conn.request("GET", "/api/info", headers={"X-LanDrop-Token": "bad"})
                        resp = conn.getresponse()
                        resp.read()
                        expected = 401 if idx < 2 else 429
                        self.assertEqual(resp.status, expected)
                    finally:
                        conn.close()

                time.sleep(0.28)
                conn = http.client.HTTPConnection("127.0.0.1", short_port, timeout=5)
                try:
                    conn.request(
                        "GET",
                        "/api/info",
                        headers={"X-LanDrop-Token": "short-window-token"},
                    )
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 200)
                finally:
                    conn.close()
            finally:
                short_srv.shutdown()
                short_srv.server_close()
                short_thread.join(timeout=5.0)
                self.assertFalse(short_thread.is_alive())

    def test_streaming_sha256_endpoint_auth_accuracy_traversal_and_404(self) -> None:
        payload = random.Random(100100).randbytes(CHUNK_SIZE * 3 + 777)
        expected_hex = hashlib.sha256(payload).hexdigest()
        filename = "随机二进制 测试.bin"

        up_st, _, _ = self._upload_file(filename, payload)
        self.assertEqual(up_st, 201)
        encoded_name = urllib.parse.quote(filename, safe="")

        # Unauthenticated / invalid token -> 401
        st_no, _, _ = self._http_request("GET", f"/api/files/{encoded_name}/sha256")
        self.assertEqual(st_no, 401)
        st_bad, _, _ = self._http_request(
            "GET",
            f"/api/files/{encoded_name}/sha256",
            headers={"X-LanDrop-Token": "wrong"},
        )
        self.assertEqual(st_bad, 401)

        # Valid SHA-256 response
        st_ok, hdr_ok, raw_ok = self._http_request(
            "GET",
            f"/api/files/{encoded_name}/sha256",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(hdr_ok.get("cache-control"), "no-store")
        body = json.loads(raw_ok.decode("utf-8"))
        self.assertEqual(
            body,
            {"name": filename, "size": len(payload), "sha256": expected_hex},
        )

        # HEAD returns 200 with empty body
        st_head, hdr_head, raw_head = self._http_request(
            "HEAD",
            f"/api/files/{encoded_name}/sha256",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_head, 200)
        self.assertEqual(raw_head, b"")
        self.assertEqual(int(hdr_head.get("content-length", "0")), len(raw_ok))

        # Traversal and .part -> 400 / 403
        for evil in ("../secret.txt", "..%2Fsecret.txt", r"..\secret.txt", "temp.part", ""):
            st_evil, _, _ = self._http_request(
                "GET",
                f"/api/files/{evil}/sha256",
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertIn(st_evil, (400, 403), f"Expected 400/403 for {evil!r}")

        # Missing file -> 404
        st_404, _, _ = self._http_request(
            "GET",
            "/api/files/nonexistent-file.bin/sha256",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_404, 404)


class TestRound8ReadOnlyMode(unittest.TestCase):
    """Integration tests verifying read_only=True enforcement across all API routes."""

    def setUp(self) -> None:
        self._outer_tmpdir = tempfile.TemporaryDirectory()
        self.shared_dir = Path(self._outer_tmpdir.name) / "shared"
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        self.sample_name = "readonly-note.md"
        self.sample_bytes = ("# 只读分享样本\n" + ("A" * 512)).encode("utf-8")
        (self.shared_dir / self.sample_name).write_bytes(self.sample_bytes)

        self.token = "round8-readonly+token/888="
        self.server = LanDropServer(
            ("127.0.0.1", 0),
            shared_dir=self.shared_dir,
            token=self.token,
            quiet=True,
            read_only=True,
        )
        self.seeded_clip = self.server.clipboard_store.add_item("pre-seeded read-only note", "127.0.0.1")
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

    def test_read_only_allows_reads_and_blocks_all_mutations_with_403(self) -> None:
        # Unauthenticated write requests still return 401 first
        unauth_body = json.dumps({"text": "nope"}).encode("utf-8")
        st_unauth, _, _ = self._http_request(
            "POST",
            "/api/clipboard",
            body=unauth_body,
            headers={"Content-Type": "application/json", "Content-Length": str(len(unauth_body))},
        )
        self.assertEqual(st_unauth, 401)

        # /api/info exposes read_only: True
        st_info, _, raw_info = self._http_request(
            "GET",
            "/api/info",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_info, 200)
        info = json.loads(raw_info.decode("utf-8"))
        self.assertIs(info["read_only"], True)

        # Read-only operations succeed (download, inline preview, Range, ZIP, SHA-256, QR, SSE)
        st_files, _, raw_files = self._http_request(
            "GET",
            "/api/files",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_files, 200)
        self.assertEqual([f["name"] for f in json.loads(raw_files.decode("utf-8"))["files"]], [self.sample_name])

        st_clip, _, raw_clip = self._http_request(
            "GET",
            "/api/clipboard",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_clip, 200)
        self.assertEqual(len(json.loads(raw_clip.decode("utf-8"))["items"]), 1)

        st_dl, _, dl_bytes = self._http_request(
            "GET",
            f"/api/files/{self.sample_name}",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_dl, 200)
        self.assertEqual(dl_bytes, self.sample_bytes)

        st_prev, hdr_prev, prev_bytes = self._http_request(
            "GET",
            f"/api/files/{self.sample_name}?inline=1",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_prev, 200)
        self.assertIn("text/plain", hdr_prev.get("content-type", ""))
        self.assertEqual(prev_bytes, self.sample_bytes)

        st_range, _, range_bytes = self._http_request(
            "GET",
            f"/api/files/{self.sample_name}",
            headers={"X-LanDrop-Token": self.token, "Range": "bytes=0-15"},
        )
        self.assertEqual(st_range, 206)
        self.assertEqual(range_bytes, self.sample_bytes[:16])

        zip_req = json.dumps({"files": [self.sample_name]}).encode("utf-8")
        st_zip, hdr_zip, zip_bytes = self._http_request(
            "POST",
            "/api/files/zip",
            body=zip_req,
            headers={
                "X-LanDrop-Token": self.token,
                "Content-Type": "application/json",
                "Content-Length": str(len(zip_req)),
            },
        )
        self.assertEqual(st_zip, 200)
        self.assertEqual(hdr_zip.get("content-type"), "application/zip")
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            self.assertEqual(zf.namelist(), [self.sample_name])
            self.assertEqual(zf.read(self.sample_name), self.sample_bytes)

        st_sha, _, raw_sha = self._http_request(
            "GET",
            f"/api/files/{self.sample_name}/sha256",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_sha, 200)
        self.assertEqual(
            json.loads(raw_sha.decode("utf-8"))["sha256"],
            hashlib.sha256(self.sample_bytes).hexdigest(),
        )

        st_qr, _, _ = self._http_request(
            "GET",
            "/api/qr.svg",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_qr, 200)

        encoded_token = urllib.parse.quote(self.token, safe="")
        sse_conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            sse_conn.request("GET", f"/api/events?token={encoded_token}")
            sse_resp = sse_conn.getresponse()
            self.assertEqual(sse_resp.status, 200)
            self.assertIn("text/event-stream", sse_resp.getheader("Content-Type", ""))
        finally:
            sse_conn.close()

        # Every write/modify/delete endpoint returns 403 {"error": "read-only mode"}
        clip_id = self.seeded_clip["id"]
        mutation_cases: list[tuple[str, str, bytes | None, dict[str, str]]] = [
            (
                "POST",
                "/api/clipboard",
                json.dumps({"text": "blocked"}).encode("utf-8"),
                {"Content-Type": "application/json"},
            ),
            ("DELETE", "/api/clipboard", None, {}),
            ("DELETE", f"/api/clipboard/{clip_id}", None, {}),
            (
                "POST",
                f"/api/clipboard/{clip_id}/save",
                json.dumps({"filename": "saved.md"}).encode("utf-8"),
                {"Content-Type": "application/json"},
            ),
            (
                "POST",
                "/api/files",
                b"blocked upload payload",
                {"X-File-Name": "blocked.bin"},
            ),
            (
                "PATCH",
                f"/api/files/{self.sample_name}",
                json.dumps({"new_name": "renamed.md"}).encode("utf-8"),
                {"Content-Type": "application/json"},
            ),
            ("DELETE", f"/api/files/{self.sample_name}", None, {}),
            (
                "POST",
                "/api/files/batch-delete",
                json.dumps({"files": [self.sample_name]}).encode("utf-8"),
                {"Content-Type": "application/json"},
            ),
        ]

        for method, path, body, extra_headers in mutation_cases:
            with self.subTest(method=method, path=path):
                hdrs = {"X-LanDrop-Token": self.token, **extra_headers}
                if body is not None:
                    hdrs["Content-Length"] = str(len(body))
                st, _, raw = self._http_request(method, path, body=body, headers=hdrs)
                self.assertEqual(st, 403, f"Expected 403 on {method} {path}, got {st}: {raw!r}")
                self.assertEqual(
                    json.loads(raw.decode("utf-8")),
                    {"error": "read-only mode"},
                )

        # Shared directory & clipboard state remain completely untouched
        self.assertEqual([p.name for p in self.shared_dir.iterdir()], [self.sample_name])
        self.assertEqual((self.shared_dir / self.sample_name).read_bytes(), self.sample_bytes)
        self.assertEqual(len(self.server.clipboard_store.list_items()), 1)


class TestRound8CliReleaseDocsAndAssets(unittest.TestCase):
    """Verify release metadata, --read-only CLI, release docs, and CSP-safe frontend."""

    def test_version_1_0_0_and_release_docs_present(self) -> None:
        version_tuple = tuple(int(part) for part in __version__.split("."))
        self.assertGreaterEqual(version_tuple, (1, 0, 0))
        pyproject = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn(f'version = "{__version__}"', pyproject)

        license_path = PROJECT_ROOT / "LICENSE"
        self.assertTrue(license_path.is_file())
        license_text = license_path.read_text(encoding="utf-8")
        self.assertIn("MIT License", license_text)
        self.assertIn("Permission is hereby granted, free of charge", license_text)

        changelog_path = PROJECT_ROOT / "CHANGELOG.md"
        self.assertTrue(changelog_path.is_file())
        changelog_text = changelog_path.read_text(encoding="utf-8")
        for ver in ("1.0.0", "0.4.0", "0.3.0", "0.2.0", "0.1.0"):
            self.assertIn(ver, changelog_text)

        readme_text = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(__version__, readme_text)
        self.assertIn("--read-only", readme_text)
        self.assertIn("SHA-256", readme_text)
        self.assertIn("Content-Security-Policy", readme_text)

    def test_cli_read_only_flag_help_and_banner(self) -> None:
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
        self.assertIn("--read-only", proc.stdout)

        parser = build_parser()
        self.assertFalse(parser.parse_args([]).read_only)
        self.assertTrue(parser.parse_args(["--read-only"]).read_only)

        with tempfile.TemporaryDirectory() as tmpdir:
            created_servers: list[LanDropServer] = []
            ready_event = threading.Event()
            orig_create_server = landrop_main.create_server

            def spy_create_server(**kwargs: object) -> LanDropServer:
                srv = orig_create_server(**kwargs, quiet=True)
                created_servers.append(srv)
                ready_event.set()
                return srv

            stdout_buf = io.StringIO()
            with (
                patch.object(landrop_main, "create_server", side_effect=spy_create_server),
                patch("sys.stdout", stdout_buf),
            ):
                exit_codes: list[int] = []

                def run_cli() -> None:
                    exit_codes.append(
                        cli_main(
                            [
                                "--host",
                                "127.0.0.1",
                                "--port",
                                "0",
                                "--dir",
                                tmpdir,
                                "--no-qr",
                                "--read-only",
                            ]
                        )
                    )

                cli_thread = threading.Thread(target=run_cli, daemon=True)
                cli_thread.start()
                try:
                    self.assertTrue(ready_event.wait(timeout=3.0))
                    # Let startup banner finish printing before shutdown
                    time.sleep(0.05)
                finally:
                    if created_servers:
                        created_servers[0].shutdown()
                    cli_thread.join(timeout=5.0)
                    self.assertFalse(cli_thread.is_alive())

            self.assertEqual(exit_codes, [0])
            self.assertEqual(len(created_servers), 1)
            self.assertTrue(created_servers[0].read_only)
            banner = stdout_buf.getvalue()
            self.assertIn(__version__, banner)
            self.assertIn("READ-ONLY", banner)

    def test_frontend_csp_compatibility_and_round8_features(self) -> None:
        static_dir = PROJECT_ROOT / "landrop" / "static"
        index_html = (static_dir / "index.html").read_text(encoding="utf-8")
        style_css = (static_dir / "style.css").read_text(encoding="utf-8")
        app_js = (static_dir / "app.js").read_text(encoding="utf-8")

        # Regex & parser check: zero inline scripts and zero inline event attributes
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>", index_html, re.IGNORECASE))
        self.assertIsNone(re.search(r"\bon[a-z]+\s*=", index_html, re.IGNORECASE))
        parser = _CspAuditHTMLParser()
        parser.feed(index_html)
        parser.close()
        self.assertEqual(parser.inline_event_attrs, [])

        for element_id in ("read-only-badge", "upload-card", "composer-card"):
            self.assertIn(element_id, index_html)
            self.assertIn(element_id, app_js)

        self.assertIn("只读模式", index_html)
        self.assertIn("SHA-256", app_js)
        self.assertIn("/sha256", app_js)
        self.assertIn("复制哈希", app_js)
        self.assertIn("read_only", app_js)
        self.assertIn(".file-hash-box", style_css)

        for asset_text in (index_html, style_css, app_js):
            lowered = asset_text.lower()
            self.assertNotIn("http://", lowered)
            self.assertNotIn("https://", lowered)
        self.assertNotIn("innerHTML", app_js)
        self.assertNotIn("javascript:", app_js.lower())
        self.assertNotIn("eval(", app_js)
        self.assertNotIn("new Function", app_js)


if __name__ == "__main__":
    unittest.main()
