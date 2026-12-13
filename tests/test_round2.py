"""Round 2 automated verification tests for LanDrop file transfer & security."""

from __future__ import annotations

from datetime import datetime
import hashlib
import http.client
import json
from pathlib import Path
import random
import socket
import tempfile
import threading
import time
import unittest
import urllib.parse

from landrop.server import LanDropServer
from landrop.storage import (
    CHUNK_SIZE,
    FileStore,
    InvalidFilenameError,
    PathSecurityError,
    sanitize_filename,
)


class TestFileStoreUnit(unittest.TestCase):
    """Unit tests for filename sanitization and FileStore confinement."""

    def test_chunk_size_is_64_kib(self) -> None:
        self.assertEqual(CHUNK_SIZE, 65536)

    def test_sanitize_filename_strips_paths_illegal_chars_and_reserved_names(self) -> None:
        self.assertEqual(sanitize_filename("../../evil.txt"), "evil.txt")
        self.assertEqual(sanitize_filename(r"C:\Users\alice\photo.jpg"), "photo.jpg")
        self.assertEqual(sanitize_filename("D:relative.bin"), "relative.bin")
        self.assertEqual(sanitize_filename('a<b>c:d"e|f?g*h.txt'), "abcdefgh.txt")
        self.assertEqual(sanitize_filename("line1\nline2\x00\t.md"), "line1line2.md")
        self.assertEqual(sanitize_filename("测试原图 2026.jpg"), "测试原图 2026.jpg")

        for reserved in ("CON", "con.txt", "PRN", "AUX", "NUL", "com1", "COM9.log", "lpt1.bin"):
            sanitized = sanitize_filename(reserved)
            self.assertTrue(
                sanitized.startswith("_"),
                f"Expected '_' prefix for reserved name {reserved!r}, got {sanitized!r}",
            )

        self.assertEqual(sanitize_filename("COM10.txt"), "COM10.txt")

        for bad in ("", "   ", ".", "..", "dir/..", "dir/", ":::*?", "..."):
            with self.assertRaises(InvalidFilenameError, msg=f"Should reject {bad!r}"):
                sanitize_filename(bad)

    def test_list_files_excludes_dirs_and_part_files_and_resolve_blocks_bad_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = FileStore(root)
            (root / "subdir").mkdir()
            (root / ".temp-123.part").write_bytes(b"partial")
            (root / "older.txt").write_bytes(b"old")
            time.sleep(0.02)
            (root / "newer.txt").write_bytes(b"new")

            listed = store.list_files()
            self.assertEqual([item["name"] for item in listed], ["newer.txt", "older.txt"])

            for forbidden in ("../x", r"..\x", "a/b", "a\\b", "a\x00b", ".", "..", ".temp-123.part"):
                with self.assertRaises((InvalidFilenameError, PathSecurityError)):
                    store.resolve_existing_file(forbidden)


