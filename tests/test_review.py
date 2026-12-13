import errno
import http.client
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote

from landrop.__main__ import main
from landrop.server import LanDropServer, create_server
from landrop.storage import FileStore, PathSecurityError


class TestStorageReview(unittest.TestCase):
    def test_rename_preserves_requested_case_on_disk(self):
        with tempfile.TemporaryDirectory() as folder:
            store = FileStore(folder)
            store.save_text("document.txt", "正文")
            result = store.rename_file("document.txt", "DOCUMENT.TXT")
            self.assertEqual(result["name"], "DOCUMENT.TXT")
            self.assertEqual(os.listdir(folder), ["DOCUMENT.TXT"])
            self.assertEqual((Path(folder) / "DOCUMENT.TXT").read_text(encoding="utf-8"), "正文")

    def test_invalid_batch_target_leaves_other_files_untouched(self):
        with tempfile.TemporaryDirectory() as folder:
            store = FileStore(folder)
            store.save_text("keep.txt", "keep")
            for name in ("pending.part.", "pending.Part ", "keep.txt:stream"):
                with self.subTest(name=name), self.assertRaises(PathSecurityError):
                    store.batch_delete_files(["keep.txt", name])
                self.assertTrue((Path(folder) / "keep.txt").is_file())


class TestStartupReview(unittest.TestCase):
    def test_non_port_errors_are_not_retried(self):
        exc = PermissionError(errno.EACCES, "directory", "shared")
        with patch("landrop.server.LanDropServer", side_effect=exc) as ctor:
            with self.assertRaises(PermissionError):
                create_server(auto_port_fallback=True)
            self.assertEqual(ctor.call_count, 1)

    def test_loopback_only_cli_advertises_bound_ip(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, {"LANDROP_IP": ""}),
            patch("landrop.server.list_lan_ips", return_value=["192.168.0.30"]),
            patch.object(LanDropServer, "serve_forever"),
            patch.object(LanDropServer, "shutdown"),
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            code = main(["--host", "127.0.0.1", "--port", "0", "--dir", folder, "--no-qr"])
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue().count("http://127.0.0.1:"), 2)
        self.assertNotIn("192.168.0.30", output.getvalue())


class TestHttpReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.server = LanDropServer(("127.0.0.1", 0), shared_dir=self.root, quiet=True)
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        if self.thread.is_alive():
            self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.assertFalse(self.thread.is_alive())

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        try:
            if "token=" not in path:
                path += "?token=" + quote(self.server.token, safe="")
            conn.request(method, path, body, headers or {})
            with conn.getresponse() as resp:
                return resp.status, resp.read()
        finally:
            conn.close()

    def test_part_upload_rejected_before_saving(self):
        for name in ("sample.part", "a.PART. ", "tmp.p?art"):
            with self.subTest(name=name):
                status, _ = self.request("POST", "/api/files", b"contents", {"X-File-Name": quote(name)})
                self.assertEqual(status, 400)
        self.assertEqual(os.listdir(self.root), [])
        self.assertEqual(self.server.event_broker.snapshot(), 0)

    def test_oversized_numbers_rejected_by_http_parser(self):
        number = "9" * 5000
        status, _ = self.request("POST", "/api/clipboard", b"", {"Content-Length": number})
        self.assertEqual(status, 400)
        self.server.file_store.save_text("a.txt", "abc")
        for value in (f"{number}-", f"0-{number}", f"-{number}"):
            with self.subTest(value=value[:10]):
                status, _ = self.request("GET", "/api/files/a.txt", headers={"Range": "bytes=" + value})
                self.assertEqual(status, 416)

    def test_query_tokens_work_but_do_not_appear_in_access_logs(self):
        self.server.quiet = False
        self.server.token = "中文+口令/1"
        log = io.StringIO()
        with patch("sys.stderr", log):
            self.assertEqual(self.request("GET", "/api/info")[0], 200)
            self.assertEqual(self.request("GET", "/api/info?token=invalid-test-token")[0], 401)
        self.assertIn("/api/info", log.getvalue())
        self.assertNotIn(quote(self.server.token, safe=""), log.getvalue())
        self.assertNotIn("invalid-test-token", log.getvalue())

    def test_qr_over_capacity_does_not_break_link(self):
        self.server.token = "x" * 300
        status, data = self.request("GET", "/api/qr.svg")
        self.assertEqual(status, 422)
        self.assertIn("error", json.loads(data))
        status, data = self.request("GET", "/api/info")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["access_url"], self.server.get_access_url())

    def test_invalid_text_or_filename_returns_400(self):
        for path, data in (
            ("/api/clipboard", {"text": "\ud800"}),
            ("/api/files/zip", {"files": ["\ud800"]}),
            ("/api/files/batch-delete", {"files": ["\ud800"]}),
        ):
            with self.subTest(path=path):
                status, _ = self.request("POST", path, json.dumps(data).encode("utf-8"))
                self.assertEqual(status, 400)
        self.assertEqual(self.server.clipboard_store.list_items(), [])

    def test_zip_temp_disk_full_returns_error_and_keeps_file(self):
        self.server.file_store.save_text("a.txt", "data")
        with patch("landrop.server.tempfile.mkstemp", side_effect=OSError(errno.ENOSPC, "no space")):
            status, data = self.request("POST", "/api/files/zip", b'{"files":["a.txt"]}')
        self.assertEqual(status, 507)
        self.assertIn("error", json.loads(data))
        self.assertEqual(os.listdir(self.root), ["a.txt"])

    def test_disk_fills_during_upload_cleans_up(self):
        with patch("landrop.storage.os.replace", side_effect=OSError(errno.ENOSPC, "no space")):
            status, _ = self.request("POST", "/api/files", b"data", {"X-File-Name": "a.txt"})
        self.assertEqual(status, 507)
        self.assertEqual(os.listdir(self.root), [])
        self.assertEqual(self.server.event_broker.snapshot(), 0)

    def test_shutdown_removes_incomplete_upload_with_client_open(self):
        with socket.create_connection(self.server.server_address, timeout=3) as client:
            conn = (
                "POST /api/files HTTP/1.0\r\n"
                f"X-LanDrop-Token: {self.server.token}\r\n"
                "X-File-Name: unfinished.bin\r\n"
                "Content-Length: 1000\r\n\r\nstart"
            )
            client.sendall(conn.encode("ascii"))
            deadline = time.monotonic() + 3
            while not list(self.root.glob("*.part")) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(list(self.root.glob("*.part")))
            self.stop_server()
            self.assertEqual(os.listdir(self.root), [])


if __name__ == "__main__":
    unittest.main()
