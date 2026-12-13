import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch

from landrop import __version__, config, desktop, settings_dialog
from landrop.server import create_server


ROOT = Path(__file__).resolve().parents[1]
WINDOWS = ROOT / "packaging" / "windows"


def load(name):
    spec = importlib.util.spec_from_file_location(name, WINDOWS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build = load("build")
with patch.dict(sys.modules, build=build):
    release = load("release")


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.app = self.root / "中文 安装"
        self.app.mkdir()

    def test_release_metadata_and_names(self):
        self.assertEqual(__version__, "1.2.0")
        self.assertEqual(release.version(), __version__)
        self.assertEqual(release.names(__version__), (
            "LanDrop-1.2.0-Windows-x64-Setup.exe", "LanDrop-1.2.0-Windows-x64-Portable.zip"))
        for name in ("CHANGELOG.md", "README.md"):
            self.assertIn(__version__, (ROOT / name).read_text(encoding="utf-8"))
        spec = (WINDOWS / "LanDrop.spec").read_text(encoding="utf-8")
        for item in ("LANDROP_BUILD_VERSION", '"FileVersion", version', '"ProductVersion", version'):
            self.assertIn(item, spec)

    def test_about_shows_release_version(self):
        show = Mock()
        with patch.dict(sys.modules, tkinter=types.SimpleNamespace(messagebox=types.SimpleNamespace(showinfo=show))):
            settings_dialog.SettingsDialog.show_about(Mock())
        self.assertIn("LanDrop v1.2.0", show.call_args.args[1])

    def test_api_version(self):
        with create_server("127.0.0.1", 0, self.root, quiet=True) as server:
            worker = threading.Thread(target=server.serve_forever, args=(0.02,))
            worker.start()
            client = http.client.HTTPConnection(*server.server_address, timeout=4)
            try:
                client.request("GET", "/api/info", headers={"X-LanDrop-Token": server.token})
                with client.getresponse() as result:
                    self.assertEqual(result.status, 200)
                    self.assertEqual(json.load(result)["version"], "1.2.0")
            finally:
                client.close()
                server.shutdown()
                worker.join(4)
            self.assertFalse(worker.is_alive())

    def test_installation_and_portable_paths(self):
        home = self.root / "用户"
        local = home / "Local"
        with patch.dict(os.environ, {"LOCALAPPDATA": str(local)}, clear=True), patch.object(Path, "home", return_value=home):
            portable = desktop.parse_options([], self.app)
            self.assertEqual(portable.path, self.app / "config" / "settings.json")
            self.assertEqual(Path(portable.base["shared_dir"]), self.app / "landrop_shared")
            flag = self.app / "_internal" / "landrop" / "installed.txt"
            flag.parent.mkdir(parents=True)
            flag.touch()
            installed = desktop.parse_options([], self.app)
            self.assertEqual(installed.path, local / "LanDrop" / "settings.json")
            self.assertEqual(Path(installed.base["shared_dir"]), home / "LanDrop Shared")
            selected = config.Settings(shared_dir=str(self.root / "原目录"))
            self.assertEqual(installed.runtime(selected)["shared_dir"], selected.shared_dir)
            explicit = desktop.parse_options(["--dir", str(self.root / "临时")], self.app)
            self.assertEqual(explicit.runtime(selected)["shared_dir"], str(self.root / "临时"))
            config.check_location(installed.path, installed.base["shared_dir"], self.app)

    def test_installer_uses_current_user_and_explicit_payload(self):
        script = (WINDOWS / "LanDrop.iss").read_text(encoding="utf-8-sig")
        for expected in ("AppId=", "AppVersion={#AppVersion}", "PrivilegesRequired=lowest", "SetupArchitecture=x64",
                         "ChineseSimplified.isl", "LicenseFile=", "UsePreviousAppDir=yes", "ComparePackedVersion",
                         "CloseApplications=no", "AppMutex=", "postinstall skipifsilent", "{userdesktop}",
                         "{userprograms}", "#include PayloadList", "installed.txt", "Windows-x64-Setup"):
            self.assertIn(expected, script)
        for forbidden in ("[uninstalldelete]", "[installdelete]", "recursesubdirs", "taskkill", "netsh", "https://"):
            self.assertNotIn(forbidden, script.lower())
        for name in ("build_installer", "verify_installer", "build_windows", "verify_portable"):
            self.assertTrue((ROOT / "scripts" / f"{name}.ps1").is_file())
        self.assertIn(r"Local\LanDrop.Desktop.Running.v1", script)
        self.assertIn(r"Local\LanDrop.Desktop.Running.v1", (WINDOWS / "desktop_launcher.py").read_text(encoding="utf-8"))

    def test_resource_and_license_inputs(self):
        for path in [ROOT / "LICENSE", ROOT / build.ICON, WINDOWS / "installed.txt", WINDOWS / "README.txt",
                     *(ROOT / "landrop" / "static" / name for name in build.STATIC)]:
            self.assertGreater(path.stat().st_size, 0)
        files = [self.app / name for name in ("LanDrop.exe", "LanDrop-CLI.exe", "README.txt", "LICENSE")]
        payload = release.installer_list(self.app, files)
        self.assertIn("LanDrop.exe", payload)
        self.assertIn("LICENSE", payload)
        self.assertNotIn("LanDrop-CLI.exe", payload)
        self.assertNotIn("README.txt", payload)

    def test_no_personal_or_development_files(self):
        for index, file in enumerate(("config/settings.json", "AGENTS.md", "TASK.md", "shared.part",
                                      ".git/config", "tests/test.py", "landrop_shared/a", "_internal/token.txt",
                                      "_internal/landrop/static/settings.json", "验收输出.txt")):
            folder = self.root / str(index)
            path = folder / file
            path.parent.mkdir(parents=True)
            path.touch()
            with self.subTest(file=file), self.assertRaisesRegex(ValueError, "Unexpected release"):
                build.release_files(folder)

    def test_sha256_manifest(self):
        expected = ""
        for name in release.names(__version__):
            data = name.encode() * 4096
            (self.root / name).write_bytes(data)
            expected += f"{hashlib.sha256(data).hexdigest()}  {name}\n"
        with patch("builtins.print"):
            self.assertEqual(release.sums(self.root, __version__), expected)
            (self.root / release.names(__version__)[0]).write_bytes(b"replaced")
            self.assertNotEqual(release.sums(self.root, __version__), expected)
