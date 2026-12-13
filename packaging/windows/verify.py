from contextlib import contextmanager
import filecmp
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, quote, urlsplit
import xml.etree.ElementTree as ET
import zipfile

from build import BUNDLE, ROOT, locations, release_files


HOST = "127.0.0.1"
CTRL_C = """
import ctypes, os, sys
kernel = ctypes.WinDLL('kernel32', use_last_error=True)
pid = int(sys.argv[1])
kernel.FreeConsole()
if not kernel.AttachConsole(pid) or not kernel.SetConsoleCtrlHandler(None, True):
    raise ctypes.WinError(ctypes.get_last_error())
members = (ctypes.c_ulong * 2)()
if kernel.GetConsoleProcessList(members, 2) != 2 or set(members) != {pid, os.getpid()}:
    sys.exit('Refusing to interrupt a shared console')
if not kernel.GenerateConsoleCtrlEvent(0, 0):
    raise ctypes.WinError(ctypes.get_last_error())
"""


def wait_for(condition, message):
    deadline = time.monotonic() + 8
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(message)
        time.sleep(0.04)


def desktop_window(pid, title="LanDrop", kind=None, visible=True):
    import ctypes
    from ctypes import wintypes

    user = ctypes.windll.user32
    windows = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and (not visible or user.IsWindowVisible(hwnd)):
            text = ctypes.create_unicode_buffer(128)
            name = ctypes.create_unicode_buffer(128)
            user.GetWindowTextW(hwnd, text, len(text))
            user.GetClassNameW(hwnd, name, len(name))
            if (title is None or text.value == title) and (kind is None or name.value == kind):
                windows.append(hwnd)
        return True

    user.EnumWindows(visit, 0)
    return windows[0] if windows else None


def tray_window(pid):
    return desktop_window(pid, "LanDrop Tray", "LanDrop.NotificationArea.v1", visible=False)


def icon_registered(handle):
    import ctypes as c
    from ctypes import wintypes as w

    class Identifier(c.Structure):
        _fields_ = [("size", w.DWORD), ("window", w.HWND), ("identifier", w.UINT), ("guid", w.DWORD * 4)]

    get_rect = c.WinDLL("shell32").Shell_NotifyIconGetRect
    get_rect.argtypes = [c.POINTER(Identifier), c.POINTER(w.RECT)]
    get_rect.restype = c.c_long
    data = Identifier(c.sizeof(Identifier), handle, 1)
    rect = w.RECT()
    return get_rect(c.byref(data), c.byref(rect)) == 0 and rect.right > rect.left


def choose_tray_item(pid, key):
    import ctypes as c
    from ctypes import wintypes as w

    user = c.WinDLL("user32", use_last_error=True)
    post = user.PostMessageW
    post.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    post.restype = w.BOOL
    owner = tray_window(pid)
    main = desktop_window(pid)
    if main:
        wait_for(lambda: not user.IsIconic(main) and not user.IsHungAppWindow(main),
                 "Desktop window did not finish restoring")
    menu = None
    for attempt in range(3):
        if not owner or not post(owner, 0x8001, 1, 0x205):
            raise AssertionError("Cannot open tray menu")
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            menu = desktop_window(pid, None, "#32768")
            if menu:
                break
            time.sleep(0.02)
        if menu:
            break
        print(f"Tray menu dismissed before selection on attempt {attempt + 1}", flush=True)
    if not menu:
        raise AssertionError("No native tray menu")
    if not post(menu, 0x0102, ord(key), 1):
        raise c.WinError(c.get_last_error())
    wait_for(lambda: not desktop_window(pid, None, "#32768"), "Menu selection was not processed")


def child_env(cwd, **overrides):
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("LANDROP_", "PYTHON", "VIRTUAL_ENV", "_PYI_"))}
    windows = Path(env["SYSTEMROOT"])
    system = windows / "System32"
    env.update(PATH=os.pathsep.join(map(str, (system, windows))),
               TMP=str(cwd), TEMP=str(cwd), TMPDIR=str(cwd), LANDROP_HOST=HOST,
               BROWSER=f"'{system / 'cmd.exe'}' /d /c echo BROWSER %s")
    env.update(overrides)
    return env


