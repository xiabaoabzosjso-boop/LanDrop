"""HTTP server, routing, and token authentication for LanDrop."""

from __future__ import annotations

from collections import deque
from datetime import datetime
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile

from . import __version__
from .network import build_access_url, list_lan_ips, normalize_ipv4
from .qrcode_gen import render_svg
from .storage import (
    CHUNK_SIZE,
    MAX_CLIPBOARD_BYTES,
    ClipboardSizeError,
    ClipboardStore,
    ClipboardValidationError,
    FileStore,
    IncompleteUploadError,
    InvalidFilenameError,
    PathSecurityError,
    sanitize_filename,
)

MAX_CLIPBOARD_BODY_BYTES = 6 * MAX_CLIPBOARD_BYTES + CHUNK_SIZE
MAX_ZIP_REQUEST_BODY_BYTES = 1024 * 1024
SSE_KEEPALIVE_INTERVAL = 15.0
DEFAULT_AUTH_MAX_FAILURES = 15
DEFAULT_AUTH_WINDOW_SECONDS = 60.0

SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
)
HTML_CSP_VALUE = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)

STATIC_CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

INLINE_IMAGE_MIME_TYPES: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
INLINE_TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".txt", ".json", ".py", ".log", ".csv"}
)


def _build_content_disposition(filename: str, inline: bool = False) -> str:
    """Build an RFC 5987 Content-Disposition header."""
    ascii_chars = [
        ch if 0x20 <= ord(ch) < 0x7F and ch not in '"\\;' else "_"
        for ch in filename
    ]
    ascii_fallback = "".join(ascii_chars).strip() or "download"
    utf8_encoded = urllib.parse.quote(filename, safe="-_.~")
    disposition = "inline" if inline else "attachment"
    return (
        f'{disposition}; filename="{ascii_fallback}"; '
        f"filename*=UTF-8''{utf8_encoded}"
    )


def _resolve_file_response_headers(
    filename: str,
    inline_requested: bool,
) -> tuple[str, str]:
    """Return safe (Content-Type, Content-Disposition) for file download/preview."""
    if inline_requested:
        suffix = Path(filename).suffix.lower()
        if suffix in INLINE_IMAGE_MIME_TYPES:
            return (
                INLINE_IMAGE_MIME_TYPES[suffix],
                _build_content_disposition(filename, inline=True),
            )
        if suffix in INLINE_TEXT_EXTENSIONS:
            return (
                "text/plain; charset=utf-8",
                _build_content_disposition(filename, inline=True),
            )
    return (
        "application/octet-stream",
        _build_content_disposition(filename, inline=False),
    )


def _parse_byte_count(value: str) -> int | None:
    if not value.isascii() or not value.isdigit():
        return None
    digits = value.lstrip("0") or "0"
    return int(digits) if len(digits) <= 20 else None


def _parse_single_byte_range(
    header_value: str,
    file_size: int,
) -> tuple[int, int] | None:
    """Parse a single HTTP byte-range spec; return inclusive (start, end) or None."""
    if file_size <= 0:
        return None
    raw = header_value.strip()
    unit, sep, spec = raw.partition("=")
    if sep != "=" or unit.strip().lower() != "bytes":
        return None
    range_spec = spec.strip()
    if not range_spec or "," in range_spec:
        return None
    parts = range_spec.split("-")
    if len(parts) != 2:
        return None
    start_str, end_str = parts[0].strip(), parts[1].strip()

    if start_str == "" and end_str == "":
        return None
    if start_str == "":
        suffix_len = _parse_byte_count(end_str)
        if not suffix_len:
            return None
        return max(0, file_size - suffix_len), file_size - 1
    start = _parse_byte_count(start_str)
    if start is None or start >= file_size:
        return None
    if end_str == "":
        return start, file_size - 1
    end = _parse_byte_count(end_str)
    if end is None or start > end:
        return None
    return start, min(end, file_size - 1)


