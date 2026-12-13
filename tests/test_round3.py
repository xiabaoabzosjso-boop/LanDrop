"""Round 3 automated verification tests for QR code, SSE live sync, and start.bat."""

from __future__ import annotations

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
import urllib.parse
import xml.etree.ElementTree as ET

from landrop.__main__ import _should_use_ascii_qr, build_parser
from landrop.network import build_access_url
from landrop.qrcode_gen import (
    _ALIGNMENT_COORDS,
    _REMAINDER_BITS,
    _VERSION_SPECS,
    compute_format_bits,
    compute_version_bits,
    encode_qr_blocks,
    encode_qr_matrix,
    render_svg,
    render_terminal_qr,
    rs_compute_syndromes,
)
from landrop.server import LanDropServer


def _mask_predicate(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask_id == 5:
        return (r * c) % 2 + (r * c) % 3 == 0
    if mask_id == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    if mask_id == 7:
        return ((r + c) % 2 + (r * c) % 3) % 2 == 0
    raise AssertionError(f"Unexpected mask_id: {mask_id}")


def _decode_qr_matrix_and_verify(
    matrix: list[list[bool]],
) -> tuple[int, str, int, list[list[int]], str]:
    """Independently verify QR structure, extract codewords, check RS syndromes, and decode."""
    size = len(matrix)
    if (size - 21) % 4 != 0:
        raise AssertionError(f"Invalid QR dimension: {size}")
    version = (size - 21) // 4 + 1
    if not (1 <= version <= 10):
        raise AssertionError(f"Unexpected version: {version}")
    if any(len(row) != size for row in matrix):
        raise AssertionError("Matrix is not square")

    reserved = [[False] * size for _ in range(size)]

    # 1. Verify 3 Finder Patterns + 1-module white separators
    for top_r, left_c in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                rr = top_r + dr
                cc = left_c + dc
                if not (0 <= rr < size and 0 <= cc < size):
                    continue
                reserved[rr][cc] = True
                if dr in (-1, 7) or dc in (-1, 7):
                    expected = False
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    expected = True
                else:
                    expected = False
                if matrix[rr][cc] is not expected:
                    raise AssertionError(f"Finder/separator mismatch at ({rr}, {cc})")

    # 2. Verify Timing Patterns
    for idx in range(8, size - 8):
        expected = idx % 2 == 0
        reserved[6][idx] = True
        reserved[idx][6] = True
        if matrix[6][idx] is not expected:
            raise AssertionError(f"Horizontal timing mismatch at (6, {idx})")
        if matrix[idx][6] is not expected:
            raise AssertionError(f"Vertical timing mismatch at ({idx}, 6)")

    # 3. Verify Alignment Patterns (Version >= 2)
    coords = _ALIGNMENT_COORDS[version]
    for cr in coords:
        for cc in coords:
            if (
                (cr <= 8 and cc <= 8)
                or (cr <= 8 and cc >= size - 9)
                or (cr >= size - 9 and cc <= 8)
            ):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    rr, cc2 = cr + dr, cc + dc
                    reserved[rr][cc2] = True
                    expected = max(abs(dr), abs(dc)) in (0, 2)
                    if matrix[rr][cc2] is not expected:
                        raise AssertionError(f"Alignment mismatch at ({rr}, {cc2})")

    # 4. Verify Dark Module
    reserved[size - 8][8] = True
    if matrix[size - 8][8] is not True:
        raise AssertionError("Dark module is not True")

    # 5. Verify Version Info (Version >= 7)
    if version >= 7:
        expected_ver = compute_version_bits(version)
        for bit_idx in range(18):
            expected_bit = bool((expected_ver >> bit_idx) & 1)
            a = size - 11 + (bit_idx % 3)
            b = bit_idx // 3
            reserved[a][b] = True
            reserved[b][a] = True
            if matrix[a][b] is not expected_bit or matrix[b][a] is not expected_bit:
                raise AssertionError(f"Version info mismatch at bit {bit_idx}")

    # 6. Read & validate Format Info (both copies)
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
    for i in range(7):
        reserved[size - 1 - i][8] = True

    tl_coords = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    split_coords = [
        (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
        (size - 5, 8), (size - 6, 8), (size - 7, 8),
        (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
        (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
    ]
    fmt1 = 0
    for r, c in tl_coords:
        fmt1 = (fmt1 << 1) | int(matrix[r][c])
    fmt2 = 0
    for r, c in split_coords:
        fmt2 = (fmt2 << 1) | int(matrix[r][c])
    if fmt1 != fmt2:
        raise AssertionError(f"Format info copies differ: {fmt1:#06x} vs {fmt2:#06x}")

    unmasked_fmt = fmt1 ^ 0x5412
    ec_indicator = (unmasked_fmt >> 13) & 0b11
    mask_id = (unmasked_fmt >> 10) & 0b111
    ec_level = {0b01: "L", 0b00: "M"}[ec_indicator]
    if fmt1 != compute_format_bits(ec_level, mask_id):
        raise AssertionError("Format BCH check failed")

    # 7. Extract bits in serpentine order and unmask
    raw_bits: list[int] = []
    col = size - 1
    going_up = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if going_up else range(size)
        for r in rows:
            for dc in (0, 1):
                c = col - dc
                if not reserved[r][c]:
                    val = matrix[r][c]
                    if _mask_predicate(mask_id, r, c):
                        val = not val
                    raw_bits.append(int(val))
        col -= 2
        going_up = not going_up

    spec = _VERSION_SPECS[ec_level][version - 1]
    expected_rem = _REMAINDER_BITS[version]
    total_cw = spec.total_data_codewords + (
        (spec.group1_blocks + spec.group2_blocks) * spec.ec_codewords_per_block
    )
    if len(raw_bits) != total_cw * 8 + expected_rem:
        raise AssertionError(
            f"Bit length mismatch: got {len(raw_bits)}, expected {total_cw * 8 + expected_rem}"
        )

    codewords = []
    for idx in range(0, total_cw * 8, 8):
        byte_val = 0
        for b in raw_bits[idx: idx + 8]:
            byte_val = (byte_val << 1) | b
        codewords.append(byte_val)

    # 8. De-interleave blocks and verify GF(256) RS syndromes == 0
    block_data_lens = (
        [spec.group1_data_codewords] * spec.group1_blocks
        + [spec.group2_data_codewords] * spec.group2_blocks
    )
    data_blocks: list[list[int]] = [[] for _ in block_data_lens]
    pos = 0
    for col_idx in range(max(block_data_lens)):
        for blk_idx, blk_len in enumerate(block_data_lens):
            if col_idx < blk_len:
                data_blocks[blk_idx].append(codewords[pos])
                pos += 1

    ec_blocks: list[list[int]] = [[] for _ in block_data_lens]
    for _ in range(spec.ec_codewords_per_block):
        for blk_idx in range(len(block_data_lens)):
            ec_blocks[blk_idx].append(codewords[pos])
            pos += 1

    full_blocks = [d + e for d, e in zip(data_blocks, ec_blocks)]
    for blk_idx, full_blk in enumerate(full_blocks):
        syndromes = rs_compute_syndromes(full_blk, spec.ec_codewords_per_block)
        if any(s != 0 for s in syndromes):
            raise AssertionError(f"Non-zero RS syndromes in block {blk_idx}: {syndromes}")

    # 9. Decode Byte mode data back to UTF-8 text
    data_bits: list[int] = []
    for d_blk in data_blocks:
        for cw in d_blk:
            for shift in range(7, -1, -1):
                data_bits.append((cw >> shift) & 1)

    def read_int(offset: int, width: int) -> int:
        val = 0
        for b in data_bits[offset: offset + width]:
            val = (val << 1) | b
        return val

    mode = read_int(0, 4)
    if mode != 0b0100:
        raise AssertionError(f"Expected Byte mode 0100, got {mode:04b}")
    count_bits = 8 if version <= 9 else 16
    byte_count = read_int(4, count_bits)
    cursor = 4 + count_bits
    payload_bytes = bytes(
        read_int(cursor + i * 8, 8) for i in range(byte_count)
    )
    return version, ec_level, mask_id, full_blocks, payload_bytes.decode("utf-8")


class TestQRCodeGenerator(unittest.TestCase):
    """Tests for pure-stdlib ISO/IEC 18004 QR code generation and rendering."""

    def test_matrix_structure_rs_syndromes_and_roundtrip_decode(self) -> None:
        samples = [
            "hi",
            "http://192.168.1.100:8000/?token=abcdefghijkl",
            "http://192.168.100.254:8000/?token=" + ("x" * 85),  # exactly 120 bytes
            "http://10.0.0.5:8000/?token=" + ("z" * 102),        # Version 8 (>=7)
            "http://172.16.1.1:8000/?token=" + ("k" * 165),      # Version 10 (16-bit count)
        ]
        self.assertEqual(len(samples[2].encode("utf-8")), 120)

        for ec_level in ("M", "L"):
            for text in samples:
                with self.subTest(ec_level=ec_level, length=len(text)):
                    matrix = encode_qr_matrix(text, ec_level=ec_level)
                    version, decoded_ec, _mask, blocks, decoded_text = (
                        _decode_qr_matrix_and_verify(matrix)
                    )
                    self.assertEqual(len(matrix), 21 + 4 * (version - 1))
                    self.assertEqual(decoded_ec, ec_level)
                    self.assertEqual(decoded_text, text)

                    spec, direct_blocks = encode_qr_blocks(text, ec_level=ec_level)
                    self.assertEqual(spec.version, version)
                    self.assertEqual(blocks, direct_blocks)
                    for blk in direct_blocks:
                        self.assertEqual(
                            rs_compute_syndromes(blk, spec.ec_codewords_per_block),
                            [0] * spec.ec_codewords_per_block,
                        )

    def test_render_svg_valid_xml_and_attributes(self) -> None:
        url = "http://192.168.1.100:8000/?token=abcdefghijkl"
        svg_text = render_svg(url, border=4, module_size=8)
        root = ET.fromstring(svg_text)
        self.assertTrue(root.tag.endswith("svg"))
        view_box = root.attrib.get("viewBox", "")
        parts = view_box.split()
        self.assertEqual(len(parts), 4)
        self.assertEqual(parts[0:2], ["0", "0"])
        self.assertEqual(parts[2], parts[3])
        self.assertGreater(int(parts[2]), 0)

        matrix = encode_qr_matrix(url)
        expected_px = (len(matrix) + 8) * 8
        self.assertEqual(parts[2], str(expected_px))

        child_tags = [elem.tag.split("}")[-1] for elem in root]
        self.assertIn("rect", child_tags)
        self.assertIn("path", child_tags)

    def test_render_terminal_qr_ascii_and_unicode(self) -> None:
        url = "http://192.168.1.100:8000/?token=abcdefghijkl"

        ascii_qr = render_terminal_qr(url, border=2, ascii_only=True)
        self.assertTrue(all(ord(ch) < 128 for ch in ascii_qr))
        self.assertIn("##", ascii_qr)
        self.assertIn("  ", ascii_qr)
        ascii_lines = ascii_qr.splitlines()
        matrix = encode_qr_matrix(url)
        self.assertEqual(len(ascii_lines), len(matrix) + 4)
        self.assertTrue(all(len(line) == (len(matrix) + 4) * 2 for line in ascii_lines))

        unicode_qr = render_terminal_qr(url, border=2, ascii_only=False)
        allowed_chars = {"▀", "▄", "█", " ", "\n"}
        self.assertTrue(set(unicode_qr) <= allowed_chars)
        self.assertIn("▀", unicode_qr)
        self.assertIn("▄", unicode_qr)
        self.assertIn("█", unicode_qr)
        uni_lines = unicode_qr.splitlines()
        expected_rows = (len(matrix) + 4 + 1) // 2
        self.assertEqual(len(uni_lines), expected_rows)
        self.assertTrue(all(len(line) == len(matrix) + 4 for line in uni_lines))


class TestCliRound3(unittest.TestCase):
    """Verify Round 3 CLI flags and Windows GBK fallback safety."""

    def test_no_qr_cli_flag(self) -> None:
        parser = build_parser()
        self.assertFalse(parser.parse_args([]).no_qr)
        self.assertTrue(parser.parse_args(["--no-qr"]).no_qr)

    def test_gbk_stdout_falls_back_to_ascii_without_unicode_error(self) -> None:
        gbk_buffer = io.BytesIO()
        gbk_stdout = io.TextIOWrapper(gbk_buffer, encoding="gbk", errors="strict")
        utf8_stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="strict")

        with patch("sys.stdout", gbk_stdout):
            self.assertTrue(_should_use_ascii_qr())
            qr_text = render_terminal_qr(
                "http://192.168.1.100:8000/?token=abcdefghijkl",
                ascii_only=_should_use_ascii_qr(),
            )
            print(qr_text, file=gbk_stdout)
            gbk_stdout.flush()
            self.assertTrue(all(b < 128 for b in gbk_buffer.getvalue()))

        with patch("sys.stdout", utf8_stdout):
            self.assertFalse(_should_use_ascii_qr())


class TestRound3Server(unittest.TestCase):
    """Integration tests for /api/qr.svg, /api/info, /api/events SSE, and fast shutdown."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.token = "round3-sse+qr/token=42"
        self.server = LanDropServer(
            ("127.0.0.1", 0),
            shared_dir=self._tmpdir.name,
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
        self._tmpdir.cleanup()

    def _http_request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, resp.read()
        finally:
            conn.close()

    @staticmethod
    def _read_sse_event(
        resp: http.client.HTTPResponse,
        timeout: float = 2.0,
    ) -> tuple[str | None, str | None, str | None]:
        """Read one SSE message block or comment line within *timeout* seconds."""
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

    def test_qr_svg_auth_headers_and_valid_svg_and_info_fields(self) -> None:
        # Unauthenticated / wrong token rejected with 401
        s_none, _, _ = self._http_request("GET", "/api/qr.svg")
        self.assertEqual(s_none, 401)
        s_bad_hdr, _, _ = self._http_request(
            "GET",
            "/api/qr.svg",
            headers={"X-LanDrop-Token": "wrong"},
        )
        self.assertEqual(s_bad_hdr, 401)
        s_bad_q, _, _ = self._http_request("GET", "/api/qr.svg?token=wrong")
        self.assertEqual(s_bad_q, 401)

        # Valid token via header and query
        encoded_token = urllib.parse.quote(self.token, safe="")
        for req_path, req_headers in (
            ("/api/qr.svg", {"X-LanDrop-Token": self.token}),
            (f"/api/qr.svg?token={encoded_token}", {}),
        ):
            status, headers, body = self._http_request("GET", req_path, headers=req_headers)
            self.assertEqual(status, 200)
            self.assertTrue(headers.get("content-type", "").startswith("image/svg+xml"))
            self.assertEqual(headers.get("cache-control"), "no-store")
            root = ET.fromstring(body.decode("utf-8"))
            self.assertTrue(root.tag.endswith("svg"))

        # /api/info includes access_url and sync_version
        info_status, _, info_body = self._http_request(
            "GET",
            "/api/info",
            headers={"X-LanDrop-Token": self.token},
        )
        self.assertEqual(info_status, 200)
        info = json.loads(info_body.decode("utf-8"))
        self.assertEqual(
            info["access_url"],
            build_access_url(info["lan_ip"], info["port"], self.token),
        )
        self.assertIsInstance(info["sync_version"], int)
        self.assertEqual(info["sync_version"], 0)

    def test_sse_events_auth_realtime_updates_and_fast_shutdown(self) -> None:
        # Unauthenticated SSE rejected with 401
        s_none, _, _ = self._http_request("GET", "/api/events")
        self.assertEqual(s_none, 401)
        s_bad, _, _ = self._http_request("GET", "/api/events?token=wrong-token")
        self.assertEqual(s_bad, 401)

        # Connect SSE client
        encoded_token = urllib.parse.quote(self.token, safe="")
        sse_conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            sse_conn.request("GET", f"/api/events?token={encoded_token}")
            sse_resp = sse_conn.getresponse()
            self.assertEqual(sse_resp.status, 200)
            self.assertTrue(
                sse_resp.getheader("Content-Type", "").startswith("text/event-stream")
            )
            self.assertEqual(sse_resp.getheader("Cache-Control"), "no-cache")
            self.assertEqual(sse_resp.getheader("Connection"), "keep-alive")

            # Initial handshake comment + connected event
            evt_name, evt_data, comment = self._read_sse_event(sse_resp, timeout=2.0)
            self.assertIsNone(evt_name)
            self.assertEqual(comment, ": connected")
            evt_name2, evt_data2, _ = self._read_sse_event(sse_resp, timeout=2.0)
            self.assertEqual(evt_name2, "connected")
            self.assertEqual(json.loads(evt_data2 or "{}")["version"], 0)

            # 1) Trigger POST /api/clipboard
            post_clip_body = json.dumps({"text": "sse clipboard sync"}).encode("utf-8")
            st_clip, _, clip_resp = self._http_request(
                "POST",
                "/api/clipboard",
                body=post_clip_body,
                headers={
                    "X-LanDrop-Token": self.token,
                    "Content-Type": "application/json",
                },
            )
            self.assertEqual(st_clip, 201)
            clip_id = json.loads(clip_resp.decode("utf-8"))["id"]

            ev1_name, ev1_data, _ = self._read_sse_event(sse_resp, timeout=2.0)
            self.assertEqual(ev1_name, "update")
            payload1 = json.loads(ev1_data or "{}")
            self.assertEqual(payload1["kind"], "clipboard")
            self.assertEqual(payload1["version"], 1)

            # 2) Trigger POST /api/files
            file_bytes = b"hello sse file sync"
            st_file, _, _ = self._http_request(
                "POST",
                "/api/files",
                body=file_bytes,
                headers={
                    "X-LanDrop-Token": self.token,
                    "X-File-Name": "sse-test.txt",
                    "Content-Length": str(len(file_bytes)),
                },
            )
            self.assertEqual(st_file, 201)

            ev2_name, ev2_data, _ = self._read_sse_event(sse_resp, timeout=2.0)
            self.assertEqual(ev2_name, "update")
            payload2 = json.loads(ev2_data or "{}")
            self.assertEqual(payload2["kind"], "files")
            self.assertEqual(payload2["version"], 2)

            # 3) Trigger DELETE /api/clipboard/{id} and DELETE /api/files/{name}
            st_del_clip, _, _ = self._http_request(
                "DELETE",
                f"/api/clipboard/{clip_id}",
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertEqual(st_del_clip, 200)
            ev3_name, ev3_data, _ = self._read_sse_event(sse_resp, timeout=2.0)
            self.assertEqual(ev3_name, "update")
            self.assertEqual(json.loads(ev3_data or "{}"), {"kind": "clipboard", "version": 3})

            st_del_file, _, _ = self._http_request(
                "DELETE",
                "/api/files/sse-test.txt",
                headers={"X-LanDrop-Token": self.token},
            )
            self.assertEqual(st_del_file, 200)
            ev4_name, ev4_data, _ = self._read_sse_event(sse_resp, timeout=2.0)
            self.assertEqual(ev4_name, "update")
            self.assertEqual(json.loads(ev4_data or "{}"), {"kind": "files", "version": 4})

            # 4) Shut down server WHILE SSE client is still connected and idle -> < 2s
            t0 = time.monotonic()
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0, f"Shutdown hung with active SSE client ({elapsed:.2f}s)")
            self.assertFalse(self.thread.is_alive())

            # Client sees clean EOF after server closes socket
            eof_name, eof_data, eof_comment = self._read_sse_event(sse_resp, timeout=1.0)
            self.assertIsNone(eof_name)
            self.assertIsNone(eof_data)
            self.assertIsNone(eof_comment)
        finally:
            sse_conn.close()

    def test_sse_keepalive_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            srv = LanDropServer(
                ("127.0.0.1", 0),
                shared_dir=tmpdir,
                token="keepalive-token",
                quiet=True,
                sse_keepalive_interval=0.15,
            )
            port = srv.server_address[1]
            t = threading.Thread(
                target=srv.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
            t.start()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                conn.request("GET", "/api/events?token=keepalive-token")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                _, _, comment1 = self._read_sse_event(resp, timeout=1.0)
                self.assertEqual(comment1, ": connected")
                ev_name, _, _ = self._read_sse_event(resp, timeout=1.0)
                self.assertEqual(ev_name, "connected")
                _, _, keepalive = self._read_sse_event(resp, timeout=1.0)
                self.assertEqual(keepalive, ": keepalive")
            finally:
                conn.close()
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2.0)
                self.assertFalse(t.is_alive())


class TestRound3Assets(unittest.TestCase):
    """Verify start.bat and Round 3 frontend static asset constraints."""

    def test_start_bat_exists_and_contains_required_commands(self) -> None:
        root_dir = Path(__file__).resolve().parent.parent
        start_bat = root_dir / "start.bat"
        self.assertTrue(start_bat.is_file(), "start.bat must exist at project root")
        content = start_bat.read_text(encoding="utf-8")
        self.assertIn("chcp 65001", content)
        self.assertIn("landrop", content)

    def test_frontend_has_qr_and_sse_without_cdn_or_innerhtml(self) -> None:
        static_dir = Path(__file__).resolve().parent.parent / "landrop" / "static"
        html = (static_dir / "index.html").read_text(encoding="utf-8")
        css = (static_dir / "style.css").read_text(encoding="utf-8")
        js = (static_dir / "app.js").read_text(encoding="utf-8")

        for text in (html, css, js):
            self.assertNotIn("http://", text.lower())
            self.assertNotIn("https://", text.lower())
        self.assertNotIn("innerHTML", js)
        self.assertIn("EventSource", js)
        self.assertIn("/api/events", js)
        self.assertIn("/api/qr.svg", js)
        self.assertIn("qr-image", html)
        self.assertIn("sync-badge", html)


if __name__ == "__main__":
    unittest.main()