def request(port, path, token=None, body=None, headers=None, expected=200, mime=None, *, sha256=False):
    connection = http.client.HTTPConnection(HOST, port, timeout=5)
    headers = dict(headers or {})
    if token:
        headers["X-LanDrop-Token"] = token
    try:
        connection.request("GET" if body is None else "POST", path, body, headers)
        with connection.getresponse() as response:
            if response.status != expected:
                raise AssertionError(f"{path}: HTTP {response.status}, expected {expected}")
            if mime and response.headers.get_content_type() != mime:
                raise AssertionError(f"{path}: expected {mime}")
            if sha256:
                digest = hashlib.sha256()
                while chunk := response.read(65536):
                    digest.update(chunk)
                return digest.hexdigest()
            return response.read()
    finally:
        connection.close()


def unfinished_upload(port, token, shared):
    client = socket.create_connection((HOST, port), timeout=5)
    try:
        client.sendall((
            "POST /api/files HTTP/1.0\r\n"
            f"X-LanDrop-Token: {token}\r\n"
            "X-File-Name: unfinished.bin\r\nContent-Length: 999999\r\n\r\nstart"
        ).encode("ascii"))
        wait_for(lambda: any(shared.glob("*.part")), "Upload never created a .part file")
        return client
    except BaseException:
        client.close()
        raise


class PortableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work, output, cls.version, archive = locations()
        cls.folder = output / BUNDLE
        cls.archive = output / archive
        if not work.is_dir() or cls.folder.resolve().parent != output:
            raise ValueError("Invalid build or output path")
        temp = tempfile.TemporaryDirectory(prefix="便携 验证 ", dir=work)
        cls.temp = Path(temp.name).resolve()
        if cls.temp.parent != work:
            raise ValueError("Invalid verification workspace")
        cls.addClassCleanup(temp.cleanup)
        cls.cwd = cls.temp / "另一个 工作目录"
        cls.cwd.mkdir()
        cls.unpacked = cls.temp / "中文 解压路径" / BUNDLE
        expected = {file.relative_to(output).as_posix(): file for file in release_files(cls.folder)}
        if cls.folder_only:
            shutil.copytree(cls.folder, cls.unpacked)
            print(f"Pre-ZIP verification: {len(expected)} files.", flush=True)
            return
        with zipfile.ZipFile(cls.archive) as bundle:
            if sorted(bundle.namelist()) != sorted(expected):
                raise ValueError("ZIP entries do not exactly match the release directory")
            for name, original in expected.items():
                copy = bundle.extract(name, cls.unpacked.parent)
                if not filecmp.cmp(original, copy, shallow=False):
                    raise ValueError(f"ZIP differs from directory: {name}")
        print(f"ZIP verified: {len(expected)} files match, including static files and licenses.", flush=True)

    def command(self, folder):
        return [folder / "LanDrop-CLI.exe"]

    def run_cli(self, *args):
        return subprocess.run([*self.command(self.folder), *args], env=child_env(self.cwd),
                              cwd=self.cwd, stdin=subprocess.DEVNULL, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=15)

    @contextmanager
    def running(self, folder, *args, **env):
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        with subprocess.Popen(
            [*self.command(folder), *args], cwd=self.cwd, env=child_env(self.cwd, **env),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NEW_CONSOLE,
            startupinfo=startup,
        ) as proc:
            lines = []
            ready = threading.Event()

            def read_banner():
                for line in proc.stdout:
                    lines.append(line.strip())
                    if "Press Ctrl+C to stop." in line:
                        ready.set()

            reader = threading.Thread(target=read_banner, daemon=True)
            reader.start()
            try:
                wait_for(lambda: ready.is_set() or proc.poll() is not None, "Startup timeout")
                self.assertTrue(ready.is_set(), f"EXE stopped before startup (exit {proc.poll()})")
                url = next(line.split(":", 1)[1].strip() for line in lines if line.startswith("Local URL"))
                parsed = urlsplit(url)
                port = parsed.port
                token = parse_qs(parsed.query)["token"][0]
                self.assertEqual(parsed.hostname, HOST)
                self.assertGreater(port, 0)
                self.assertTrue(token)
                if "--no-open" not in args:
                    wait_for(lambda: f"BROWSER {url}" in lines, "Browser did not receive the local URL")
                self.pid = proc.pid
                yield port, token, lines
                self.assertIsNone(proc.poll())
                subprocess.run([sys.executable, "-I", "-B", "-c", CTRL_C, str(proc.pid)],
                               creationflags=subprocess.CREATE_NO_WINDOW, check=True, timeout=10)
                self.assertEqual(proc.wait(timeout=12), 0)
                reader.join(3)
                self.assertTrue("Shutting down LanDrop..." in lines, "Missing Ctrl+C shutdown message")
                if "--no-open" in args:
                    self.assertFalse(any(line.startswith("BROWSER ") for line in lines))
                with socket.socket() as check:
                    check.bind((HOST, port))
                    check.listen(1)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                reader.join(3)

    def check_web(self, port, token):
        for path, name, mime in (
            ("/", "index.html", "text/html"),
            ("/static/style.css", "style.css", "text/css"),
            ("/static/app.js", "app.js", "application/javascript"),
        ):
            data = request(port, path, mime=mime)
            self.assertEqual(data, (ROOT / "landrop" / "static" / name).read_bytes())
            self.assertNotRegex(data.lower(), rb"https?://")
        request(port, "/api/info", expected=401)
        request(port, "/api/info", "wrong", expected=401)
        info = json.loads(request(port, "/api/info", token))
        self.assertEqual(info["version"], self.version)
        self.assertEqual(info["port"], port)
        self.assertFalse(info["read_only"])
        svg = request(port, "/api/qr.svg", token, mime="image/svg+xml")
        self.assertEqual(ET.fromstring(svg).tag, "{http://www.w3.org/2000/svg}svg")

    def test_01_exe_architecture_and_help(self):
        for name, subsystem in (("LanDrop.exe", 2), ("LanDrop-CLI.exe", 3)):
            with (self.folder / name).open("rb") as exe:
                exe.seek(60)
                offset = struct.unpack("<I", exe.read(4))[0]
                exe.seek(offset)
                self.assertEqual(exe.read(6), b"PE\0\0\x64\x86")
                exe.seek(offset + 24 + 68)
                self.assertEqual(struct.unpack("<H", exe.read(2))[0], subsystem)
        result = self.run_cli("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for flag in ("--host", "--port", "--dir", "--token", "--ip", "--open",
                     "--no-qr", "--no-open", "--read-only", "--no-read-only"):
            self.assertIn(flag, result.stdout)

    def test_02_port_zero_assets_auth_qr_clipboard_file_sha256_and_interrupts(self):
        shared = self.cwd / "中文 传输"
        with self.running(self.folder, "--port", "0", "--dir", shared.name, "--no-open", "--no-qr",
                          LANDROP_DIR="ignored", LANDROP_PORT="bad") as (port, token, lines):
            self.assertFalse(any("Scan QR" in line for line in lines))
            self.check_web(port, token)
            text = "中文剪贴板\n第一行与第二行"
            body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
            request(port, "/api/clipboard", token, body, {"Content-Type": "application/json"}, 201)
            items = json.loads(request(port, "/api/clipboard", token))["items"]
            self.assertEqual(items[0]["text"], text)
            name = "原图 数据.bin"
            path = "/api/files/" + quote(name)
            data = bytes(range(256)) * 513 + b"end"
            digest = hashlib.sha256(data).hexdigest()
            meta = request(port, "/api/files", token, data, {"X-File-Name": quote(name)}, 201)
            self.assertEqual(json.loads(meta)["name"], name)
            self.assertEqual((shared / name).stat().st_size, len(data))
            request(port, path, expected=401)
            self.assertEqual(request(port, path, token, mime="application/octet-stream", sha256=True), digest)
            self.assertEqual(json.loads(request(port, path + "/sha256", token))["sha256"], digest)
            unfinished_upload(port, token, shared).close()
            wait_for(lambda: not any(shared.glob("*.part")), "Client abort left a .part file")
            client = unfinished_upload(port, token, shared)
            self.addCleanup(client.close)
        self.assertEqual(list(shared.iterdir()), [shared / name])

    def test_03_read_only_blocks_writes_and_preserves_files(self):
        shared = self.temp / "只读 目录"
        shared.mkdir()
        name = "只读 文档.md"
        (shared / name).write_text("保留", encoding="utf-8")
        with self.running(self.folder, "--read-only", "--no-open", "--port", "0",
                          LANDROP_DIR=str(shared)) as (port, token, _):
            self.assertTrue(json.loads(request(port, "/api/info", token))["read_only"])
            request(port, "/api/clipboard", token, b"{}", expected=403)
            request(port, "/api/files", token, b"x", {"X-File-Name": quote(name)}, 403)
            self.assertEqual(request(port, "/api/files/" + quote(name), token).decode("utf-8"), "保留")
        self.assertEqual(list(shared.iterdir()), [shared / name])

    def test_04_zip_no_arguments_default_browser_and_exe_relative_directory(self):
        shared = self.unpacked / "landrop_shared"
        self.assertFalse(shared.exists())
        with self.running(self.unpacked, LANDROP_PORT="0") as (port, token, lines):
            self.assertTrue(any("Scan QR" in line for line in lines))
            self.check_web(port, token)
            request(port, "/api/files", token, b"zip", {"X-File-Name": "check.txt"}, 201)
            self.assertEqual((shared / "check.txt").read_text(encoding="utf-8"), "zip")
        self.assertFalse((self.cwd / "landrop_shared").exists())
        self.assertFalse((self.unpacked / "_internal" / "landrop_shared").exists())
        with self.running(self.unpacked, "--port", "0", "--no-open") as (port, other, _):
            self.assertTrue(token != other, "Default token was reused")
            self.assertEqual(request(port, "/api/files/check.txt", other), b"zip")

    def test_05_default_port_fallback_and_explicit_conflict(self):
        folder = str(self.temp / "端口 测试")
        with socket.socket() as busy:
            try:
                busy.bind((HOST, 8000))
                busy.listen(1)
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (10013, 10048):
                    raise
            with self.running(self.folder, "--dir", folder, "--no-open") as (port, token, lines):
                self.assertIn(port, range(8001, 8021))
                self.assertTrue(any("Port Notice" in line for line in lines))
                request(port, "/api/info", token)
                result = self.run_cli("--dir", folder, "--port", str(port), "--no-open")
                self.assertEqual(result.returncode, 1)
                self.assertIn(str(port), result.stderr)

    def test_06_bad_dir_fails_without_replacing_existing_file(self):
        file = self.temp / "保留 文件"
        file.write_text("original", encoding="utf-8")
        result = self.run_cli("--dir", str(file), "--no-open")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--dir", result.stderr)
        self.assertEqual(file.read_text(encoding="utf-8"), "original")

    def check_desktop(self):
        import ctypes

        with socket.socket() as probe:
            probe.bind((HOST, 0))
            port = probe.getsockname()[1]
        token = secrets.token_urlsafe(12)
        shared = self.temp / "桌面 测试"
        settings = self.temp / "关闭退出" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"minimize_to_tray": False}), encoding="utf-8")
        env = child_env(self.cwd, LANDROP_TOKEN=token, LANDROP_PORT=str(port), LANDROP_DIR=str(shared),
                        LANDROP_CONFIG=str(settings))
        user = ctypes.windll.user32
        with subprocess.Popen([self.unpacked / "LanDrop.exe"], cwd=self.cwd, env=env) as proc:
            try:
                wait_for(lambda: desktop_window(proc.pid) or proc.poll() is not None, "No desktop window")
                hwnd = desktop_window(proc.pid)
                self.assertIsNotNone(hwnd, "Desktop stopped before startup")

                def connected():
                    try:
                        with socket.create_connection((HOST, port), timeout=0.3):
                            return True
                    except OSError:
                        return False

                wait_for(connected, "Desktop server did not start")
                self.check_web(port, token)
                icon = ctypes.c_size_t()
                self.assertTrue(user.SendMessageTimeoutW(hwnd, 0x7F, 1, 0, 2, 3000, ctypes.byref(icon)))
                self.assertTrue(icon.value, "Missing window icon")
                client = unfinished_upload(port, token, shared)
                with client:
                    self.assertTrue(user.PostMessageW(hwnd, 0x10, 0, 0))
                    self.assertEqual(proc.wait(timeout=12), 0)
                self.assertEqual(list(shared.iterdir()), [])
                self.assertIsNone(desktop_window(proc.pid))
                with socket.socket() as check:
                    check.bind((HOST, port))
                    check.listen(1)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

    def check_tray(self):
        import ctypes
        from ctypes import wintypes

        user = ctypes.WinDLL("user32", use_last_error=True)
        post = user.PostMessageW
        post.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        post.restype = wintypes.BOOL
        find = user.FindWindowExW
        find.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
        find.restype = wintypes.HWND
        with socket.socket() as free:
            free.bind((HOST, 0))
            port = free.getsockname()[1]
        shared = self.temp / "托盘测试"
        shared.mkdir()
        settings = self.temp / "托盘配置" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"shared_dir": str(shared), "preferred_port": port,
                                        "minimize_to_tray": True}, ensure_ascii=False), encoding="utf-8")
        token = secrets.token_urlsafe(12)
        env = child_env(self.cwd, LANDROP_TOKEN=token, LANDROP_CONFIG=str(settings))
        command = [self.unpacked / "LanDrop.exe"]

        def ready():
            try:
                return bool(request(port, "/api/info", token))
            except OSError:
                return False

        for cycle in range(10):
            with subprocess.Popen(command, cwd=self.cwd, env=env) as proc:
                try:
                    wait_for(lambda: desktop_window(proc.pid) or proc.poll() is not None, "Missing desktop UI")
                    hwnd = desktop_window(proc.pid)
                    self.assertIsNotNone(hwnd, "Close any other LanDrop desktop instance before testing")
                    wait_for(ready, "Saved port was not used")
                    wait_for(lambda: tray_window(proc.pid) and icon_registered(tray_window(proc.pid)),
                             "No registered system tray icon")
                    tray = tray_window(proc.pid)
                    if not cycle:
                        self.assertTrue(post(hwnd, 0x10, 0, 0))
                        wait_for(lambda: desktop_window(proc.pid, "最小化到托盘", "#32770"), "Missing first hint")
                        hint = desktop_window(proc.pid, "最小化到托盘", "#32770")
                        button = find(hint, None, "Button", None)
                        self.assertIsNotNone(button)
                        self.assertTrue(post(button, 0xF5, 0, 0))
                        wait_for(lambda: desktop_window(proc.pid) is None, "WM_CLOSE did not hide window")
                        request(port, "/api/files", token, b"background", {"X-File-Name": "tray.bin"}, 201)
                        self.assertEqual((shared / "tray.bin").read_bytes(), b"background")
                        second = subprocess.run(command, cwd=self.cwd, env=env, timeout=8)
                        self.assertEqual(second.returncode, 0)
                        wait_for(lambda: desktop_window(proc.pid) == hwnd, "Second launch did not restore window")
                        self.assertTrue(post(hwnd, 0x112, 0xF020, 0))
                        wait_for(lambda: desktop_window(proc.pid) is None, "Minimize did not hide window")
                        self.assertTrue(post(tray, 0x8001, 1, 0x203))
                        wait_for(lambda: desktop_window(proc.pid) == hwnd, "Tray did not restore window")
                        choose_tray_item(proc.pid, "s")
                        wait_for(lambda: desktop_window(proc.pid, "LanDrop 设置"), "Settings did not open")
                        self.assertTrue(post(desktop_window(proc.pid, "LanDrop 设置"), 0x10, 0, 0))
                        wait_for(lambda: not desktop_window(proc.pid, "LanDrop 设置"), "Settings did not close")
                    self.assertEqual(request(port, "/api/files/tray.bin", token), b"background")
                    choose_tray_item(proc.pid, "x")
                    self.assertEqual(proc.wait(timeout=12), 0)
                    self.assertIsNone(tray_window(proc.pid))
                    self.assertFalse(icon_registered(tray))
                    with socket.socket() as check:
                        check.bind((HOST, port))
                        check.listen(1)
                    print(f"Tray cycle {cycle + 1}/10: icon, saved settings, transfer, exit, port released", flush=True)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)


if __name__ == "__main__":
    if sys.platform != "win32":
        sys.exit("Run the portable integration tests on Windows.")
    PortableTests.folder_only = "--folder-only" in sys.argv
    if PortableTests.folder_only:
        sys.argv.remove("--folder-only")
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PortableTests)
    if "--desktop" in sys.argv:
        sys.argv.remove("--desktop")
        suite.addTest(PortableTests("check_desktop"))
        suite.addTest(PortableTests("check_tray"))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
