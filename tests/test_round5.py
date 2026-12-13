"""Round 5 automated tests for HTTP Range, safe inline preview, and lossless ZIP."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
from pathlib import Path
import random
import tempfile
import threading
import time
import unittest
import urllib.parse
import warnings
import zipfile

from landrop import __version__
from landrop.server import LanDropServer
from landrop.storage import CHUNK_SIZE

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestRound5Features(unittest.TestCase):
    """Integration tests for Round 5 Range resume, inline preview XSS safety, and ZIP bundle."""

    def setUp(self) -> None:
        self._outer_tmpdir = tempfile.TemporaryDirectory()
        self.shared_dir = Path(self._outer_tmpdir.name) / "shared"
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        self.token = "round5-secret+token/555="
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
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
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

    def test_version_upgraded_to_0_2_0(self) -> None:
        version_tuple = tuple(int(part) for part in __version__.split("."))
        self.assertGreaterEqual(version_tuple, (0, 2, 0))
        status, _, raw = self._http_request(
            "GET",
            "/api/info",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["version"], __version__)

    def test_http_range_resume_valid_invalid_and_empty_file(self) -> None:
        total_size = 150 * 1024 + 321  # Non-aligned, spans > 2 x 64 KiB chunks
        payload = random.Random(202605).randbytes(total_size)
        self._upload_file("resume-sample.bin", payload)

        # Standard GET & HEAD expose Accept-Ranges and nosniff
        for method in ("GET", "HEAD"):
            st, hdrs, body = self._http_request(
                method,
                "/api/files/resume-sample.bin",
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("accept-ranges"), "bytes")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(hdrs.get("content-length"), str(total_size))
            if method == "HEAD":
                self.assertEqual(body, b"")
            else:
                self.assertEqual(body, payload)

        # Valid single-range specs: start-end, start-, -suffix, and multi-chunk middle slice
        valid_cases = [
            ("bytes=0-1023", 0, 1023),
            ("bytes=1024-", 1024, total_size - 1),
            ("bytes=-512", total_size - 512, total_size - 1),
            ("bytes=70000-140000", 70000, 140000),
            ("bytes=150000-9999999", 150000, total_size - 1),
            ("bytes=-9999999", 0, total_size - 1),
        ]
        for range_val, expected_start, expected_end in valid_cases:
            expected_len = expected_end - expected_start + 1
            status, headers, body = self._http_request(
                "GET",
                "/api/files/resume-sample.bin",
                headers={
                    "X-LanDrop-Token": self.token,
                    "Range": range_val,
                },
            )
            self.assertEqual(status, 206, f"Expected 206 for Range={range_val!r}")
            self.assertEqual(headers.get("accept-ranges"), "bytes")
            self.assertEqual(headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(
                headers.get("content-range"),
                f"bytes {expected_start}-{expected_end}/{total_size}",
            )
            self.assertEqual(headers.get("content-length"), str(expected_len))
            self.assertEqual(
                body,
                payload[expected_start : expected_end + 1],
                f"Byte mismatch for Range={range_val!r}",
            )

        # HEAD with Range returns 206 and headers without body
        head_status, head_headers, head_body = self._http_request(
            "HEAD",
            "/api/files/resume-sample.bin",
            headers={
                "X-LanDrop-Token": self.token,
                "Range": "bytes=0-1023",
            },
        )
        self.assertEqual(head_status, 206)
        self.assertEqual(head_headers.get("content-range"), f"bytes 0-1023/{total_size}")
        self.assertEqual(head_headers.get("content-length"), "1024")
        self.assertEqual(head_body, b"")

        # Out-of-bounds and malformed Range specs return 416
        invalid_ranges = [
            "bytes=9999999-",
            f"bytes={total_size}-",
            "bytes=1024-512",
            "bytes=-0",
            "bytes=-",
            "bytes=abc-def",
            "items=0-10",
            "bytes=0-10,20-30",
        ]
        for bad_range in invalid_ranges:
            status, headers, _ = self._http_request(
                "GET",
                "/api/files/resume-sample.bin",
                headers={
                    "X-LanDrop-Token": self.token,
                    "Range": bad_range,
                },
            )
            self.assertEqual(status, 416, f"Expected 416 for Range={bad_range!r}")
            self.assertEqual(headers.get("content-range"), f"bytes */{total_size}")
            self.assertEqual(headers.get("accept-ranges"), "bytes")
            self.assertEqual(headers.get("x-content-type-options"), "nosniff")

        # 0-byte file returns 200 without Range and 416 with any Range
        self._upload_file("zero.bin", b"")
        st_zero, hdr_zero, body_zero = self._http_request(
            "GET",
            "/api/files/zero.bin",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_zero, 200)
        self.assertEqual(hdr_zero.get("content-length"), "0")
        self.assertEqual(hdr_zero.get("accept-ranges"), "bytes")
        self.assertEqual(hdr_zero.get("x-content-type-options"), "nosniff")
        self.assertEqual(body_zero, b"")

        for zero_range in ("bytes=0-0", "bytes=0-", "bytes=-1"):
            st_z416, hdr_z416, _ = self._http_request(
                "GET",
                "/api/files/zero.bin",
                headers={"X-LanDrop-Token": self.token, "Range": zero_range},
            )
            self.assertEqual(st_z416, 416)
            self.assertEqual(hdr_z416.get("content-range"), "bytes */0")

    def test_safe_inline_preview_and_xss_defense(self) -> None:
        safe_cases = [
            ("photo.png", b"\x89PNG\r\n\x1a\npng-data", "image/png"),
            ("pic.jpg", b"\xff\xd8\xff\xe0jpg-data", "image/jpeg"),
            ("pic2.jpeg", b"\xff\xd8\xff\xe0jpeg-data", "image/jpeg"),
            ("anim.webp", b"RIFFxxxxWEBP", "image/webp"),
            ("loop.gif", b"GIF89a", "image/gif"),
            ("readme.md", b"# Title\n<script>alert(1)</script>\n", "text/plain; charset=utf-8"),
            ("notes.txt", b"plain text\n", "text/plain; charset=utf-8"),
            ("data.json", b'{"ok": true}', "text/plain; charset=utf-8"),
            ("script.py", b"print('hello')\n", "text/plain; charset=utf-8"),
            ("app.log", b"INFO started\n", "text/plain; charset=utf-8"),
            ("table.csv", b"a,b\n1,2\n", "text/plain; charset=utf-8"),
        ]
        dangerous_cases = [
            ("xss.html", b"<html><script>alert(1)</script></html>"),
            ("xss2.htm", b"<h1>xss</h1>"),
            ("evil.svg", b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'),
            ("payload.js", b"alert(document.cookie);"),
            ("other.bin", b"\x00\x01\x02\x03"),
        ]

        for name, data, expected_mime in safe_cases:
            self._upload_file(name, data)
            encoded_name = urllib.parse.quote(name, safe="")
            encoded_token = urllib.parse.quote(self.token, safe="")

            # Default download without ?inline=1 stays attachment + octet-stream
            st_dl, hdr_dl, body_dl = self._http_request(
                "GET",
                f"/api/files/{encoded_name}",
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertEqual(st_dl, 200)
            self.assertEqual(hdr_dl.get("content-type"), "application/octet-stream")
            self.assertTrue(hdr_dl.get("content-disposition", "").startswith("attachment;"))
            self.assertEqual(hdr_dl.get("x-content-type-options"), "nosniff")
            self.assertEqual(body_dl, data)

            # Inline preview with ?inline=1&token= returns inline + whitelisted safe MIME
            st_in, hdr_in, body_in = self._http_request(
                "GET",
                f"/api/files/{encoded_name}?inline=1&token={encoded_token}",
            )
            self.assertEqual(st_in, 200)
            self.assertEqual(hdr_in.get("content-type"), expected_mime)
            self.assertTrue(
                hdr_in.get("content-disposition", "").startswith("inline;"),
                f"Expected inline Content-Disposition for {name}, got {hdr_in.get('content-disposition')!r}",
            )
            self.assertEqual(hdr_in.get("x-content-type-options"), "nosniff")
            self.assertEqual(body_in, data)

        # Dangerous types must NEVER be served inline even with ?inline=1
        for name, data in dangerous_cases:
            self._upload_file(name, data)
            encoded_name = urllib.parse.quote(name, safe="")
            st_bad, hdr_bad, body_bad = self._http_request(
                "GET",
                f"/api/files/{encoded_name}?inline=1",
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertEqual(st_bad, 200)
            self.assertEqual(hdr_bad.get("content-type"), "application/octet-stream")
            self.assertTrue(
                hdr_bad.get("content-disposition", "").startswith("attachment;"),
                f"Dangerous file {name} must force attachment even with ?inline=1",
            )
            self.assertNotIn("inline", hdr_bad.get("content-disposition", "").lower())
            self.assertEqual(hdr_bad.get("x-content-type-options"), "nosniff")
            self.assertEqual(body_bad, data)

        # Combined ?inline=1 + Range on .md returns 206 with text/plain and inline
        st_r, hdr_r, body_r = self._http_request(
            "GET",
            "/api/files/readme.md?inline=1",
            headers={"X-LanDrop-Token": self.token, "Range": "bytes=0-6"},
        )
        self.assertEqual(st_r, 206)
        self.assertEqual(hdr_r.get("content-type"), "text/plain; charset=utf-8")
        self.assertTrue(hdr_r.get("content-disposition", "").startswith("inline;"))
        self.assertEqual(hdr_r.get("x-content-type-options"), "nosniff")
        self.assertEqual(body_r, b"# Title")

    def test_zip_bundle_download_integrity_security_and_cleanup(self) -> None:
        temp_dir = Path(tempfile.gettempdir())
        existing_tmp_zips = {p.name for p in temp_dir.glob("landrop-bundle-*.zip")}

        files_data = {
            "说明文档.md": ("# LanDrop 5\n中文 Markdown 测试\n" * 80).encode("utf-8"),
            "原图 2026.png": b"\x89PNG\r\n\x1a\n" + random.Random(777).randbytes(140 * 1024 + 77),
            "不打包文件.txt": b"should not appear in zip",
        }
        for name, data in files_data.items():
            self._upload_file(name, data)

        selected = ["说明文档.md", "原图 2026.png"]
        req_body = json.dumps({"files": selected}, ensure_ascii=False).encode("utf-8")
        status, headers, zip_bytes = self._http_request(
            "POST",
            "/api/files/zip",
            body=req_body,
            headers={
                "X-LanDrop-Token": self.token,
                "Content-Type": "application/json",
                "Content-Length": str(len(req_body)),
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "application/zip")
        self.assertEqual(
            headers.get("content-disposition"),
            'attachment; filename="landrop-bundle.zip"',
        )
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertEqual(headers.get("content-length"), str(len(zip_bytes)))

        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            self.assertEqual(zf.namelist(), selected)
            for name in selected:
                info = zf.getinfo(name)
                self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
                extracted = zf.read(name)
                self.assertEqual(
                    hashlib.sha256(extracted).hexdigest(),
                    hashlib.sha256(files_data[name]).hexdigest(),
                )
            self.assertNotIn("不打包文件.txt", zf.namelist())

        # Duplicate filenames deduplicated cleanly without warnings
        dup_body = json.dumps({"files": ["说明文档.md", "说明文档.md"]}).encode("utf-8")
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            st_dup, _, dup_zip_bytes = self._http_request(
                "POST",
                f"/api/files/zip?token={urllib.parse.quote(self.token, safe='')}",
                body=dup_body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(dup_body)),
                },
            )
        self.assertEqual(st_dup, 200)
        self.assertEqual(caught_warnings, [])
        with zipfile.ZipFile(io.BytesIO(dup_zip_bytes), "r") as zf:
            self.assertEqual(zf.namelist(), ["说明文档.md"])

        # Auth checks -> 401
        for bad_headers, query_suffix in (
            ({}, ""),
            ({"X-LanDrop-Token": "wrong"}, ""),
            ({}, "?token=wrong"),
        ):
            hdrs = {
                **bad_headers,
                "Content-Type": "application/json",
                "Content-Length": str(len(req_body)),
            }
            st_401, _, _ = self._http_request(
                "POST",
                f"/api/files/zip{query_suffix}",
                body=req_body,
                headers=hdrs,
            )
            self.assertEqual(st_401, 401)

        # Bad payloads -> 400
        for bad_payload in (
            b"",
            b"{bad json",
            b"[]",
            b"{}",
            json.dumps({"files": []}).encode("utf-8"),
            json.dumps({"files": "说明文档.md"}).encode("utf-8"),
            json.dumps({"files": [""]}).encode("utf-8"),
            json.dumps({"files": [123]}).encode("utf-8"),
        ):
            st_400, _, _ = self._http_request(
                "POST",
                "/api/files/zip",
                body=bad_payload,
                headers={
                    "X-LanDrop-Token": self.token,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(bad_payload)),
                },
            )
            self.assertEqual(st_400, 400, f"Expected 400 for payload {bad_payload!r}")

        # Path traversal & illegal paths -> 400 / 403
        for evil_path in ("../server.py", r"..\server.py", "sub/a.txt", ".", "..", "tmp.part"):
            evil_body = json.dumps({"files": [evil_path]}).encode("utf-8")
            st_sec, _, raw_sec = self._http_request(
                "POST",
                "/api/files/zip",
                body=evil_body,
                headers={
                    "X-LanDrop-Token": self.token,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(evil_body)),
                },
            )
            self.assertIn(st_sec, (400, 403), f"Expected 400/403 for {evil_path!r}")
            self.assertNotIn("LanDropServer", raw_sec.decode("utf-8", errors="replace"))

        # Missing file -> 404
        missing_body = json.dumps({"files": ["does-not-exist.txt"]}).encode("utf-8")
        st_404, _, _ = self._http_request(
            "POST",
            "/api/files/zip",
            body=missing_body,
            headers={
                "X-LanDrop-Token": self.token,
                "Content-Type": "application/json",
                "Content-Length": str(len(missing_body)),
            },
        )
        self.assertEqual(st_404, 404)

        # Aborted client disconnect mid-ZIP stream leaves no temp ZIP files
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(
                "POST",
                "/api/files/zip",
                body=req_body,
                headers={
                    "X-LanDrop-Token": self.token,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(req_body)),
                },
            )
            with conn.getresponse() as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(len(resp.read(512)), 512)
        finally:
            conn.close()

        self.assertTrue(resp.isclosed())
        st_ok, _, _ = self._http_request(
            "GET",
            "/api/info",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_ok, 200)

        deadline = time.monotonic() + 3
        while True:
            after_tmp_zips = {p.name for p in temp_dir.glob("landrop-bundle-*.zip")}
            if not (after_tmp_zips - existing_tmp_zips) or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        self.assertEqual(
            after_tmp_zips - existing_tmp_zips,
            set(),
            f"Leftover temp ZIP files found: {after_tmp_zips - existing_tmp_zips}",
        )

    def test_frontend_round5_ui_elements_present_and_safe(self) -> None:
        static_dir = PROJECT_ROOT / "landrop" / "static"
        index_html = (static_dir / "index.html").read_text(encoding="utf-8")
        app_js = (static_dir / "app.js").read_text(encoding="utf-8")

        for element_id in (
            "file-search-input",
            "select-all-files",
            "invert-selection-btn",
            "download-zip-btn",
            "preview-modal",
            "preview-image",
            "preview-text",
            "preview-copy-btn",
        ):
            self.assertIn(element_id, index_html)
            self.assertIn(element_id, app_js)

        self.assertIn("xhr.abort()", app_js)
        self.assertIn("/api/files/zip", app_js)
        self.assertIn("?inline=1", app_js)
        self.assertIn("textContent", app_js)


if __name__ == "__main__":
    unittest.main()
