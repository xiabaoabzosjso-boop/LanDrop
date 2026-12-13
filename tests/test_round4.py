"""Round 4 edge-case, concurrency stress, and architectural invariant tests."""

from __future__ import annotations

import ast
import hashlib
import http.client
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import xml.etree.ElementTree as ET

from landrop.server import LanDropServer
from landrop.storage import (
    CHUNK_SIZE,
    MAX_CLIPBOARD_ITEMS,
    InvalidFilenameError,
    sanitize_filename,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestArchitectureInvariants(unittest.TestCase):
    """Enforce zero third-party Python dependencies and zero external frontend CDNs."""

    def test_python_files_use_only_stdlib_and_landrop_imports(self) -> None:
        source_dirs = [PROJECT_ROOT / "landrop", PROJECT_ROOT / "tests"]
        py_files = sorted(
            path
            for directory in source_dirs
            for path in directory.rglob("*.py")
        )
        self.assertGreater(len(py_files), 0)

        allowed_top_level = {"landrop"} | sys.stdlib_module_names
        violations: list[str] = []

        for py_file in py_files:
            rel_path = py_file.relative_to(PROJECT_ROOT)
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))
            in_landrop_pkg = py_file.is_relative_to(PROJECT_ROOT / "landrop")

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top_pkg = alias.name.split(".", 1)[0]
                        if top_pkg not in allowed_top_level:
                            violations.append(
                                f"{rel_path}:{node.lineno} imports disallowed module {alias.name!r}"
                            )
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        if not in_landrop_pkg:
                            violations.append(
                                f"{rel_path}:{node.lineno} uses relative import outside landrop/"
                            )
                        continue
                    if not node.module:
                        violations.append(f"{rel_path}:{node.lineno} has empty ImportFrom module")
                        continue
                    top_pkg = node.module.split(".", 1)[0]
                    if top_pkg not in allowed_top_level:
                        violations.append(
                            f"{rel_path}:{node.lineno} imports disallowed module {node.module!r}"
                        )

        self.assertEqual(violations, [], "Disallowed non-stdlib imports found:\n" + "\n".join(violations))

    def test_static_assets_contain_no_external_cdn_or_urls(self) -> None:
        static_dir = PROJECT_ROOT / "landrop" / "static"
        self.assertTrue(static_dir.is_dir())
        files = sorted(p for p in static_dir.rglob("*") if p.is_file())
        self.assertGreaterEqual(len(files), 3)

        for asset in files:
            content = asset.read_text(encoding="utf-8")
            lowered = content.lower()
            rel = asset.relative_to(PROJECT_ROOT)
            self.assertNotIn("http://", lowered, f"External http:// URL found in {rel}")
            self.assertNotIn("https://", lowered, f"External https:// URL found in {rel}")
            self.assertNotIn('src="//', lowered, f"Protocol-relative src found in {rel}")
            self.assertNotIn('href="//', lowered, f"Protocol-relative href found in {rel}")
            self.assertNotIn("url(//", lowered, f"Protocol-relative CSS url found in {rel}")
            if asset.suffix.lower() == ".js":
                self.assertNotIn("innerHTML", content, f"Forbidden innerHTML usage in {rel}")