class EventBroker:
    """Thread-safe lightweight broadcast bus for SSE live synchronization."""

    def __init__(self, max_history: int = 256) -> None:
        self._cond = threading.Condition()
        self.stop_event = threading.Event()
        self._version: int = 0
        self._events: deque[tuple[int, str]] = deque(maxlen=max_history)

    def snapshot(self) -> int:
        """Return the latest event version."""
        with self._cond:
            return self._version

    def publish(self, kind: str) -> int:
        """Record an update event and wake all waiting SSE subscribers."""
        with self._cond:
            self._version += 1
            current = self._version
            self._events.append((current, kind))
            self._cond.notify_all()
            return current

    def wait_for_updates(
        self,
        since_version: int,
        timeout: float = SSE_KEEPALIVE_INTERVAL,
    ) -> tuple[list[tuple[int, str]], bool]:
        """Wait until events newer than *since_version* arrive, timeout, or stop."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while not self.stop_event.is_set():
                pending = [
                    (ver, kind)
                    for ver, kind in self._events
                    if ver > since_version
                ]
                if pending:
                    return pending, False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return [], False
                self._cond.wait(timeout=remaining)
            return [], True

    def stop(self) -> None:
        """Signal shutdown and wake all blocked SSE threads immediately."""
        self.stop_event.set()
        with self._cond:
            self._cond.notify_all()


class LanDropRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler implementing LanDrop static, clipboard, and file routes."""

    server: LanDropServer

    def log_message(self, format: str, *args: object) -> None:
        if getattr(self.server, "quiet", False) or sys.stderr is None:
            return
        super().log_message(format, *args)

    def log_request(self, code="-", size="-") -> None:
        path = getattr(self, "path", "").partition("?")[0]
        self.log_message('"%s %s %s" %s %s', self.command, path, self.request_version, code, size)

    def send_response_only(self, code: int, message: str | None = None) -> None:
        self._pending_status_code = code
        self._sent_header_keys: set[str] = set()
        self._is_html_response = False
        self._security_headers_applied = False
        super().send_response_only(code, message)

    def send_header(self, keyword: str, value: str) -> None:
        sent_keys = getattr(self, "_sent_header_keys", None)
        if sent_keys is None:
            sent_keys = set()
            self._sent_header_keys = sent_keys
        lower_key = keyword.lower()
        sent_keys.add(lower_key)
        if lower_key == "content-type" and str(value).lstrip().lower().startswith("text/html"):
            self._is_html_response = True
        super().send_header(keyword, value)

    def end_headers(self) -> None:
        if (
            getattr(self, "_pending_status_code", 200) >= 200
            and not getattr(self, "_security_headers_applied", False)
        ):
            self._security_headers_applied = True
            sent_keys = getattr(self, "_sent_header_keys", set())
            for header_name, header_value in SECURITY_HEADERS:
                if header_name.lower() not in sent_keys:
                    self.send_header(header_name, header_value)
            if (
                getattr(self, "_is_html_response", False)
                and "content-security-policy" not in sent_keys
            ):
                self.send_header("Content-Security-Policy", HTML_CSP_VALUE)
        super().end_headers()

    def _parse_request(self) -> tuple[str, dict[str, list[str]]]:
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        return parsed.path, query

    @staticmethod
    def _is_api_path(path: str) -> bool:
        return path == "/api" or path.startswith("/api/")

    def _authenticate(self, query: dict[str, list[str]]) -> bool:
        header_token = self.headers.get("X-LanDrop-Token")
        if header_token is not None:
            provided = header_token
        else:
            token_values = query.get("token")
            if not token_values:
                return False
            provided = token_values[0]
        return secrets.compare_digest(
            provided.encode("utf-8"),
            self.server.token.encode("utf-8"),
        )

    def _require_api_auth(
        self,
        query: dict[str, list[str]],
        *,
        close_on_error: bool = False,
    ) -> bool:
        client_ip = self.client_address[0]
        retry_after = self.server.check_auth_rate_limit(client_ip)
        if retry_after is not None:
            if close_on_error:
                self.close_connection = True
            self._send_json(
                429,
                {"error": "too many failed attempts"},
                extra_headers={"Retry-After": str(retry_after)},
            )
            return False

        if not self._authenticate(query):
            self.server.record_auth_failure(client_ip)
            if close_on_error:
                self.close_connection = True
            self._send_json(401, {"error": "Unauthorized"})
            return False

        self.server.clear_auth_failures(client_ip)
        return True

    def _reject_if_read_only(self, *, close_on_error: bool = False) -> bool:
        if not self.server.read_only:
            return False
        if close_on_error:
            self.close_connection = True
        self._send_json(403, {"error": "read-only mode"})
        return True

    def _send_bytes(
        self,
        status_code: int,
        body: bytes,
        content_type: str,
        cache_control: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if cache_control is not None:
                self.send_header("Cache-Control", cache_control)
            if extra_headers:
                for header_name, header_val in extra_headers.items():
                    self.send_header(header_name, header_val)
            self.end_headers()
            if self.command != "HEAD" and body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _send_json(
        self,
        status_code: int,
        payload: object,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            status_code,
            body,
            "application/json; charset=utf-8",
            cache_control="no-store",
            extra_headers=extra_headers,
        )

    def _parse_content_length(self) -> int | None:
        """Validate a single non-negative integer Content-Length header."""
        length_headers = self.headers.get_all("Content-Length") or []
        if len(length_headers) != 1:
            self.close_connection = True
            self._send_json(400, {"error": "Missing or duplicate Content-Length header"})
            return None

        length = _parse_byte_count(length_headers[0].strip())
        if length is None:
            self.close_connection = True
            self._send_json(400, {"error": "Invalid Content-Length header"})
        return length

    def _decode_route_segment(self, raw_segment: str) -> str | None:
        """Decode a URL path segment as strict UTF-8, sending 400 on error."""
        if not raw_segment:
            self._send_json(400, {"error": "Filename is required"})
            return None
        try:
            return urllib.parse.unquote(raw_segment, errors="strict")
        except UnicodeDecodeError:
            self._send_json(400, {"error": "Invalid UTF-8 filename encoding"})
            return None

    def _serve_static_file(self, file_path: Path) -> None:
        if not file_path.is_file():
            self._send_json(404, {"error": "Static file not found"})
            return
        content_type = STATIC_CONTENT_TYPES.get(
            file_path.suffix.lower(),
            "application/octet-stream",
        )
        try:
            data = file_path.read_bytes()
        except OSError:
            self._send_json(500, {"error": "Failed to read static file"})
            return
        self._send_bytes(200, data, content_type, cache_control="no-cache")

    def _serve_static_subpath(self, raw_rel_path: str) -> None:
        unquoted = urllib.parse.unquote(raw_rel_path)
        if (
            not unquoted
            or "\x00" in unquoted
            or "\\" in unquoted
            or unquoted.startswith("/")
            or (len(unquoted) >= 2 and unquoted[1] == ":")
        ):
            self._send_json(403, {"error": "Forbidden"})
            return

        parts = unquoted.split("/")
        if any(part in ("", ".", "..") for part in parts):
            self._send_json(403, {"error": "Forbidden"})
            return

        static_root = self.server.static_dir
        candidate = (static_root / unquoted).resolve()
        if not candidate.is_relative_to(static_root) or candidate == static_root:
            self._send_json(403, {"error": "Forbidden"})
            return

        self._serve_static_file(candidate)

    def _parse_json_object_bytes(
        self,
        content_length: int,
        max_bytes: int,
    ) -> dict[str, object] | None:
        """Read *content_length* bytes and parse them as a UTF-8 JSON object."""
        if content_length > max_bytes:
            self.close_connection = True
            self._send_json(413, {"error": "Request body too large"})
            return None

        self._request_body_consumed = True
        raw_body = self.rfile.read(content_length)
        if len(raw_body) != content_length:
            self._send_json(400, {"error": "Incomplete request body"})
            return None

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (ValueError, RecursionError):
            self._send_json(400, {"error": "Invalid UTF-8 JSON body"})
            return None

        if not isinstance(payload, dict):
            self._send_json(400, {"error": "JSON body must be an object"})
            return None
        return payload

    def _read_json_object_body(self, max_bytes: int) -> dict[str, object] | None:
        """Read and parse a required bounded UTF-8 JSON object request body."""
        content_length = self._parse_content_length()
        if content_length is None:
            return None
        if content_length <= 0:
            self._send_json(400, {"error": "Request body must not be empty"})
            return None
        return self._parse_json_object_bytes(content_length, max_bytes)

    def _read_optional_json_object_body(self, max_bytes: int) -> dict[str, object] | None:
        """Read an optional UTF-8 JSON object body; return {} when absent or zero-length."""
        length_headers = self.headers.get_all("Content-Length") or []
        if not length_headers and not self.headers.get("Transfer-Encoding"):
            return {}
        content_length = self._parse_content_length()
        if content_length is None:
            return None
        if content_length == 0:
            return {}
        return self._parse_json_object_bytes(content_length, max_bytes)

    def _handle_post_clipboard(self) -> None:
        payload = self._read_json_object_body(self.server.max_clipboard_body_bytes)
        if payload is None:
            return

        try:
            item = self.server.clipboard_store.add_item(
                payload.get("text"),
                sender=self.client_address[0],
            )
        except ClipboardValidationError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except ClipboardSizeError as exc:
            self._send_json(413, {"error": str(exc)})
            return

        self.server.event_broker.publish("clipboard")
        self._send_json(201, item)

    def _extract_upload_filename(self, query: dict[str, list[str]]) -> str | None:
        """Extract and decode upload filename from X-File-Name or ?filename=."""
        header_name = self.headers.get("X-File-Name")
        if header_name is not None and header_name != "":
            try:
                return urllib.parse.unquote(header_name, errors="strict")
            except UnicodeDecodeError:
                self.close_connection = True
                self._send_json(400, {"error": "Invalid UTF-8 X-File-Name header"})
                return None

        query_names = query.get("filename")
        if query_names and query_names[0]:
            return query_names[0]

        self.close_connection = True
        self._send_json(
            400,
            {"error": "Missing filename (X-File-Name header or filename query parameter)"},
        )
        return None

    def _handle_post_file(self, query: dict[str, list[str]]) -> None:
        raw_name = self._extract_upload_filename(query)
        if raw_name is None:
            return

        content_length = self._parse_content_length()
        if content_length is None:
            return

        try:
            sanitize_filename(raw_name)
        except InvalidFilenameError as exc:
            self.close_connection = True
            self._send_json(400, {"error": str(exc)})
            return

        try:
            free_bytes = shutil.disk_usage(self.server.shared_dir).free
        except OSError:
            free_bytes = None
        if free_bytes is not None and content_length > free_bytes:
            self.close_connection = True
            self._send_json(507, {"error": "insufficient storage"})
            return

        self._request_body_consumed = True
        try:
            meta = self.server.file_store.save_stream(raw_name, self.rfile, content_length)
        except InvalidFilenameError as exc:
            self.close_connection = True
            self._send_json(400, {"error": str(exc)})
            return
        except PathSecurityError as exc:
            self.close_connection = True
            self._send_json(403, {"error": str(exc)})
            return
        except (
            IncompleteUploadError,
            BrokenPipeError,
            ConnectionResetError,
            ConnectionAbortedError,
        ):
            self.close_connection = True
            self._send_json(400, {"error": "Incomplete file upload"})
            return
        except OSError as exc:
            self.close_connection = True
            self._send_storage_error(exc, "Failed to save uploaded file")
            return

        self.server.event_broker.publish("files")
        self._send_json(201, meta)

    def _handle_get_file(
        self,
        raw_encoded_name: str,
        query: dict[str, list[str]],
    ) -> None:
        filename = self._decode_route_segment(raw_encoded_name)
        if filename is None:
            return

        try:
            file_path = self.server.file_store.resolve_existing_file(filename)
        except (InvalidFilenameError, PathSecurityError):
            self._send_json(403, {"error": "Forbidden"})
            return
        except FileNotFoundError:
            self._send_json(404, {"error": "File not found"})
            return

        inline_values = query.get("inline")
        inline_requested = bool(
            inline_values and inline_values[0].strip().lower() in ("1", "true")
        )
        content_type, disposition = _resolve_file_response_headers(
            file_path.name,
            inline_requested,
        )

        try:
            handle = open(file_path, "rb")
        except FileNotFoundError:
            self._send_json(404, {"error": "File not found"})
            return
        except OSError:
            self._send_json(500, {"error": "Failed to open file"})
            return

        try:
            with handle:
                file_size = os.fstat(handle.fileno()).st_size
                range_headers = self.headers.get_all("Range") or []
                if range_headers:
                    byte_range = (
                        _parse_single_byte_range(range_headers[0], file_size)
                        if len(range_headers) == 1
                        else None
                    )
                    if byte_range is None:
                        self._send_json(
                            416,
                            {"error": "Range Not Satisfiable"},
                            extra_headers={
                                "Content-Range": f"bytes */{file_size}",
                                "Accept-Ranges": "bytes",
                            },
                        )
                        return
                    start, end = byte_range
                    send_length = end - start + 1
                    handle.seek(start)
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                else:
                    send_length = file_size
                    self.send_response(200)

                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(send_length))
                self.send_header("Content-Disposition", disposition)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()

                if self.command != "HEAD":
                    remaining = send_length
                    while remaining > 0:
                        chunk = handle.read(min(CHUNK_SIZE, remaining))
                        if not chunk:
                            self.close_connection = True
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _send_storage_error(self, exc: OSError, message: str) -> None:
        if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) == 112:
            self._send_json(507, {"error": "insufficient storage"})
        else:
            self._send_json(500, {"error": message})

    def _handle_post_files_zip(self) -> None:
        payload = self._read_json_object_body(MAX_ZIP_REQUEST_BODY_BYTES)
        if payload is None:
            return

        raw_files = payload.get("files")
        if not isinstance(raw_files, list) or len(raw_files) == 0:
            self._send_json(400, {"error": "files must be a non-empty list of filenames"})
            return

        resolved_paths: list[Path] = []
        seen_names: set[str] = set()
        for entry in raw_files:
            if not isinstance(entry, str) or not entry:
                self._send_json(400, {"error": "Each filename must be a non-empty string"})
                return
            try:
                resolved = self.server.file_store.resolve_existing_file(entry)
            except InvalidFilenameError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except PathSecurityError as exc:
                self._send_json(403, {"error": str(exc)})
                return
            except FileNotFoundError:
                self._send_json(404, {"error": f"File not found: {entry}"})
                return

            dedup_key = os.path.normcase(resolved.name)
            if dedup_key not in seen_names:
                seen_names.add(dedup_key)
                resolved_paths.append(resolved)

        try:
            fd, tmp_zip_str = tempfile.mkstemp(prefix="landrop-bundle-", suffix=".zip")
            os.close(fd)
        except OSError as exc:
            self._send_storage_error(exc, "Failed to create temporary ZIP archive")
            return
        tmp_zip_path = Path(tmp_zip_str)

        try:
            try:
                with zipfile.ZipFile(
                    tmp_zip_path,
                    mode="w",
                    compression=zipfile.ZIP_STORED,
                    allowZip64=True,
                ) as archive:
                    for file_path in resolved_paths:
                        with open(file_path, "rb") as src_handle:
                            src_size = os.fstat(src_handle.fileno()).st_size
                            zinfo = zipfile.ZipInfo.from_file(
                                file_path,
                                arcname=file_path.name,
                                strict_timestamps=False,
                            )
                            zinfo.compress_type = zipfile.ZIP_STORED
                            force_zip64 = src_size > zipfile.ZIP64_LIMIT
                            with archive.open(
                                zinfo,
                                mode="w",
                                force_zip64=force_zip64,
                            ) as zip_entry:
                                while True:
                                    if self.server.event_broker.stop_event.is_set():
                                        return
                                    chunk = src_handle.read(CHUNK_SIZE)
                                    if not chunk:
                                        break
                                    zip_entry.write(chunk)
            except FileNotFoundError as exc:
                self._send_json(404, {"error": f"File not found: {exc.filename or ''}"})
                return
            except OSError as exc:
                self._send_storage_error(exc, "Failed to build ZIP archive")
                return

            try:
                zip_handle = open(tmp_zip_path, "rb")
            except OSError:
                self._send_json(500, {"error": "Failed to read ZIP archive"})
                return

            try:
                with zip_handle:
                    zip_size = os.fstat(zip_handle.fileno()).st_size
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(zip_size))
                    self.send_header(
                        "Content-Disposition",
                        'attachment; filename="landrop-bundle.zip"',
                    )
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()

                    remaining = zip_size
                    while remaining > 0:
                        chunk = zip_handle.read(min(CHUNK_SIZE, remaining))
                        if not chunk:
                            self.close_connection = True
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
        finally:
            try:
                tmp_zip_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _handle_get_file_sha256(self, raw_encoded_name: str) -> None:
        filename = self._decode_route_segment(raw_encoded_name)
        if filename is None:
            return

        try:
            digest_info = self.server.file_store.compute_sha256(filename)
        except InvalidFilenameError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except PathSecurityError as exc:
            self._send_json(403, {"error": str(exc)})
            return
        except FileNotFoundError:
            self._send_json(404, {"error": "File not found"})
            return
        except OSError:
            self._send_json(500, {"error": "Failed to compute file SHA-256"})
            return

        self._send_json(200, digest_info)

    def _handle_post_files_batch_delete(self) -> None:
        payload = self._read_json_object_body(MAX_ZIP_REQUEST_BODY_BYTES)
        if payload is None:
            return

        raw_files = payload.get("files")
        if not isinstance(raw_files, list) or len(raw_files) == 0:
            self._send_json(400, {"error": "files must be a non-empty list of filenames"})
            return

        try:
            deleted, not_found = self.server.file_store.batch_delete_files(raw_files)
        except InvalidFilenameError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except PathSecurityError as exc:
            self._send_json(403, {"error": str(exc)})
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) in (32, 33):
                self._send_json(409, {"error": "One or more files are currently in use"})
                return
            self._send_json(500, {"error": "Failed to delete files"})
            return

        if deleted:
            self.server.event_broker.publish("files")
        self._send_json(200, {"deleted": deleted, "not_found": not_found})

    def _handle_delete_file(self, raw_encoded_name: str) -> None:
        filename = self._decode_route_segment(raw_encoded_name)
        if filename is None:
            return

        try:
            deleted = self.server.file_store.delete_file(filename)
        except (InvalidFilenameError, PathSecurityError):
            self._send_json(403, {"error": "Forbidden"})
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) in (32, 33):
                self._send_json(409, {"error": "File is currently in use"})
                return
            self._send_json(500, {"error": "Failed to delete file"})
            return

        if deleted:
            self.server.event_broker.publish("files")
            self._send_json(200, {"deleted": True, "name": filename})
            return
        self._send_json(404, {"error": "File not found"})

    def _handle_patch_file(self, raw_encoded_name: str) -> None:
        filename = self._decode_route_segment(raw_encoded_name)
        if filename is None:
            return

        payload = self._read_json_object_body(MAX_ZIP_REQUEST_BODY_BYTES)
        if payload is None:
            return

        if "new_name" not in payload:
            self._send_json(400, {"error": "new_name is required"})
            return
        new_name = payload.get("new_name")
        if not isinstance(new_name, str):
            self._send_json(400, {"error": "new_name must be a string"})
            return

        try:
            meta = self.server.file_store.rename_file(filename, new_name)
        except InvalidFilenameError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except PathSecurityError as exc:
            self._send_json(403, {"error": str(exc)})
            return
        except FileNotFoundError:
            self._send_json(404, {"error": "File not found"})
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) in (32, 33):
                self._send_json(409, {"error": "File is currently in use"})
                return
            self._send_json(500, {"error": "Failed to rename file"})
            return

        self.server.event_broker.publish("files")
        self._send_json(200, meta)

    def _handle_post_clipboard_save(self, raw_id: str) -> None:
        try:
            item_id = urllib.parse.unquote(raw_id, errors="strict")
        except UnicodeDecodeError:
            self._send_json(400, {"error": "Invalid clipboard ID encoding"})
            return

        payload = self._read_optional_json_object_body(MAX_ZIP_REQUEST_BODY_BYTES)
        if payload is None:
            return

        if not item_id or "/" in item_id:
            self._send_json(404, {"error": "Clipboard item not found"})
            return

        item = self.server.clipboard_store.get_item(item_id)
        if item is None:
            self._send_json(404, {"error": "Clipboard item not found"})
            return

        if "filename" in payload and payload["filename"] is not None:
            raw_filename = payload["filename"]
            if not isinstance(raw_filename, str):
                self._send_json(400, {"error": "filename must be a string"})
                return
            target_name = raw_filename
        else:
            target_name = datetime.now().strftime("clip-%Y%m%d-%H%M%S.md")

        try:
            meta = self.server.file_store.save_text(target_name, item["text"])
        except InvalidFilenameError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except PathSecurityError as exc:
            self._send_json(403, {"error": str(exc)})
            return
        except OSError as exc:
            self._send_storage_error(exc, "Failed to save clipboard item")
            return

        self.server.event_broker.publish("files")
        self._send_json(201, meta)

    def _handle_post_clipboard_pin(self, raw_id: str) -> None:
        try:
            item_id = urllib.parse.unquote(raw_id, errors="strict")
        except UnicodeDecodeError:
            self._send_json(400, {"error": "Invalid clipboard ID encoding"})
            return

        payload = self._read_optional_json_object_body(MAX_ZIP_REQUEST_BODY_BYTES)
        if payload is None:
            return

        if not item_id or "/" in item_id:
            self._send_json(404, {"error": "Clipboard item not found"})
            return

        updated = self.server.clipboard_store.toggle_pin(item_id)
        if updated is None:
            self._send_json(404, {"error": "Clipboard item not found"})
            return

        self.server.event_broker.publish("clipboard")
        self._send_json(200, updated)

    def _handle_get_qr_svg(self, query: dict[str, list[str]]) -> None:
        target_ip, candidates = self.server.network_addresses()
        if "ip" in query:
            ip_values = query["ip"]
            if len(ip_values) != 1:
                self._send_json(400, {"error": "Duplicate ip query parameter"})
                return
            candidate_ip = normalize_ipv4(ip_values[0])
            if candidate_ip is None:
                self._send_json(400, {"error": "Invalid IPv4 address"})
                return
            allowed_ips = {target_ip, *candidates}
            if candidate_ip not in allowed_ips:
                self._send_json(400, {"error": "Requested IP is not an allowed host LAN IP"})
                return
            target_ip = candidate_ip

        try:
            svg_bytes = render_svg(self.server.get_access_url(target_ip)).encode("utf-8")
        except ValueError:
            self._send_json(422, {"error": "Access URL too long for QR code"})
            return
        self._send_bytes(
            200,
            svg_bytes,
            "image/svg+xml; charset=utf-8",
            cache_control="no-store",
        )

    def _write_sse_chunk(self, payload: bytes) -> bool:
        try:
            self.wfile.write(payload)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return False

    def _handle_get_events(self) -> None:
        broker = self.server.event_broker
        initial_version = broker.snapshot()
        try:
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                if self.command == "HEAD":
                    return
                hello = (
                    ": connected\n\n"
                    f"event: connected\n"
                    f"data: {json.dumps({'version': initial_version})}\n\n"
                ).encode("utf-8")
                if not self._write_sse_chunk(hello):
                    return
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return

            last_version = initial_version
            keepalive_interval = self.server.sse_keepalive_interval
            while not broker.stop_event.is_set():
                updates, stopped = broker.wait_for_updates(
                    last_version,
                    timeout=keepalive_interval,
                )
                if stopped or broker.stop_event.is_set():
                    break
                if updates:
                    frames: list[str] = []
                    for ver, kind in updates:
                        payload = json.dumps({"kind": kind, "version": ver})
                        frames.append(f"event: update\ndata: {payload}\n\n")
                        last_version = ver
                    if not self._write_sse_chunk("".join(frames).encode("utf-8")):
                        break
                else:
                    if not self._write_sse_chunk(b": keepalive\n\n"):
                        break
        finally:
            # send_header("Connection", "keep-alive") sets close_connection=False;
            # force close_connection=True so BaseHTTPRequestHandler exits cleanly.
            self.close_connection = True

    def do_GET(self) -> None:
        path, query = self._parse_request()
        if self._is_api_path(path):
            if not self._require_api_auth(query):
                return
            if path == "/api/info":
                self._send_json(200, self.server.get_info())
                return
            if path == "/api/qr.svg":
                self._handle_get_qr_svg(query)
                return
            if path == "/api/events":
                self._handle_get_events()
                return
            if path == "/api/clipboard":
                self._send_json(
                    200,
                    {"items": self.server.clipboard_store.list_items()},
                )
                return
            if path == "/api/files":
                self._send_json(
                    200,
                    {"files": self.server.file_store.list_files()},
                )
                return
            if path.startswith("/api/files/"):
                subpath = path[len("/api/files/"):]
                if subpath.endswith("/sha256"):
                    self._handle_get_file_sha256(subpath[: -len("/sha256")])
                    return
                self._handle_get_file(subpath, query)
                return
            self._send_json(404, {"error": "API endpoint not found"})
            return

        if path == "/":
            self._serve_static_file(self.server.static_dir / "index.html")
            return
        if path.startswith("/static/"):
            self._serve_static_subpath(path[len("/static/"):])
            return
        self._send_json(404, {"error": "Not found"})

    def do_HEAD(self) -> None:
        self.do_GET()

    def _drain_small_request_body(self, max_drain_bytes: int = CHUNK_SIZE) -> None:
        """Consume a small unread POST body after an early error to avoid TCP RST."""
        length_headers = self.headers.get_all("Content-Length") or []
        if len(length_headers) != 1:
            return
        content_length = _parse_byte_count(length_headers[0].strip())
        if content_length is None or not (0 < content_length <= max_drain_bytes):
            return
        prev_timeout = self.connection.gettimeout()
        try:
            self.connection.settimeout(0.05)
            remaining = content_length
            while remaining > 0:
                chunk = self.rfile.read(remaining)
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            try:
                self.connection.settimeout(prev_timeout)
            except OSError:
                pass

    def do_POST(self) -> None:
        self._request_body_consumed = False
        try:
            path, query = self._parse_request()
            if self._is_api_path(path):
                if not self._require_api_auth(query, close_on_error=True):
                    return
                if path == "/api/clipboard":
                    if self._reject_if_read_only(close_on_error=True):
                        return
                    self._handle_post_clipboard()
                    return
                if path.startswith("/api/clipboard/") and path.endswith("/save"):
                    if self._reject_if_read_only(close_on_error=True):
                        return
                    raw_id = path[len("/api/clipboard/") : -len("/save")]
                    self._handle_post_clipboard_save(raw_id)
                    return
                if path.startswith("/api/clipboard/") and path.endswith("/pin"):
                    if self._reject_if_read_only(close_on_error=True):
                        return
                    raw_id = path[len("/api/clipboard/") : -len("/pin")]
                    self._handle_post_clipboard_pin(raw_id)
                    return
                if path == "/api/files":
                    if self._reject_if_read_only(close_on_error=True):
                        return
                    self._handle_post_file(query)
                    return
                if path == "/api/files/zip":
                    self._handle_post_files_zip()
                    return
                if path == "/api/files/batch-delete":
                    if self._reject_if_read_only(close_on_error=True):
                        return
                    self._handle_post_files_batch_delete()
                    return
                self.close_connection = True
                self._send_json(404, {"error": "API endpoint not found"})
                return
            self.close_connection = True
            self._send_json(405, {"error": "Method not allowed"})
        finally:
            if self.close_connection and not self._request_body_consumed:
                self._drain_small_request_body()

    def do_DELETE(self) -> None:
        path, query = self._parse_request()
        if self._is_api_path(path):
            if not self._require_api_auth(query):
                return
            if path == "/api/clipboard":
                if self._reject_if_read_only():
                    return
                cleared = self.server.clipboard_store.clear()
                self.server.event_broker.publish("clipboard")
                self._send_json(200, {"cleared": cleared})
                return
            if path.startswith("/api/clipboard/"):
                if self._reject_if_read_only():
                    return
                item_id = urllib.parse.unquote(path[len("/api/clipboard/"):])
                if not item_id or "/" in item_id:
                    self._send_json(404, {"error": "Clipboard item not found"})
                    return
                if self.server.clipboard_store.delete_item(item_id):
                    self.server.event_broker.publish("clipboard")
                    self._send_json(200, {"deleted": True, "id": item_id})
                    return
                self._send_json(404, {"error": "Clipboard item not found"})
                return
            if path.startswith("/api/files/"):
                if self._reject_if_read_only():
                    return
                self._handle_delete_file(path[len("/api/files/"):])
                return
            self._send_json(404, {"error": "API endpoint not found"})
            return
        self._send_json(405, {"error": "Method not allowed"})

    def do_PATCH(self) -> None:
        self._request_body_consumed = False
        try:
            path, query = self._parse_request()
            if self._is_api_path(path):
                if not self._require_api_auth(query, close_on_error=True):
                    return
                if path.startswith("/api/files/"):
                    if self._reject_if_read_only(close_on_error=True):
                        return
                    self._handle_patch_file(path[len("/api/files/"):])
                    return
                self.close_connection = True
                self._send_json(404, {"error": "API endpoint not found"})
                return
            self.close_connection = True
            self._send_json(405, {"error": "Method not allowed"})
        finally:
            if self.close_connection and not self._request_body_consumed:
                self._drain_small_request_body()


