from concurrent.futures import ThreadPoolExecutor
import ctypes as c
from ctypes import wintypes as w
import hashlib
import http.client
import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import quote

from build import BUNDLE, locations
from release import checksum
from verify import HOST, PortableTests, request


MIB = 1024 * 1024
BLOCK = bytes(range(256)) * 256


def peak_memory(pid):
    class Counters(c.Structure):
        _fields_ = [("size", w.DWORD), ("faults", w.DWORD), ("peak", c.c_size_t),
                    ("other", c.c_size_t * 7)]
    kernel = c.WinDLL("kernel32")
    kernel.OpenProcess.restype = w.HANDLE
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    stats = c.WinDLL("psapi").GetProcessMemoryInfo
    stats.argtypes = [w.HANDLE, c.POINTER(Counters), w.DWORD]
    proc = kernel.OpenProcess(0x0410, False, pid)
    if proc:
        try:
            counters = Counters(c.sizeof(Counters))
            if stats(proc, c.byref(counters), c.sizeof(counters)):
                return f"{counters.peak / MIB:.2f}"
        finally:
            kernel.CloseHandle(proc)
    return "unavailable"


def send_stream(port, token, source, size):
    conn = http.client.HTTPConnection(HOST, port, timeout=120, blocksize=65536)
    try:
        with source.open("rb") as body:
            conn.request("POST", "/api/files", body, {"Content-Length": str(size),
                         "X-File-Name": quote(source.name), "X-LanDrop-Token": token})
            with conn.getresponse() as result:
                if result.status != 201 or json.load(result)["size"] != size:
                    raise AssertionError(f"Failed upload of {size} bytes: {result.status}")
    finally:
        conn.close()


class TransferTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="release-", dir=work)
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name)
        self.shared = self.cwd / "接收 目录"
        self.shared.mkdir()
        self.runner = PortableTests()
        self.runner.cwd = self.cwd

    def launch(self):
        return self.runner.running(output / BUNDLE, "--port", "0", "--no-open", "--no-qr", "--dir", self.shared)

    def test_two_processes_same_name(self):
        with self.launch() as a, self.launch() as b:
            for index in range(3):
                barrier = threading.Barrier(6)

                def upload(number):
                    port, token, _ = (a, b)[number % 2]
                    data = f"sample {index}/{number}".encode()
                    barrier.wait(8)
                    meta = request(port, "/api/files", token, data, {"X-File-Name": quote(f"原图  📷 {index}.jpg")}, 201)
                    name = json.loads(meta)["name"]
                    self.assertEqual((self.shared / name).read_bytes(), data)
                    return name

                with ThreadPoolExecutor(6) as pool:
                    self.assertEqual(len(set(pool.map(upload, range(6)))), 6)
        self.assertEqual(len(list(self.shared.iterdir())), 18)
        self.assertFalse(list(self.shared.glob("*.part")))

    def test_byte_samples_by_extension(self):
        extensions = ("txt", "md", "pdf", "docx", "xlsx", "zip", "jpg", "png", "webp", "gif", "mp4", "bin", "")
        with self.launch() as (port, token, _):
            for ext in extensions:
                name = "文件  📷" + (f".{ext}" if ext else "")
                payload = ("测试\n" + ext).encode() + BLOCK
                meta = request(port, "/api/files", token, payload, {"X-File-Name": quote(name)}, 201)
                self.assertEqual(json.loads(meta)["name"], name)
                result = request(port, "/api/files/" + quote(name), token, sha256=True)
                self.assertEqual(result, hashlib.sha256(payload).hexdigest())
        print("13 synthetic byte samples by extension (no format decoding)", flush=True)

    def test_streaming_boundaries(self):
        sizes = [0, 1, 65535, 65536, 65537, MIB, 10 * MIB]
        if large:
            sizes.extend([100 * MIB, 1024 * MIB, 4096 * MIB + 1])
        with self.launch() as (port, token, _):
            print("bytes | up s | down s | up MiB/s | down MiB/s | server peak MiB | SHA-256", flush=True)
            for size in sizes:
                free = shutil.disk_usage(self.cwd).free
                if free < 2 * size + 512 * MIB:
                    raise RuntimeError(f"Insufficient free space to test {size} bytes safely")
                source = self.cwd / "boundary.bin"
                with source.open("xb") as stream:
                    remaining = size
                    while remaining:
                        remaining -= stream.write(BLOCK[:remaining])
                sha = checksum(source)
                start = time.perf_counter()
                send_stream(port, token, source, size)
                uploaded = time.perf_counter() - start
                saved = self.shared / source.name
                self.assertEqual(checksum(saved), sha)
                start = time.perf_counter()
                received = request(port, "/api/files/boundary.bin", token, sha256=True)
                downloaded = time.perf_counter() - start
                self.assertEqual(received, sha)
                print(f"{size} | {uploaded:.4f} | {downloaded:.4f} | {size/MIB/uploaded:.2f} | "
                      f"{size/MIB/downloaded:.2f} | {peak_memory(self.runner.pid)} | {sha}", flush=True)
                source.unlink()
                saved.unlink()
        self.assertEqual(list(self.shared.iterdir()), [])


if __name__ == "__main__":
    large = "--large" in sys.argv
    if large:
        sys.argv.remove("--large")
    work, output, _, _ = locations()
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TransferTests)
    sys.exit(0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1)