class TestBoundaryConditions(unittest.TestCase):
    """Verify clipboard eviction limits and extreme filename sanitization boundaries."""

    def setUp(self) -> None:
        self._outer_tmpdir = tempfile.TemporaryDirectory()
        self.shared_dir = Path(self._outer_tmpdir.name) / "shared"
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        self.token = "round4-boundary-token"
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
        self.thread.join(timeout=2.0)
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
            return resp.status, resp_headers, resp.read()
        finally:
            conn.close()

    def test_clipboard_capacity_limit_55_writes_retains_latest_50_newest_first(self) -> None:
        total_writes = MAX_CLIPBOARD_ITEMS + 5
        self.assertEqual(total_writes, 55)

        for idx in range(total_writes):
            body = json.dumps({"text": f"clip-{idx:02d}"}).encode("utf-8")
            status, _, _ = self._http_request(
                "POST",
                "/api/clipboard",
                body=body,
                headers={
                    "X-LanDrop-Token": self.token,
                    "Content-Type": "application/json",
                },
            )
            self.assertEqual(status, 201)

        list_status, _, raw = self._http_request(
            "GET",
            "/api/clipboard",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(list_status, 200)
        items = json.loads(raw.decode("utf-8"))["items"]
        texts = [item["text"] for item in items]

        self.assertEqual(len(texts), 50)
        self.assertEqual(texts, [f"clip-{idx:02d}" for idx in range(54, 4, -1)])
        for evicted_idx in range(5):
            self.assertNotIn(f"clip-{evicted_idx:02d}", texts)

    def test_filename_sanitization_extreme_boundaries_and_safe_disk_storage(self) -> None:
        rejected_inputs = [
            "",
            "   ",
            "\x00\n\r\t",
            ':*?"<>|',
            "...",
            "  . . .  ",
            ".",
            "..",
            "dir/..",
            "C:\\",
        ]
        for bad_name in rejected_inputs:
            with self.subTest(rejected=bad_name):
                with self.assertRaises(InvalidFilenameError):
                    sanitize_filename(bad_name)
                status, _, _ = self._http_request(
                    "POST",
                    "/api/files",
                    body=b"should-reject",
                    headers={
                        "X-LanDrop-Token": self.token,
                        "X-File-Name": urllib.parse.quote(bad_name, safe=""),
                        "Content-Length": "13",
                    },
                )
                self.assertEqual(status, 400)

        self.assertEqual(list(self.shared_dir.iterdir()), [])

        long_ascii = ("a" * 240) + ".markdown"
        long_utf8 = ("中文测试" * 60) + ".txt"
        long_reserved = "CON." + ("x" * 240)

        cases = [
            ("CON.txt", "_CON.txt"),
            ("nul", "_nul"),
            ("AUX.jpg", "_AUX.jpg"),
            ("PRN", "_PRN"),
            ("com1.log", "_com1.log"),
            ("LPT9.bin", "_LPT9.bin"),
            ("  con .txt  ", "_con .txt"),
            ("ctrl\x00mid\nend\r\t.txt", "ctrlmidend.txt"),
            ('bad:*?"<>|name.txt', "badname.txt"),
            (r"..\..\escape\sub\weird:*?" + '"<>|.log', "weird.log"),
            ("  note.md  ", "note.md"),
            ("trailing-dots.txt.. . ", "trailing-dots.txt"),
        ]
        for raw_name, expected_name in cases:
            self.assertEqual(sanitize_filename(raw_name), expected_name)

        upload_names = [raw for raw, _ in cases] + [long_ascii, long_utf8, long_reserved]
        resolved_root = self.shared_dir.resolve()

        for idx, raw_name in enumerate(upload_names):
            with self.subTest(upload=raw_name[:40]):
                payload = f"boundary-payload-{idx}-{raw_name}".encode("utf-8")
                status, _, resp_bytes = self._http_request(
                    "POST",
                    "/api/files",
                    body=payload,
                    headers={
                        "X-LanDrop-Token": self.token,
                        "X-File-Name": urllib.parse.quote(raw_name, safe=""),
                        "Content-Length": str(len(payload)),
                    },
                )
                self.assertEqual(status, 201, f"Upload failed for {raw_name!r}: {resp_bytes!r}")
                meta = json.loads(resp_bytes.decode("utf-8"))
                saved_name = str(meta["name"])
                saved_path = (resolved_root / saved_name).resolve()

                self.assertTrue(saved_path.is_file())
                self.assertEqual(saved_path.parent, resolved_root)
                self.assertTrue(saved_path.is_relative_to(resolved_root))
                self.assertEqual(saved_path.read_bytes(), payload)

                if raw_name is long_ascii:
                    self.assertTrue(saved_name.endswith(".markdown"))
                    self.assertLessEqual(len(saved_name), 200)
                elif raw_name is long_utf8:
                    self.assertTrue(saved_name.endswith(".txt"))
                    self.assertLessEqual(len(saved_name.encode("utf-8")), 200)
                elif raw_name is long_reserved:
                    self.assertTrue(saved_name.startswith("_CON."))
                    self.assertLessEqual(len(saved_name.encode("utf-8")), 200)

                dl_status, _, dl_bytes = self._http_request(
                    "GET",
                    f"/api/files/{urllib.parse.quote(saved_name, safe='')}",
                    headers={"X-LanDrop-Token": self.token},
                )
                self.assertEqual(dl_status, 200)
                self.assertEqual(dl_bytes, payload)

        # Ensure nothing leaked into parent directory and no .part files remain
        self.assertEqual(
            [p.name for p in resolved_root.parent.iterdir()],
            [resolved_root.name],
        )
        self.assertEqual(
            [p for p in resolved_root.iterdir() if p.name.lower().endswith(".part")],
            [],
        )


class TestConcurrentMixedStress(unittest.TestCase):
    """Mixed stress test with 2 active SSE clients, concurrent ops, and fast shutdown."""

    def setUp(self) -> None:
        self._outer_tmpdir = tempfile.TemporaryDirectory()
        self.shared_dir = Path(self._outer_tmpdir.name) / "shared"
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        self.token = "round4-stress-token"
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
        self.thread.join(timeout=2.0)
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

    @staticmethod
    def _read_sse_until_connected(resp: http.client.HTTPResponse) -> None:
        deadline = time.monotonic() + 3.0
        saw_connected = False
        while time.monotonic() < deadline:
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if line == "event: connected":
                saw_connected = True
            elif line == "" and saw_connected:
                return
        raise AssertionError("SSE client did not receive connected handshake in time")

    def test_mixed_concurrency_with_2_active_sse_clients_and_fast_shutdown(self) -> None:
        # Seed a read-only shared file > 64 KiB so workers also test concurrent downloads.
        seed_data = random.Random(4201).randbytes(96 * 1024 + 321)
        seed_sha256 = hashlib.sha256(seed_data).hexdigest()
        seed_status, _, _ = self._http_request(
            "POST",
            "/api/files",
            body=seed_data,
            headers={
                "X-LanDrop-Token": self.token,
                "X-File-Name": "seed-shared.bin",
                "Content-Length": str(len(seed_data)),
            },
        )
        self.assertEqual(seed_status, 201)

        # Open 2 active SSE clients and keep reading frames until server shutdown closes them.
        encoded_token = urllib.parse.quote(self.token, safe="")
        sse_conns: list[http.client.HTTPConnection] = []
        sse_resps: list[http.client.HTTPResponse] = []
        sse_updates: list[list[str]] = [[], []]
        sse_errors: list[BaseException] = []
        sse_lock = threading.Lock()

        try:
            for _ in range(2):
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                conn.request("GET", f"/api/events?token={encoded_token}")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self._read_sse_until_connected(resp)
                sse_conns.append(conn)
                sse_resps.append(resp)

            def sse_reader(idx: int, resp: http.client.HTTPResponse) -> None:
                try:
                    while True:
                        raw_line = resp.readline()
                        if not raw_line:
                            break
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if line.startswith("data:"):
                            with sse_lock:
                                sse_updates[idx].append(line)
                except (
                    BrokenPipeError,
                    ConnectionResetError,
                    ConnectionAbortedError,
                    OSError,
                    http.client.HTTPException,
                ):
                    # Expected only once shutdown/close closes the socket; if unexpected,
                    # worker assertions / sse_updates / shutdown assertions still run.
                    pass
                except BaseException as exc:  # pragma: no cover
                    with sse_lock:
                        sse_errors.append(exc)

            sse_threads = [
                threading.Thread(target=sse_reader, args=(i, sse_resps[i]), daemon=True)
                for i in range(2)
            ]
            for st in sse_threads:
                st.start()

            total_workers = 10
            barrier = threading.Barrier(total_workers)
            worker_errors: list[BaseException] = []
            status_codes: list[int] = []
            kept_digests: dict[str, str] = {}
            state_lock = threading.Lock()

            def record_status(code: int) -> None:
                with state_lock:
                    status_codes.append(code)
                if code >= 500:
                    raise AssertionError(f"Received server error HTTP {code}")

            def clipboard_worker(wid: int) -> None:
                try:
                    barrier.wait(timeout=10.0)
                    for step in range(6):
                        text = f"stress-clip-{wid}-{step}"
                        st, _, raw = self._http_request(
                            "POST",
                            "/api/clipboard",
                            body=json.dumps({"text": text}).encode("utf-8"),
                            headers={
                                "X-LanDrop-Token": self.token,
                                "Content-Type": "application/json",
                            },
                        )
                        record_status(st)
                        self.assertEqual(st, 201)
                        item_id = json.loads(raw.decode("utf-8"))["id"]

                        gst, _, graw = self._http_request(
                            "GET",
                            "/api/clipboard",
                            headers={"X-LanDrop-Token": self.token},
                        )
                        record_status(gst)
                        self.assertEqual(gst, 200)
                        _ = json.loads(graw.decode("utf-8"))["items"]

                        if step % 2 == 1:
                            dst, _, _ = self._http_request(
                                "DELETE",
                                f"/api/clipboard/{item_id}",
                                headers={"X-LanDrop-Token": self.token},
                            )
                            record_status(dst)
                            self.assertEqual(dst, 200)
                except BaseException as exc:  # pragma: no cover
                    with state_lock:
                        worker_errors.append(exc)

            def file_worker(wid: int) -> None:
                try:
                    rng = random.Random(5000 + wid)
                    barrier.wait(timeout=10.0)
                    for step in range(4):
                        fname = f"stress-w{wid}-s{step}.bin"
                        payload = rng.randbytes(CHUNK_SIZE + 5000 + step * 1111)
                        expected_digest = hashlib.sha256(payload).hexdigest()

                        ust, _, u_raw = self._http_request(
                            "POST",
                            "/api/files",
                            body=payload,
                            headers={
                                "X-LanDrop-Token": self.token,
                                "X-File-Name": fname,
                                "Content-Length": str(len(payload)),
                            },
                        )
                        record_status(ust)
                        self.assertEqual(ust, 201)
                        actual_name = str(json.loads(u_raw.decode("utf-8"))["name"])
                        self.assertEqual(actual_name, fname)

                        lst, _, l_raw = self._http_request(
                            "GET",
                            "/api/files",
                            headers={"X-LanDrop-Token": self.token},
                        )
                        record_status(lst)
                        self.assertEqual(lst, 200)
                        _ = json.loads(l_raw.decode("utf-8"))["files"]

                        # Download own file and shared seed file, checking SHA-256
                        dst, _, dl_bytes = self._http_request(
                            "GET",
                            f"/api/files/{urllib.parse.quote(actual_name, safe='')}",
                            headers={"X-LanDrop-Token": self.token},
                        )
                        record_status(dst)
                        self.assertEqual(dst, 200)
                        self.assertEqual(hashlib.sha256(dl_bytes).hexdigest(), expected_digest)

                        sst, _, seed_dl = self._http_request(
                            "GET",
                            "/api/files/seed-shared.bin",
                            headers={"X-LanDrop-Token": self.token},
                        )
                        record_status(sst)
                        self.assertEqual(sst, 200)
                        self.assertEqual(hashlib.sha256(seed_dl).hexdigest(), seed_sha256)

                        if step % 2 == 1:
                            del_st, _, _ = self._http_request(
                                "DELETE",
                                f"/api/files/{urllib.parse.quote(actual_name, safe='')}",
                                headers={"X-LanDrop-Token": self.token},
                            )
                            record_status(del_st)
                            self.assertEqual(del_st, 200)
                        else:
                            with state_lock:
                                kept_digests[actual_name] = expected_digest
                except BaseException as exc:  # pragma: no cover
                    with state_lock:
                        worker_errors.append(exc)

            def dup_upload_worker(wid: int) -> None:
                try:
                    rng = random.Random(7000 + wid)
                    barrier.wait(timeout=10.0)
                    for step in range(3):
                        payload = rng.randbytes(CHUNK_SIZE + 1234 + step * 333)
                        expected_digest = hashlib.sha256(payload).hexdigest()
                        ust, _, u_raw = self._http_request(
                            "POST",
                            "/api/files",
                            body=payload,
                            headers={
                                "X-LanDrop-Token": self.token,
                                "X-File-Name": "stress-dup.bin",
                                "Content-Length": str(len(payload)),
                            },
                        )
                        record_status(ust)
                        self.assertEqual(ust, 201)
                        assigned_name = str(json.loads(u_raw.decode("utf-8"))["name"])
                        with state_lock:
                            self.assertNotIn(assigned_name, kept_digests)
                            kept_digests[assigned_name] = expected_digest
                except BaseException as exc:  # pragma: no cover
                    with state_lock:
                        worker_errors.append(exc)

            def qr_worker() -> None:
                try:
                    barrier.wait(timeout=10.0)
                    for _ in range(8):
                        qst, _, qraw = self._http_request(
                            "GET",
                            "/api/qr.svg",
                            headers={"X-LanDrop-Token": self.token},
                        )
                        record_status(qst)
                        self.assertEqual(qst, 200)
                        root = ET.fromstring(qraw.decode("utf-8"))
                        self.assertTrue(root.tag.endswith("svg"))

                        ist, _, iraw = self._http_request(
                            "GET",
                            "/api/info",
                            headers={"X-LanDrop-Token": self.token},
                        )
                        record_status(ist)
                        self.assertEqual(ist, 200)
                        self.assertIn("sync_version", json.loads(iraw.decode("utf-8")))
                except BaseException as exc:  # pragma: no cover
                    with state_lock:
                        worker_errors.append(exc)

            threads = (
                [threading.Thread(target=clipboard_worker, args=(i,)) for i in range(3)]
                + [threading.Thread(target=file_worker, args=(i,)) for i in range(3)]
                + [threading.Thread(target=dup_upload_worker, args=(i,)) for i in range(2)]
                + [threading.Thread(target=qr_worker) for _ in range(2)]
            )
            self.assertEqual(len(threads), total_workers)

            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30.0)
                self.assertFalse(t.is_alive(), "Stress worker timed out")

            self.assertEqual(worker_errors, [])
            self.assertEqual(sse_errors, [])
            self.assertFalse(any(code >= 500 for code in status_codes))
            self.assertEqual(
                [p for p in self.shared_dir.iterdir() if p.name.lower().endswith(".part")],
                [],
            )

            # Verify every kept file (including auto-numbered duplicates) is intact
            kept_digests["seed-shared.bin"] = seed_sha256
            for fname, expected_digest in kept_digests.items():
                file_path = self.shared_dir / fname
                self.assertTrue(file_path.is_file(), f"Missing expected file {fname}")
                actual_digest = hashlib.sha256(file_path.read_bytes()).hexdigest()
                self.assertEqual(actual_digest, expected_digest, f"Corrupted file {fname}")

            # Both active SSE clients should have received live update events
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with sse_lock:
                    if len(sse_updates[0]) > 0 and len(sse_updates[1]) > 0:
                        break
                time.sleep(0.05)
            with sse_lock:
                self.assertGreater(len(sse_updates[0]), 0)
                self.assertGreater(len(sse_updates[1]), 0)

            # Shut down server WHILE both SSE clients are still open and active (< 2s)
            t0 = time.monotonic()
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0, f"Shutdown took too long: {elapsed:.2f}s")
            self.assertFalse(self.thread.is_alive())

            for st in sse_threads:
                st.join(timeout=2.0)
                self.assertFalse(st.is_alive(), "SSE reader thread did not exit on shutdown")
        finally:
            for conn in sse_conns:
                conn.close()


class TestCliHelpSubprocess(unittest.TestCase):
    """Verify `python -m landrop --help` subprocess output and exit code."""

    def test_cli_help_exit_zero_and_lists_all_flags(self) -> None:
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
        for flag in ("--host", "--port", "--dir", "--token", "--no-qr"):
            self.assertIn(flag, proc.stdout)


if __name__ == "__main__":
    unittest.main()