class LanDropServer(ThreadingHTTPServer):
    """Threaded HTTP server carrying LanDrop state and configuration."""

    daemon_threads = True
    # Windows SO_REUSEADDR permits binding an already-listening port; disable on Windows
    # so port-in-use detection and auto-fallback work reliably.
    allow_reuse_address = os.name != "nt"
    request_queue_size = 64

    def __init__(
        self,
        server_address: tuple[str, int],
        shared_dir: str | Path = "./landrop_shared",
        token: str | None = None,
        clipboard_store: ClipboardStore | None = None,
        file_store: FileStore | None = None,
        lan_ip: str | None = None,
        quiet: bool = False,
        max_clipboard_body_bytes: int = MAX_CLIPBOARD_BODY_BYTES,
        sse_keepalive_interval: float = SSE_KEEPALIVE_INTERVAL,
        read_only: bool = False,
        auth_max_failures: int = DEFAULT_AUTH_MAX_FAILURES,
        auth_window_seconds: float = DEFAULT_AUTH_WINDOW_SECONDS,
    ) -> None:
        if token is None:
            resolved_token = secrets.token_urlsafe(12)
        elif not isinstance(token, str) or not token.strip():
            raise ValueError("token must be a non-empty string")
        else:
            resolved_token = token

        if auth_max_failures <= 0:
            raise ValueError("auth_max_failures must be positive")
        if auth_window_seconds <= 0:
            raise ValueError("auth_window_seconds must be positive")

        self.token: str = resolved_token
        self.random_token = token is None
        self.instance_id = secrets.token_hex(8)
        self.shared_dir: Path = Path(shared_dir).resolve()
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        self.static_dir: Path = (Path(__file__).resolve().parent / "static").resolve()
        self.clipboard_store: ClipboardStore = (
            clipboard_store if clipboard_store is not None else ClipboardStore()
        )
        self.file_store: FileStore = (
            file_store if file_store is not None else FileStore(self.shared_dir)
        )
        self._network_lock = threading.Lock()
        detected_ips = list_lan_ips()
        if lan_ip is not None:
            normalized_ip = normalize_ipv4(lan_ip)
            if normalized_ip is None:
                raise ValueError(f"lan_ip must be a valid unicast IPv4 address, got: {lan_ip!r}")
            self.lan_ip: str = normalized_ip
            others = [
                ip for ip in detected_ips
                if ip != normalized_ip and ip != "127.0.0.1"
            ]
            self.lan_ips: list[str] = [normalized_ip, *others]
        else:
            self.lan_ip = detected_ips[0]
            self.lan_ips = detected_ips
        self.hostname: str = socket.gethostname()
        self.quiet: bool = quiet
        self.read_only: bool = bool(read_only)
        self.max_clipboard_body_bytes: int = max_clipboard_body_bytes
        self.sse_keepalive_interval: float = sse_keepalive_interval
        self._auth_max_failures: int = auth_max_failures
        self._auth_window_seconds: float = float(auth_window_seconds)
        self._auth_lock: threading.Lock = threading.Lock()
        self._auth_failures: dict[str, deque[float]] = {}
        self.event_broker: EventBroker = EventBroker()
        self._clients_lock = threading.Lock()
        self._clients: dict[socket.socket, threading.Thread] = {}
        super().__init__(server_address, LanDropRequestHandler)

    def process_request_thread(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        with self._clients_lock:
            if self.event_broker.stop_event.is_set():
                self.shutdown_request(request)
                return
            self._clients[request] = threading.current_thread()
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._clients_lock:
                self._clients.pop(request, None)

    def _prune_ip_failures_locked(self, client_ip: str, now: float) -> deque[float] | None:
        bucket = self._auth_failures.get(client_ip)
        if bucket is None:
            return None
        cutoff = now - self._auth_window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if not bucket:
            del self._auth_failures[client_ip]
            return None
        return bucket

    def check_auth_rate_limit(self, client_ip: str) -> int | None:
        """Return Retry-After seconds when *client_ip* exceeded the auth failure limit."""
        now = time.monotonic()
        with self._auth_lock:
            bucket = self._prune_ip_failures_locked(client_ip, now)
            if bucket is not None and len(bucket) >= self._auth_max_failures:
                return max(1, int(math.ceil(self._auth_window_seconds)))
            return None

    def record_auth_failure(self, client_ip: str) -> None:
        """Record an authentication failure timestamp for *client_ip*."""
        now = time.monotonic()
        with self._auth_lock:
            bucket = self._prune_ip_failures_locked(client_ip, now)
            if bucket is None:
                if len(self._auth_failures) > 4096:
                    cutoff = now - self._auth_window_seconds
                    stale_ips = [
                        ip
                        for ip, entries in self._auth_failures.items()
                        if not entries or entries[-1] <= cutoff
                    ]
                    for stale_ip in stale_ips:
                        del self._auth_failures[stale_ip]
                bucket = deque()
                self._auth_failures[client_ip] = bucket
            bucket.append(now)

    def clear_auth_failures(self, client_ip: str) -> None:
        """Clear failed authentication records for *client_ip* after a valid login."""
        with self._auth_lock:
            self._auth_failures.pop(client_ip, None)

    def shutdown(self) -> None:
        """Stop SSE streams immediately before shutting down the server loop."""
        self.event_broker.stop()
        super().shutdown()

    def server_close(self) -> None:
        """Stop active connections and allow interrupted uploads to clean up."""
        self.event_broker.stop()
        super().server_close()
        with self._clients_lock:
            clients = list(self._clients.items())
        for conn, _ in clients:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            if os.name == "nt" and conn.fileno() != -1:
                try:
                    socket.close(conn.detach())
                except OSError:
                    pass
        deadline = time.monotonic() + 5.0
        for _, thread in clients:
            if thread is not threading.current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))

    def handle_error(self, request: object, client_address: object) -> None:
        """Suppress expected socket disconnect errors during client aborts."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        if self.event_broker.stop_event.is_set() and isinstance(exc, OSError):
            return
        if self.quiet or sys.stderr is None:
            return
        super().handle_error(request, client_address)

    def network_addresses(self) -> tuple[str, list[str]]:
        with self._network_lock:
            return self.lan_ip, self.lan_ips.copy()

    def set_network_addresses(self, selected: str, candidates: list[str]) -> None:
        if selected not in candidates:
            raise ValueError("Unknown network interface")
        with self._network_lock:
            self.lan_ip = selected
            self.lan_ips = candidates.copy()

    def get_access_url(self, ip: str | None = None) -> str:
        """Return the complete LAN browser access URL with token."""
        target_ip = self.lan_ip if ip is None else ip
        return build_access_url(target_ip, self.server_address[1], self.token)

    def get_info(self) -> dict[str, object]:
        """Return server metadata for /api/info."""
        selected, candidates = self.network_addresses()
        return {
            "version": __version__,
            "lan_ip": selected,
            "lan_ips": candidates,
            "port": self.server_address[1],
            "hostname": self.hostname,
            "access_url": self.get_access_url(selected),
            "random_token": self.random_token,
            "instance_id": self.instance_id,
            "read_only": self.read_only,
            "sync_version": self.event_broker.snapshot(),
            "storage": self.file_store.get_stats(),
        }


def is_port_conflict(exc: OSError) -> bool:
    return exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) in (10013, 10048)


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    shared_dir: str | Path = "./landrop_shared",
    token: str | None = None,
    lan_ip: str | None = None,
    quiet: bool = False,
    read_only: bool = False,
    auto_port_fallback: bool = False,
    max_port_tries: int = 20,
) -> LanDropServer:
    """Create a configured LanDropServer instance, optionally falling back on busy ports."""
    if not (0 <= port <= 65535):
        raise ValueError("port must be between 0 and 65535")
    if max_port_tries < 0:
        raise ValueError("max_port_tries must be non-negative")
    if not auto_port_fallback or port == 0:
        return LanDropServer(
            (host, port),
            shared_dir=shared_dir,
            token=token,
            lan_ip=lan_ip,
            quiet=quiet,
            read_only=read_only,
        )

    last_exc: OSError | None = None
    max_candidate = min(65535, port + max_port_tries)
    for candidate_port in range(port, max_candidate + 1):
        try:
            return LanDropServer(
                (host, candidate_port),
                shared_dir=shared_dir,
                token=token,
                lan_ip=lan_ip,
                quiet=quiet,
                read_only=read_only,
            )
        except OSError as exc:
            if not is_port_conflict(exc):
                raise
            last_exc = exc

    assert last_exc is not None
    raise last_exc