class TestRound2FileTransfer(unittest.TestCase):
    """Integration tests for Round 2 64 KiB streaming file transfer and security."""

    def setUp(self) -> None:
        self._outer_tmpdir = tempfile.TemporaryDirectory()
        self.shared_dir = Path(self._outer_tmpdir.name) / "shared"
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        self.token = "round2-secret+token/987="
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

    def _upload_file(
        self,
        filename: str,
        data: bytes,
        use_query_filename: bool = False,
        token_in_query: bool = False,
    ) -> tuple[int, dict[str, str], dict[str, object]]:
        headers: dict[str, str] = {"Content-Length": str(len(data))}
        query_params: dict[str, str] = {}
        if token_in_query:
            query_params["token"] = self.token
        else:
            headers["X-LanDrop-Token"] = self.token

        if use_query_filename:
            query_params["filename"] = filename
        else:
            headers["X-File-Name"] = urllib.parse.quote(filename, safe="")

        path = "/api/files"
        if query_params:
            path = f"{path}?{urllib.parse.urlencode(query_params)}"

        status, resp_headers, raw = self._http_request("POST", path, body=data, headers=headers)
        payload = json.loads(raw.decode("utf-8"))
        return status, resp_headers, payload

    def _assert_no_part_files(self) -> None:
        part_files = [p for p in self.shared_dir.iterdir() if p.name.lower().endswith(".part")]
        self.assertEqual(part_files, [], f"Found leftover .part files: {part_files}")

    def test_large_file_streaming_sha256_integrity_and_no_part_leftover(self) -> None:
        total_size = 5 * 1024 * 1024 + 12345  # Non-multiple of 64 KiB
        payload = random.Random(202604).randbytes(total_size)
        expected_sha256 = hashlib.sha256(payload).hexdigest()

        status, post_headers, meta = self._upload_file("large-random.bin", payload)
        self.assertEqual(status, 201)
        self.assertEqual(post_headers.get("cache-control"), "no-store")
        self.assertEqual(meta["name"], "large-random.bin")
        self.assertEqual(meta["size"], total_size)
        datetime.fromisoformat(str(meta["modified_at"]).replace("Z", "+00:00"))
        self._assert_no_part_files()

        # Verify file listing
        list_status, list_headers, list_raw = self._http_request(
            "GET",
            "/api/files",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(list_status, 200)
        self.assertEqual(list_headers.get("cache-control"), "no-store")
        files = json.loads(list_raw.decode("utf-8"))["files"]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["name"], "large-random.bin")
        self.assertEqual(files[0]["size"], total_size)

        # Stream download and compute SHA-256 chunk by chunk
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request(
                "GET",
                "/api/files/large-random.bin",
                headers={"X-LanDrop-Token": self.token},
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("Content-Type"), "application/octet-stream")
            self.assertEqual(resp.getheader("Content-Length"), str(total_size))

            hasher = hashlib.sha256()
            received_bytes = 0
            while True:
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
                received_bytes += len(chunk)

            self.assertEqual(received_bytes, total_size)
            self.assertEqual(hasher.hexdigest(), expected_sha256)
        finally:
            conn.close()

        self._assert_no_part_files()

    def test_chinese_filename_zero_byte_file_and_delete(self) -> None:
        chinese_name = "测试原图 2026.jpg"
        chinese_data = b"\xff\xd8\xff\xe0" + random.Random(99).randbytes(70000)

        status_cn, _, meta_cn = self._upload_file(chinese_name, chinese_data)
        self.assertEqual(status_cn, 201)
        self.assertEqual(meta_cn["name"], chinese_name)
        self.assertEqual(meta_cn["size"], len(chinese_data))

        status_empty, _, meta_empty = self._upload_file(
            "empty.txt",
            b"",
            use_query_filename=True,
        )
        self.assertEqual(status_empty, 201)
        self.assertEqual(meta_empty["name"], "empty.txt")
        self.assertEqual(meta_empty["size"], 0)

        # Download Chinese filename using ?token= query authentication
        encoded_name = urllib.parse.quote(chinese_name, safe="")
        encoded_token = urllib.parse.quote(self.token, safe="")
        dl_status, dl_headers, dl_body = self._http_request(
            "GET",
            f"/api/files/{encoded_name}?token={encoded_token}",
        )
        self.assertEqual(dl_status, 200)
        self.assertEqual(dl_headers.get("content-type"), "application/octet-stream")
        self.assertEqual(dl_headers.get("content-length"), str(len(chinese_data)))
        disposition = dl_headers.get("content-disposition", "")
        self.assertIn("attachment;", disposition)
        self.assertIn("filename*=UTF-8''", disposition)
        utf8_part = disposition.split("filename*=UTF-8''", 1)[1].split(";", 1)[0].strip()
        self.assertEqual(urllib.parse.unquote(utf8_part), chinese_name)
        self.assertEqual(dl_body, chinese_data)

        # Download 0-byte file
        empty_status, empty_headers, empty_body = self._http_request(
            "GET",
            "/api/files/empty.txt",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(empty_status, 200)
        self.assertEqual(empty_headers.get("content-length"), "0")
        self.assertEqual(empty_body, b"")
        self.assertIn("filename*=UTF-8''empty.txt", empty_headers.get("content-disposition", ""))

        # Delete Chinese filename and confirm 404 afterwards
        del_status, _, del_raw = self._http_request(
            "DELETE",
            f"/api/files/{encoded_name}",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(del_status, 200)
        self.assertTrue(json.loads(del_raw.decode("utf-8"))["deleted"])

        after_status, _, _ = self._http_request(
            "GET",
            f"/api/files/{encoded_name}",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(after_status, 404)

        del_again_status, _, _ = self._http_request(
            "DELETE",
            f"/api/files/{encoded_name}",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(del_again_status, 404)

    def test_duplicate_filename_auto_numbering_no_overwrite(self) -> None:
        versions = [
            ("photo.jpg", b"photo-content-v1"),
            ("photo (1).jpg", b"photo-content-v2-different"),
            ("photo (2).jpg", b"photo-content-v3-even-longer"),
        ]
        for expected_name, content in versions:
            status, _, meta = self._upload_file("photo.jpg", content)
            self.assertEqual(status, 201)
            self.assertEqual(meta["name"], expected_name)
            self.assertEqual(meta["size"], len(content))

        for expected_name, expected_content in versions:
            encoded = urllib.parse.quote(expected_name, safe="")
            status, _, body = self._http_request(
                "GET",
                f"/api/files/{encoded}",
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertEqual(status, 200)
            self.assertEqual(body, expected_content)

    def test_path_traversal_blocked_on_get_delete_and_upload_confined(self) -> None:
        traversal_paths = [
            "/api/files/../server.py",
            "/api/files/%2e%2e/server.py",
            "/api/files/..%5cserver.py",
            "/api/files/%2e%2e",
            "/api/files/.",
            "/api/files/hidden.part",
        ]
        for raw_path in traversal_paths:
            for method in ("GET", "DELETE"):
                status, _, raw_body = self._http_request(
                    method,
                    raw_path,
                    headers={"X-LanDrop-Token": self.token},
                )
                self.assertIn(
                    status,
                    (400, 403, 404),
                    f"Expected traversal rejection on {method} {raw_path}, got {status}",
                )
                self.assertNotIn("LanDropServer", raw_body.decode("utf-8", errors="replace"))

        # Upload with traversal prefix must never escape shared_dir
        evil_payload = b"should stay inside shared_dir"
        status, _, meta = self._upload_file("../../evil.txt", evil_payload)
        self.assertEqual(status, 201)
        self.assertEqual(meta["name"], "evil.txt")
        self.assertFalse((self.shared_dir.parent / "evil.txt").exists())
        self.assertFalse((self.shared_dir.parent.parent / "evil.txt").exists())
        self.assertTrue((self.shared_dir / "evil.txt").is_file())
        self.assertEqual((self.shared_dir / "evil.txt").read_bytes(), evil_payload)

    def test_auth_required_on_all_file_endpoints(self) -> None:
        seed_status, _, _ = self._upload_file("auth-target.txt", b"secret-data")
        self.assertEqual(seed_status, 201)

        requests_to_check: list[tuple[str, str, bytes | None]] = [
            ("GET", "/api/files", None),
            ("POST", "/api/files", b"abcd"),
            ("GET", "/api/files/auth-target.txt", None),
            ("DELETE", "/api/files/auth-target.txt", None),
        ]

        for method, path, body in requests_to_check:
            base_headers: dict[str, str] = {}
            if method == "POST" and body is not None:
                base_headers["X-File-Name"] = "unauth.txt"
                base_headers["Content-Length"] = str(len(body))

            # No token
            s_none, _, _ = self._http_request(method, path, body=body, headers=base_headers)
            self.assertEqual(s_none, 401, f"Expected 401 without token on {method} {path}")

            # Wrong header token
            bad_headers = dict(base_headers)
            bad_headers["X-LanDrop-Token"] = "invalid-token"
            s_bad_hdr, _, _ = self._http_request(method, path, body=body, headers=bad_headers)
            self.assertEqual(s_bad_hdr, 401, f"Expected 401 with bad header on {method} {path}")

            # Wrong query token
            s_bad_q, _, _ = self._http_request(
                method,
                f"{path}?token=invalid-token",
                body=body,
                headers=base_headers,
            )
            self.assertEqual(s_bad_q, 401, f"Expected 401 with bad query token on {method} {path}")

    def test_interrupted_upload_cleans_part_file_and_keeps_server_healthy(self) -> None:
        # Missing / negative Content-Length rejected cleanly
        for bad_req in (
            (
                f"POST /api/files HTTP/1.0\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"X-LanDrop-Token: {self.token}\r\n"
                f"X-File-Name: no-len.bin\r\n"
                f"\r\n"
            ).encode("ascii"),
            (
                f"POST /api/files HTTP/1.0\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"X-LanDrop-Token: {self.token}\r\n"
                f"X-File-Name: neg-len.bin\r\n"
                f"Content-Length: -10\r\n"
                f"\r\n"
            ).encode("ascii"),
        ):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                sock.sendall(bad_req)
                raw_resp = sock.recv(4096).decode("utf-8", errors="replace")
            self.assertTrue(raw_resp.startswith("HTTP/1.0 400"))

        # Abrupt disconnect mid-upload: declare 1 MiB, send only 1024 bytes, close socket
        partial_req = (
            f"POST /api/files HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"X-LanDrop-Token: {self.token}\r\n"
            f"X-File-Name: interrupted.bin\r\n"
            f"Content-Length: 1048576\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("ascii") + (b"X" * 1024)

        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(partial_req)
            sock.shutdown(socket.SHUT_WR)
            resp_chunks: list[bytes] = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                resp_chunks.append(chunk)
        raw_partial_resp = b"".join(resp_chunks).decode("utf-8", errors="replace")
        self.assertTrue(raw_partial_resp.startswith("HTTP/1.0 400"))

        self._assert_no_part_files()
        self.assertFalse((self.shared_dir / "interrupted.bin").exists())

        # Server must remain responsive
        info_status, _, _ = self._http_request(
            "GET",
            "/api/info",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(info_status, 200)
        list_status, _, list_raw = self._http_request(
            "GET",
            "/api/files",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(list_status, 200)
        self.assertEqual(json.loads(list_raw.decode("utf-8"))["files"], [])

    def test_concurrent_upload_8_threads_same_filename(self) -> None:
        thread_count = 8
        barrier = threading.Barrier(thread_count)
        results: dict[str, str] = {}
        expected_by_name: dict[str, str] = {}
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker(worker_idx: int) -> None:
            try:
                data = random.Random(1000 + worker_idx).randbytes(128 * 1024 + worker_idx * 137)
                digest = hashlib.sha256(data).hexdigest()
                barrier.wait(timeout=5.0)
                status, _, meta = self._upload_file("dup.bin", data)
                self.assertEqual(status, 201)
                assigned_name = str(meta["name"])
                with lock:
                    expected_by_name[assigned_name] = digest
                    results[assigned_name] = str(meta["size"])
            except BaseException as exc:  # pragma: no cover - captured for assertion
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(thread_count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15.0)

        self.assertEqual(errors, [])
        self._assert_no_part_files()

        expected_names = {"dup.bin"} | {f"dup ({i}).bin" for i in range(1, thread_count)}
        self.assertEqual(set(results.keys()), expected_names)

        for name, expected_digest in expected_by_name.items():
            encoded = urllib.parse.quote(name, safe="")
            status, _, downloaded = self._http_request(
                "GET",
                f"/api/files/{encoded}",
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertEqual(status, 200)
            self.assertEqual(hashlib.sha256(downloaded).hexdigest(), expected_digest)

    def test_aborted_client_download_and_static_ui_safety(self) -> None:
        # Ensure interrupted download closes cleanly without breaking server
        large_data = b"Z" * (512 * 1024)
        status, _, _ = self._upload_file("abort-dl.bin", large_data)
        self.assertEqual(status, 201)

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(
                "GET",
                "/api/files/abort-dl.bin",
                headers={"X-LanDrop-Token": self.token},
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            first_chunk = resp.read(1024)
            self.assertEqual(len(first_chunk), 1024)
        finally:
            conn.close()

        # Verify server still responds cleanly and static assets stay XSS/CDN-free
        for static_path in ("/", "/static/index.html", "/static/style.css", "/static/app.js"):
            st, _, content = self._http_request("GET", static_path)
            self.assertEqual(st, 200)
            text = content.decode("utf-8")
            self.assertNotIn("http://", text.lower())
            self.assertNotIn("https://", text.lower())
            if static_path.endswith(".js"):
                self.assertNotIn("innerHTML", text)


if __name__ == "__main__":
    unittest.main()
