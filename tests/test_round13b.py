from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import io
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from landrop.server import create_server
from landrop.service_controller import ServiceController
from landrop.storage import CHUNK_SIZE, FileStore, MAX_CLIPBOARD_BYTES, sanitize_filename


class ReleaseStress(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.store = FileStore(self.root)

    def test_independent_stores_do_not_overwrite_concurrent_uploads(self):
        allocate = FileStore._allocate_unique_path
        start = threading.Barrier(6)

        def slow_disk(store, name):
            target = allocate(store, name)
            time.sleep(0.015)
            return target

        def save(index):
            store = FileStore(self.root)
            start.wait(5)
            return store.save_stream("同一  名字📷.tar.gz", io.BytesIO(bytes([index])), 1)["name"]

        with patch.object(FileStore, "_allocate_unique_path", slow_disk), ThreadPoolExecutor(6) as pool:
            names = list(pool.map(save, range(6)))
        self.assertEqual(len(set(names)), 6)
        self.assertEqual([(self.root / name).read_bytes() for name in names], [bytes([i]) for i in range(6)])
        self.assertFalse(list(self.root.glob("*.part")))

    def test_long_unicode_duplicate_names_keep_extension_and_byte_budget(self):
        raw = "资料📷" * 50 + ".jpg"
        names = [self.store.save_stream(raw, io.BytesIO(b"a"), 1)["name"] for _ in range(3)]
        self.assertEqual(len(set(names)), 3)
        self.assertTrue(names[-1].endswith(" (2).jpg"))
        for name in names + [sanitize_filename("CON." + "a" * 300), sanitize_filename("图." + "a" * 178)]:
            self.assertLessEqual(len(name.encode()), 180)

    def test_clipboard_limit_uses_decoded_utf8_bytes(self):
        with create_server("127.0.0.1", 0, self.root, quiet=True) as server:
            worker = threading.Thread(target=server.serve_forever, args=(0.02,))
            worker.start()
            try:
                prefix = "笔记\n    😀\n"
                value = prefix + "\x01" * (MAX_CLIPBOARD_BYTES - len(prefix.encode()))
                for text, status in [(value, 201), (value + "a", 413)]:
                    client = http.client.HTTPConnection(*server.server_address, timeout=10)
                    try:
                        client.request("POST", "/api/clipboard", json.dumps({"text": text}).encode(),
                                       {"X-LanDrop-Token": server.token, "Content-Type": "application/json"})
                        with client.getresponse() as response:
                            self.assertEqual(response.status, status)
                            if status == 201:
                                self.assertEqual(json.load(response)["text"], text)
                    finally:
                        client.close()
            finally:
                server.shutdown()
                worker.join(5)
            self.assertFalse(worker.is_alive())

    def test_cases_rename_hash_and_missing_batch(self):
        source = b"a" * (CHUNK_SIZE + 1)
        name = self.store.save_stream("相册  A.TXT", io.BytesIO(source), len(source))["name"]
        target = self.store.rename_file(name, "相册  a.txt")["name"]
        self.assertEqual(target, "相册  a.txt")
        self.assertEqual([file.name for file in self.root.iterdir()], [target])
        with ThreadPoolExecutor(4) as pool:
            results = [pool.submit(self.store.compute_sha256, target) for _ in range(3)]
            self.store.save_text("sample.md", "  示例\n")
            for result in results:
                self.assertEqual(result.result(5)["sha256"], hashlib.sha256(source).hexdigest())
        deleted, missing = self.store.batch_delete_files([target, "absent", target])
        self.assertEqual((deleted, missing), ([target], ["absent"]))
        self.assertEqual((self.root / "sample.md").read_text(encoding="utf-8"), "  示例\n")

    def test_ten_restarts_and_directory_switches_release_resources(self):
        service = ServiceController(self.root / "start", host="127.0.0.1", port=0)
        self.addCleanup(service.stop)
        for i in range(10):
            initial = service.start()
            active = service.change_directory(self.root / f"隔离 {i}")
            self.assertNotEqual(initial.lan_url, active.lan_url)
            self.assertTrue(active.shared_dir.is_dir())
            service.stop()
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", active.port))
                probe.listen()
            self.assertFalse(any(t.name == "LanDrop-HTTP" for t in threading.enumerate()))
        self.assertFalse(list(self.root.rglob("*.part")))

    def test_cancel_download_and_zip_releases_handles(self):
        file = self.root / "sample.bin"
        with file.open("wb") as stream:
            stream.truncate(CHUNK_SIZE * 128)
        with create_server("127.0.0.1", 0, self.root, quiet=True) as server:
            worker = threading.Thread(target=server.serve_forever, args=(0.02,))
            worker.start()
            try:
                with patch.object(tempfile, "tempdir", str(self.root)):
                    for method, path, body in (("GET", "/api/files/sample.bin", None),
                                               ("POST", "/api/files/zip", b'{"files":["sample.bin"]}')):
                        client = http.client.HTTPConnection(*server.server_address, timeout=8)
                        try:
                            client.request(method, path, body, {"X-LanDrop-Token": server.token,
                                                               "Content-Type": "application/json"})
                            with client.getresponse() as response:
                                self.assertEqual(response.status, 200)
                                self.assertEqual(response.read(1), b"P" if body else b"\0")
                        finally:
                            client.close()
            finally:
                server.shutdown()
                worker.join(5)
            self.assertFalse(worker.is_alive())
        self.assertEqual(list(self.root.iterdir()), [file])
        file.unlink()
