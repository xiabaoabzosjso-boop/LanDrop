import filecmp
import importlib.util
import io
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from landrop import __main__ as cli, __version__, server


ROOT = Path(__file__).resolve().parents[1]
WINDOWS = ROOT / "packaging" / "windows"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, WINDOWS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestPortableCli(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.portable = Path(folder.name) / "中文 便携版"
        self.portable.mkdir()

    def test_launcher_forwards_arguments_and_exit_code(self):
        argv = [
            "--host", "127.0.0.1", "--port", "0", "--dir", "资料 区",
            "--token", "temporary", "--ip", "192.168.1.2",
            "--read-only", "--no-qr", "--no-open",
        ]
        launcher = load_script("launcher")
        with (
            patch.object(sys, "executable", str(self.portable / "LanDrop.exe")),
            patch.object(sys, "argv", ["LanDrop.exe", *argv]),
            patch.object(launcher, "main", return_value=7) as main,
        ):
            self.assertEqual(launcher.launch(), 7)
        main.assert_called_once_with(argv, portable_dir=self.portable.resolve())

    def test_source_defaults_are_unchanged(self):
        parser = cli.build_parser()
        config = cli.resolve_runtime_config(parser, parser.parse_args([]), {})
        self.assertEqual(config["shared_dir"], "./landrop_shared")
        self.assertFalse(config["open"])

    def test_portable_defaults_and_precedence(self):
        parser = cli.build_parser(portable_dir=self.portable)
        defaults = cli.resolve_runtime_config(parser, parser.parse_args([]), {"LANDROP_DIR": " "})
        self.assertEqual(Path(defaults["shared_dir"]), self.portable / "landrop_shared")
        self.assertTrue(defaults["open"])
        self.assertIsNone(defaults["token"])
        self.assertTrue(defaults["auto_port_fallback"])
        env = {"LANDROP_DIR": "环境 目录", "LANDROP_READ_ONLY": "yes", "LANDROP_PORT": "9000"}
        configured = cli.resolve_runtime_config(parser, parser.parse_args(["--no-open"]), env)
        self.assertEqual(configured["shared_dir"], "环境 目录")
        self.assertTrue(configured["read_only"])
        self.assertFalse(configured["open"])
        args = parser.parse_args(["--dir", "指定 目录", "--no-read-only", "--port", "0"])
        explicit = cli.resolve_runtime_config(parser, args, env)
        self.assertEqual(explicit["shared_dir"], "指定 目录")
        self.assertFalse(explicit["read_only"])
        self.assertEqual(explicit["port"], 0)
        self.assertFalse(explicit["auto_port_fallback"])

    def test_unwritable_directory_stops_before_binding_and_suggests_dir(self):
        with (
            patch.dict(os.environ, {"LANDROP_DIR": "", "LANDROP_READ_ONLY": ""}),
            patch("tempfile.TemporaryFile", side_effect=PermissionError("denied")),
            patch.object(cli, "create_server") as create,
            patch("sys.stderr", new_callable=io.StringIO) as errors,
        ):
            self.assertEqual(cli.main([], portable_dir=self.portable), 1)
        create.assert_not_called()
        self.assertIn(str(self.portable / "landrop_shared"), errors.getvalue())
        self.assertIn("--dir", errors.getvalue())
        self.assertEqual(list((self.portable / "landrop_shared").iterdir()), [])

    def test_existing_file_is_not_replaced(self):
        file = self.portable / "landrop_shared"
        file.write_text("保留", encoding="utf-8")
        with (
            patch.dict(os.environ, {"LANDROP_DIR": ""}),
            patch("sys.stderr", new_callable=io.StringIO) as errors,
        ):
            self.assertEqual(cli.main([], portable_dir=self.portable), 1)
        self.assertIn("--dir", errors.getvalue())
        self.assertEqual(file.read_text(encoding="utf-8"), "保留")

    def test_browser_and_shutdown(self):
        for flags in ([], ["--no-open"]):
            with self.subTest(flags=flags):
                ready = threading.Event()
                opened = threading.Event()
                servers = []
                results = []
                original = cli.create_server

                def create(**kwargs):
                    srv = original(**kwargs, quiet=True)
                    servers.append(srv)
                    ready.set()
                    return srv

                def run():
                    argv = ["--host", "127.0.0.1", "--port", "0", "--no-qr", *flags]
                    results.append(cli.main(argv, portable_dir=self.portable))

                with (
                    patch.dict(os.environ, {"LANDROP_DIR": "", "LANDROP_TOKEN": "", "LANDROP_IP": ""}),
                    patch.object(cli, "create_server", side_effect=create),
                    patch("webbrowser.open", side_effect=lambda url: opened.set()) as browser,
                    patch("sys.stdout", new_callable=io.StringIO),
                ):
                    thread = threading.Thread(target=run, daemon=True)
                    thread.start()
                    try:
                        self.assertTrue(ready.wait(5))
                        if flags:
                            self.assertFalse(opened.wait(0.5))
                            browser.assert_not_called()
                        else:
                            self.assertTrue(opened.wait(5))
                            browser.assert_called_once_with(servers[0].get_access_url())
                    finally:
                        if servers:
                            servers[0].shutdown()
                        thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(results, [0])
                self.assertEqual(servers[0].fileno(), -1)
                self.assertEqual(servers[0].shared_dir, (self.portable / "landrop_shared").resolve())
                self.assertEqual(list(servers[0].shared_dir.iterdir()), [])

    def test_source_and_bundled_static_files_follow_module_location(self):
        source = ROOT / "landrop"
        bundled = self.portable / "_internal" / "landrop"
        shutil.copytree(source / "static", bundled / "static")
        for package in (source, bundled):
            with (
                self.subTest(package=package),
                patch.object(server, "__file__", str(package / "server.py")),
                server.create_server("127.0.0.1", 0, self.portable / "共享") as srv,
            ):
                self.assertEqual(srv.static_dir, (package / "static").resolve())
                for name in ("index.html", "style.css", "app.js"):
                    self.assertTrue(filecmp.cmp(source / "static" / name, srv.static_dir / name, shallow=False))

    def test_build_reads_version_from_project(self):
        build = load_script("build")
        self.assertEqual(build.read_version(ROOT), __version__)
        package = self.portable / "landrop"
        package.mkdir()
        (package / "__init__.py").write_text('__version__ = "2.10.4"\n', encoding="utf-8")
        self.assertEqual(build.read_version(self.portable), "2.10.4")

    def test_build_rejects_source_and_shared_paths(self):
        build = load_script("build")
        for target in (ROOT, ROOT / "landrop", self.portable / "landrop_shared", self.portable):
            argv = ["build.py", "--work-dir", str(self.portable), "--output-dir", str(target)]
            with (
                self.subTest(target=target),
                patch.object(sys, "argv", argv),
                patch("sys.stderr", new_callable=io.StringIO),
                self.assertRaises(SystemExit) as error,
            ):
                build.locations()
            self.assertEqual(error.exception.code, 2)

    def test_rebuild_never_replaces_existing_output(self):
        build = load_script("build")
        work = self.portable / "中间 目录"
        work.mkdir()
        for name in (build.BUNDLE, "release.zip"):
            output = self.portable / name
            output.mkdir()
            existing = output / name
            if name == build.BUNDLE:
                existing = existing / "landrop_shared" / "保留.txt"
                existing.parent.mkdir(parents=True)
            existing.write_text("原有内容", encoding="utf-8")
            with (
                self.subTest(name=name),
                patch.object(build, "locations", return_value=(work, output, __version__, "release.zip")),
                patch.object(build, "check_environment"),
                patch("subprocess.run") as run,
                self.assertRaises(FileExistsError),
            ):
                build.build()
            run.assert_not_called()
            self.assertEqual(existing.read_text(encoding="utf-8"), "原有内容")
            self.assertEqual(list(work.iterdir()), [])

    def test_release_rejects_developer_and_shared_files(self):
        build = load_script("build")
        for i, name in enumerate(("TASK.md", "验收输出.txt", "landrop_shared/private.txt", "_internal/.env")):
            folder = self.portable / str(i)
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("private", encoding="utf-8")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Unexpected release"):
                build.release_files(folder.resolve())
