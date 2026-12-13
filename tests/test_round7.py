"""Round 7 automated tests for 507 disk guard, rename, save clipboard as .md, and --open."""

from __future__ import annotations

from collections import namedtuple
import http.client
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.parse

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
FakeDiskUsage = namedtuple("FakeDiskUsage", ["total", "used", "free"])


class TestRound7FileStoreUnit(unittest.TestCase):
    """Unit tests for FileStore.get_stats, rename_file, and save_text."""

    def test_get_stats_excludes_part_and_subdirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = FileStore(root)
            (root / "subdir").mkdir()
            (root / ".temp.part").write_bytes(b"123456")
            (root / "a.txt").write_bytes(b"abc")
            (root / "b.md").write_bytes(b"12345")

            stats = store.get_stats()
            self.assertEqual(stats["file_count"], 2)
            self.assertEqual(stats["total_bytes"], 8)
            self.assertIsInstance(stats["disk_free_bytes"], int)
            self.assertGreaterEqual(stats["disk_free_bytes"], 0)

    def test_rename_file_and_save_text_safety_invariants(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = FileStore(tmpdir)
            created = store.save_text("笔记.md", "# 标题\n正文内容\n")
            self.assertEqual(created["name"], "笔记.md")
            self.assertEqual((Path(tmpdir) / "笔记.md").read_text(encoding="utf-8"), "# 标题\n正文内容\n")

            same = store.rename_file("笔记.md", "笔记.md")
            self.assertEqual(same["name"], "笔记.md")
            self.assertFalse((Path(tmpdir) / "笔记 (1).md").exists())

            (Path(tmpdir) / "目标.md").write_text("existing", encoding="utf-8")
            renamed = store.rename_file("笔记.md", "目标.md")
            self.assertEqual(renamed["name"], "目标 (1).md")
            self.assertEqual((Path(tmpdir) / "目标.md").read_text(encoding="utf-8"), "existing")
            self.assertEqual((Path(tmpdir) / "目标 (1).md").read_text(encoding="utf-8"), "# 标题\n正文内容\n")

            for bad_name in ("", "   ", ".", "..", "../x.md", r"..\x.md", "sub/x.md", "a.part", "a.part?"):
                with self.assertRaises((InvalidFilenameError, PathSecurityError)):
                    store.rename_file("目标 (1).md", bad_name)
                with self.assertRaises((InvalidFilenameError, PathSecurityError)):
                    store.save_text(bad_name, "content")

            with self.assertRaises(FileNotFoundError):
                store.rename_file("missing.md", "other.md")


class TestRound7Server(unittest.TestCase):
    """Integration tests for PATCH rename, clipboard save as .md, 507 guard, and stats."""

    def setUp(self) -> None:
        self._outer_tmpdir = tempfile.TemporaryDirectory()
        self.shared_dir = Path(self._outer_tmpdir.name) / "shared"
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        self.token = "round7-secret+token/777="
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

    @staticmethod
    def _read_sse_event(
        resp: http.client.HTTPResponse,
        timeout: float = 2.0,
    ) -> tuple[str | None, str | None, str | None]:
        deadline = time.monotonic() + timeout
        event_name: str | None = None
        data_lines: list[str] = []
        comment_line: str | None = None
        while time.monotonic() < deadline:
            raw_line = resp.readline()
            if not raw_line:
                return None, None, None
            line = raw_line.decode("utf-8").rstrip("\r\n")
            if line == "":
                if event_name is not None or data_lines:
                    return event_name, "\n".join(data_lines), None
                if comment_line is not None:
                    return None, None, comment_line
                continue
            if line.startswith(":"):
                comment_line = line
                continue
            if line.startswith("event:"):
                event_name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].strip())
        raise TimeoutError("Timed out waiting for SSE event")

    def test_version_0_4_0_and_info_storage_stats(self) -> None:
        version_tuple = tuple(int(part) for part in __version__.split("."))
        self.assertGreaterEqual(version_tuple, (0, 4, 0))
        st, _, raw = self._http_request(
            "GET",
            "/api/info",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st, 200)
        info = json.loads(raw.decode("utf-8"))
        self.assertEqual(info["version"], __version__)
        storage = info["storage"]
        self.assertEqual(storage["file_count"], 0)
        self.assertEqual(storage["total_bytes"], 0)
        self.assertIsInstance(storage["disk_free_bytes"], int)
        self.assertGreaterEqual(storage["disk_free_bytes"], 0)

        up_st, _, _ = self._upload_file("alpha.bin", b"0123456789")
        self.assertEqual(up_st, 201)
        st2, _, raw2 = self._http_request(
            "GET",
            "/api/info",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st2, 200)
        storage2 = json.loads(raw2.decode("utf-8"))["storage"]
        self.assertEqual(storage2["file_count"], 1)
        self.assertEqual(storage2["total_bytes"], 10)

    def test_patch_rename_auth_chinese_dedup_traversal_missing_and_sse(self) -> None:
        sample_payload = "# 初始笔记\n测试内容 123\n".encode("utf-8")
        up_st, _, _ = self._upload_file("笔记.md", sample_payload)
        self.assertEqual(up_st, 201)

        rename_body = json.dumps({"new_name": "最终版笔记.md"}).encode("utf-8")
        encoded_old = urllib.parse.quote("笔记.md", safe="")

        # 401 checks
        st_no, _, _ = self._http_request(
            "PATCH",
            f"/api/files/{encoded_old}",
            body=rename_body,
            headers={"Content-Type": "application/json", "Content-Length": str(len(rename_body))},
        )
        self.assertEqual(st_no, 401)
        st_bad, _, _ = self._http_request(
            "PATCH",
            f"/api/files/{encoded_old}",
            body=rename_body,
            headers={
                "X-LanDrop-Token": "wrong",
                "Content-Type": "application/json",
                "Content-Length": str(len(rename_body)),
            },
        )
        self.assertEqual(st_bad, 401)

        # Open SSE stream and rename Chinese filename -> Chinese filename
        encoded_token = urllib.parse.quote(self.token, safe="")
        sse_conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            sse_conn.request("GET", f"/api/events?token={encoded_token}")
            sse_resp = sse_conn.getresponse()
            self.assertEqual(sse_resp.status, 200)
            self._read_sse_event(sse_resp)  # : connected
            self._read_sse_event(sse_resp)  # event: connected

            st_ok, _, raw_ok = self._http_request(
                "PATCH",
                f"/api/files/{encoded_old}",
                body=rename_body,
                headers={
                    "X-LanDrop-Token": self.token,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(rename_body)),
                },
            )
            self.assertEqual(st_ok, 200)
            meta_ok = json.loads(raw_ok.decode("utf-8"))
            self.assertEqual(meta_ok["name"], "最终版笔记.md")
            self.assertEqual(meta_ok["size"], len(sample_payload))

            ev_name, ev_data, _ = self._read_sse_event(sse_resp)
            self.assertEqual(ev_name, "update")
            self.assertEqual(json.loads(ev_data or "{}")["kind"], "files")
        finally:
            sse_conn.close()

        # Old file is gone, new file has intact content
        st_old_get, _, _ = self._http_request(
            "GET",
            f"/api/files/{encoded_old}",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_old_get, 404)

        encoded_new = urllib.parse.quote("最终版笔记.md", safe="")
        st_new_get, _, new_bytes = self._http_request(
            "GET",
            f"/api/files/{encoded_new}",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_new_get, 200)
        self.assertEqual(new_bytes, sample_payload)

        # Target collision auto-numbers without overwriting existing file
        existing_bytes = b"must-not-be-overwritten"
        up_exist, _, _ = self._upload_file("已存在.md", existing_bytes)
        self.assertEqual(up_exist, 201)
        collision_body = json.dumps({"new_name": "已存在.md"}).encode("utf-8")
        st_col, _, raw_col = self._http_request(
            "PATCH",
            f"/api/files/{encoded_new}",
            body=collision_body,
            headers={
                "X-LanDrop-Token": self.token,
                "Content-Type": "application/json",
                "Content-Length": str(len(collision_body)),
            },
        )
        self.assertEqual(st_col, 200)
        col_meta = json.loads(raw_col.decode("utf-8"))
        self.assertEqual(col_meta["name"], "已存在 (1).md")
        self.assertEqual((self.shared_dir / "已存在.md").read_bytes(), existing_bytes)
        self.assertEqual((self.shared_dir / "已存在 (1).md").read_bytes(), sample_payload)

        # Path traversal on old_name or new_name -> 400 / 403
        for evil_old in ("../server.py", "%2e%2e/server.py", r"..\server.py", "hidden.part"):
            body_valid = json.dumps({"new_name": "safe.txt"}).encode("utf-8")
            st_evil_old, _, _ = self._http_request(
                "PATCH",
                f"/api/files/{evil_old}",
                body=body_valid,
                headers={
                    "X-LanDrop-Token": self.token,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body_valid)),
                },
            )
            self.assertIn(st_evil_old, (400, 403), f"Expected 400/403 for old_name={evil_old!r}")

        encoded_target = urllib.parse.quote("已存在 (1).md", safe="")
        for evil_new in ("../escape.md", r"..\escape.md", "sub/escape.md", ".", "..", "", "evil.part"):
            body_evil = json.dumps({"new_name": evil_new}).encode("utf-8")
            st_evil_new, _, _ = self._http_request(
                "PATCH",
                f"/api/files/{encoded_target}",
                body=body_evil,
                headers={
                    "X-LanDrop-Token": self.token,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body_evil)),
                },
            )
            self.assertIn(st_evil_new, (400, 403), f"Expected 400/403 for new_name={evil_new!r}")

        # Missing source file -> 404
        missing_body = json.dumps({"new_name": "another.md"}).encode("utf-8")
        st_404, _, _ = self._http_request(
            "PATCH",
            "/api/files/does-not-exist.md",
            body=missing_body,
            headers={
                "X-LanDrop-Token": self.token,
                "Content-Type": "application/json",
                "Content-Length": str(len(missing_body)),
            },
        )
        self.assertEqual(st_404, 404)

    def test_clipboard_save_as_markdown_auth_utf8_custom_name_and_404(self) -> None:
        md_text = (
            "# LanDrop 周报\n\n"
            "- 支持 **中文与 Markdown**\n"
            "- 代码片段：`print('你好')`\n\n"
            "```python\nvalue = 42\n```\n"
        )
        post_body = json.dumps({"text": md_text}, ensure_ascii=False).encode("utf-8")
        st_clip, _, raw_clip = self._http_request(
            "POST",
            "/api/clipboard",
            body=post_body,
            headers={
                "X-LanDrop-Token": self.token,
                "Content-Type": "application/json",
                "Content-Length": str(len(post_body)),
            },
        )
        self.assertEqual(st_clip, 201)
        clip_id = json.loads(raw_clip.decode("utf-8"))["id"]

        # 401 without token and with wrong token
        st_no, _, _ = self._http_request("POST", f"/api/clipboard/{clip_id}/save")
        self.assertEqual(st_no, 401)
        st_bad, _, _ = self._http_request(
            "POST",
            f"/api/clipboard/{clip_id}/save",
            headers={"X-LanDrop-Token": "wrong"},
        )
        self.assertEqual(st_bad, 401)

        # Save with default generated filename + verify SSE & UTF-8 content
        encoded_token = urllib.parse.quote(self.token, safe="")
        sse_conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            sse_conn.request("GET", f"/api/events?token={encoded_token}")
            sse_resp = sse_conn.getresponse()
            self.assertEqual(sse_resp.status, 200)
            self._read_sse_event(sse_resp)
            self._read_sse_event(sse_resp)

            st_save, _, raw_save = self._http_request(
                "POST",
                f"/api/clipboard/{clip_id}/save",
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertEqual(st_save, 201)
            saved_meta = json.loads(raw_save.decode("utf-8"))
            saved_name = str(saved_meta["name"])
            self.assertRegex(saved_name, r"^clip-\d{8}-\d{6}(?: \(\d+\))?\.md$")

            ev_name, ev_data, _ = self._read_sse_event(sse_resp)
            self.assertEqual(ev_name, "update")
            self.assertEqual(json.loads(ev_data or "{}")["kind"], "files")
        finally:
            sse_conn.close()

        st_dl, _, dl_bytes = self._http_request(
            "GET",
            f"/api/files/{urllib.parse.quote(saved_name, safe='')}",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_dl, 200)
        self.assertEqual(dl_bytes.decode("utf-8"), md_text)

        # Custom filename & collision auto-numbering
        custom_body = json.dumps({"filename": "会议纪要.md"}, ensure_ascii=False).encode("utf-8")
        for expected_name in ("会议纪要.md", "会议纪要 (1).md"):
            st_c, _, raw_c = self._http_request(
                "POST",
                f"/api/clipboard/{clip_id}/save",
                body=custom_body,
                headers={
                    "X-LanDrop-Token": self.token,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(custom_body)),
                },
            )
            self.assertEqual(st_c, 201)
            self.assertEqual(json.loads(raw_c.decode("utf-8"))["name"], expected_name)
            self.assertEqual((self.shared_dir / expected_name).read_text(encoding="utf-8"), md_text)

        # Invalid JSON -> 400
        bad_json = b"{broken"
        st_bad_json, _, _ = self._http_request(
            "POST",
            f"/api/clipboard/{clip_id}/save",
            body=bad_json,
            headers={
                "X-LanDrop-Token": self.token,
                "Content-Type": "application/json",
                "Content-Length": str(len(bad_json)),
            },
        )
        self.assertEqual(st_bad_json, 400)

        # Invalid filename -> 400/403
        evil_json = json.dumps({"filename": "../evil.md"}).encode("utf-8")
        st_evil_fn, _, _ = self._http_request(
            "POST",
            f"/api/clipboard/{clip_id}/save",
            body=evil_json,
            headers={
                "X-LanDrop-Token": self.token,
                "Content-Type": "application/json",
                "Content-Length": str(len(evil_json)),
            },
        )
        self.assertIn(st_evil_fn, (400, 403))

        # Nonexistent clipboard ID -> 404
        st_missing, _, _ = self._http_request(
            "POST",
            "/api/clipboard/nonexistent-id/save",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(st_missing, 404)

    def test_upload_507_insufficient_storage_leaves_no_part_or_files(self) -> None:
        big_payload = b"X" * 4096
        with patch("shutil.disk_usage", return_value=FakeDiskUsage(100_000, 98_976, 1024)):
            st_507, _, raw_507 = self._upload_file("too-big.bin", big_payload)
            self.assertEqual(st_507, 507)
            self.assertEqual(json.loads(raw_507.decode("utf-8")), {"error": "insufficient storage"})
            self.assertEqual(list(self.shared_dir.iterdir()), [])

            # Boundary: exact free bytes (1024) succeeds
            ok_payload = b"Y" * 1024
            st_201, _, raw_201 = self._upload_file("fits-exact.bin", ok_payload)
            self.assertEqual(st_201, 201)
            self.assertEqual(json.loads(raw_201.decode("utf-8"))["name"], "fits-exact.bin")


class TestRound7CliPackagingAndAssets(unittest.TestCase):
    """Verify CLI --open, start.bat, pyproject.toml, and Round 7 frontend assets."""

    def test_cli_help_includes_open_and_parser_defaults(self) -> None:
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
        self.assertIn("--open", proc.stdout)

        parser = build_parser()
        self.assertFalse(parser.parse_args([]).open)
        self.assertTrue(parser.parse_args(["--open"]).open)
        self.assertFalse(parser.parse_args(["--open", "--no-open"]).open)

    def test_cli_open_flag_invokes_webbrowser_open_without_real_browser(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            opened_urls: list[str] = []
            opened_event = threading.Event()
            created_servers: list[LanDropServer] = []
            orig_create_server = landrop_main.create_server

            def fake_open(url: str) -> bool:
                opened_urls.append(url)
                opened_event.set()
                return True

            def spy_create_server(**kwargs: object) -> LanDropServer:
                srv = orig_create_server(**kwargs, quiet=True)
                created_servers.append(srv)
                return srv

            stdout_buf = io.StringIO()
            with (
                patch.object(landrop_main.webbrowser, "open", side_effect=fake_open),
                patch.object(landrop_main, "create_server", side_effect=spy_create_server),
                patch("sys.stdout", stdout_buf),
            ):
                exit_codes: list[int] = []

                def run_cli() -> None:
                    exit_codes.append(
                        cli_main(["--host", "127.0.0.1", "--port", "0", "--dir", tmpdir, "--no-qr", "--open"])
                    )

                cli_thread = threading.Thread(target=run_cli, daemon=True)
                cli_thread.start()
                try:
                    self.assertTrue(opened_event.wait(timeout=3.0), "webbrowser.open was not triggered")
                finally:
                    if created_servers:
                        created_servers[0].shutdown()
                    cli_thread.join(timeout=5.0)
                    self.assertFalse(cli_thread.is_alive())

                self.assertEqual(exit_codes, [0])
                self.assertEqual(len(opened_urls), 1)
                self.assertRegex(opened_urls[0], r"^http://127\.0\.0\.1:\d+/\?token=.+$")

    def test_start_bat_and_pyproject_toml_and_round7_assets(self) -> None:
        start_bat = (PROJECT_ROOT / "start.bat").read_text(encoding="utf-8")
        self.assertIn("--open %*", start_bat)

        pyproject_path = PROJECT_ROOT / "pyproject.toml"
        self.assertTrue(pyproject_path.is_file(), "pyproject.toml must exist at project root")
        pyproject = pyproject_path.read_text(encoding="utf-8")
        self.assertIn('name = "landrop"', pyproject)
        version_match = re.search(r'^version\s*=\s*"(\d+\.\d+\.\d+)"', pyproject, re.MULTILINE)
        self.assertIsNotNone(version_match, "pyproject.toml must declare a valid semver version")
        pyproject_tuple = tuple(int(part) for part in version_match.group(1).split("."))
        self.assertGreaterEqual(pyproject_tuple, (0, 4, 0))
        self.assertEqual(version_match.group(1), __version__)
        self.assertIn('requires-python = ">=3.10"', pyproject)
        self.assertIn("dependencies = []", pyproject)
        self.assertIn("setuptools.build_meta", pyproject)
        self.assertIn('landrop = "landrop.__main__:main"', pyproject)

        static_dir = PROJECT_ROOT / "landrop" / "static"
        index_html = (static_dir / "index.html").read_text(encoding="utf-8")
        style_css = (static_dir / "style.css").read_text(encoding="utf-8")
        app_js = (static_dir / "app.js").read_text(encoding="utf-8")

        for element_id in ("storage-stats", "rename-modal", "rename-form", "rename-input"):
            self.assertIn(element_id, index_html)
            self.assertIn(element_id, app_js)

        self.assertIn("存为 .md", app_js)
        self.assertIn("重命名", app_js)
        self.assertIn("PATCH", app_js)
        self.assertIn("/save", app_js)
        self.assertIn("507", app_js)

        for asset_text in (index_html, style_css, app_js):
            lowered = asset_text.lower()
            self.assertNotIn("http://", lowered)
            self.assertNotIn("https://", lowered)
        self.assertNotIn("innerHTML", app_js)
        self.assertNotIn("javascript:", app_js.lower())


if __name__ == "__main__":
    unittest.main()
