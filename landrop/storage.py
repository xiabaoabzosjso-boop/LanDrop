"""Thread-safe clipboard and streaming file storage for LanDrop."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import ntpath
import os
from pathlib import Path
import shutil
import threading
from typing import BinaryIO
import unicodedata
import uuid

MAX_CLIPBOARD_BYTES = 1_048_576  # 1 MiB UTF-8 limit
MAX_CLIPBOARD_ITEMS = 50
CHUNK_SIZE = 65536  # 64 KiB streaming I/O chunk size

_WINDOWS_ILLEGAL_CHARS = frozenset('<>:"/\\|?*')
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"{port}{i}" for port in ("COM", "LPT") for i in "0123456789¹²³"}
)
_MAX_FILENAME_UTF8_BYTES = 180


class ClipboardValidationError(ValueError):
    """Raised when clipboard text fails type or non-empty validation."""


class ClipboardSizeError(ValueError):
    """Raised when clipboard text exceeds the maximum allowed UTF-8 byte size."""


class InvalidFilenameError(ValueError):
    """Raised when a filename is empty or invalid after sanitization."""


class PathSecurityError(PermissionError):
    """Raised when a requested path violates shared-directory confinement."""


class IncompleteUploadError(OSError):
    """Raised when an upload stream ends before Content-Length bytes are read."""


def _format_utc_iso(timestamp: float | None = None) -> str:
    """Format a UTC timestamp as an ISO 8601 string ending with 'Z'."""
    dt = (
        datetime.now(timezone.utc)
        if timestamp is None
        else datetime.fromtimestamp(timestamp, tz=timezone.utc)
    )
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _truncate_utf8_filename(name: str, max_bytes: int = _MAX_FILENAME_UTF8_BYTES) -> str:
    """Truncate *name* to at most *max_bytes* UTF-8 bytes while preserving extension."""
    if len(name.encode("utf-8")) <= max_bytes:
        return name
    path_obj = Path(name)
    suffix = path_obj.suffix
    stem = path_obj.stem
    suffix_bytes = suffix.encode("utf-8")
    if len(suffix_bytes) > max_bytes - 4:
        # Fallback: truncate the raw name directly by UTF-8 bytes.
        encoded = name.encode("utf-8")[:max_bytes]
        return encoded.decode("utf-8", errors="ignore").rstrip(". ") or "file"
    budget = max_bytes - len(suffix_bytes)
    truncated_stem = stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
    truncated_stem = truncated_stem.rstrip(". ") or "file"
    return f"{truncated_stem}{suffix}"


def sanitize_filename(raw_name: str) -> str:
    """Sanitize an untrusted filename for safe cross-platform storage.

    Strips directory prefixes (POSIX and Windows), control characters, and
    Windows-forbidden characters (`<>:"/\\|?*`), rejects empty names or
    `.` / `..`, and prefixes Windows reserved device names with `_`.
    """
    if not isinstance(raw_name, str):
        raise InvalidFilenameError("Filename must be a string")

    _, tail = ntpath.splitdrive(raw_name)
    base_segment = tail.replace("\\", "/").rsplit("/", 1)[-1]

    if base_segment in ("", ".", ".."):
        raise InvalidFilenameError("Filename must not be empty or '.' / '..'")
    if any(unicodedata.category(ch) == "Cs" for ch in base_segment):
        raise InvalidFilenameError("Filename must be valid UTF-8")

    cleaned_chars = [
        ch
        for ch in base_segment
        if unicodedata.category(ch) != "Cc" and ch not in _WINDOWS_ILLEGAL_CHARS
    ]
    cleaned = "".join(cleaned_chars).strip().rstrip(". ")

    if cleaned in ("", ".", ".."):
        raise InvalidFilenameError("Filename contains no valid characters")

    cleaned = _truncate_utf8_filename(cleaned)
    stem_before_dot = cleaned.split(".", 1)[0].rstrip(" ").upper()
    if stem_before_dot in _WINDOWS_RESERVED_NAMES:
        cleaned = _truncate_utf8_filename(f"_{cleaned}")
    if cleaned.lower().endswith(".part"):
        raise InvalidFilenameError("The .part extension is reserved for incomplete uploads")

    return cleaned


def _validate_strict_target_filename(raw_name: str) -> str:
    """Reject traversal, separators, drive prefixes, and .part names, then sanitize."""
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise InvalidFilenameError("Filename must not be empty")
    if "/" in raw_name or "\\" in raw_name or "\x00" in raw_name:
        raise PathSecurityError("Path separators and NUL bytes are forbidden")
    stripped = raw_name.strip()
    if (
        stripped in (".", "..")
        or ntpath.splitdrive(raw_name)[0]
        or stripped.rstrip(". ").lower().endswith(".part")
    ):
        raise PathSecurityError("Relative traversal, drive prefixes, or .part names are forbidden")

    return sanitize_filename(raw_name)


def _validate_stored_name(filename: str) -> None:
    if not isinstance(filename, str) or not filename:
        raise InvalidFilenameError("Filename must not be empty")
    if any(unicodedata.category(ch) == "Cs" for ch in filename):
        raise InvalidFilenameError("Filename must be valid UTF-8")
    if (
        filename.endswith((".", " "))
        or filename.lower().endswith(".part")
        or filename.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED_NAMES
        or any(ch in _WINDOWS_ILLEGAL_CHARS or unicodedata.category(ch) == "Cc" for ch in filename)
    ):
        raise PathSecurityError("Invalid or reserved filename")


class ClipboardStore:
    """Thread-safe bounded in-memory clipboard history (pinned first, newest first)."""

    def __init__(
        self,
        max_items: int = MAX_CLIPBOARD_ITEMS,
        max_bytes: int = MAX_CLIPBOARD_BYTES,
    ) -> None:
        if max_items <= 0:
            raise ValueError("max_items must be positive")
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self.max_items = max_items
        self.max_bytes = max_bytes
        self._entries: list[tuple[int, dict[str, object]]] = []
        self._next_seq = 0
        self._lock = threading.Lock()

    def list_items(self) -> list[dict[str, object]]:
        """Return clipboard items ordered pinned-first, then newest-created-first."""
        with self._lock:
            pinned = [dict(item) for _, item in self._entries if item.get("pinned")]
            unpinned = [dict(item) for _, item in self._entries if not item.get("pinned")]
            return pinned + unpinned

    def add_item(self, text: str, sender: str = "") -> dict[str, object]:
        """Validate and store a clipboard item, evicting oldest unpinned if full."""
        if not isinstance(text, str) or not text.strip():
            raise ClipboardValidationError("text must be a non-empty string")
        try:
            encoded = text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ClipboardValidationError("text must be valid UTF-8") from exc
        if len(encoded) > self.max_bytes:
            raise ClipboardSizeError(
                f"text exceeds maximum size of {self.max_bytes} UTF-8 bytes"
            )

        item: dict[str, object] = {
            "id": uuid.uuid4().hex,
            "text": text,
            "created_at": _format_utc_iso(),
            "sender": sender,
            "pinned": False,
        }
        with self._lock:
            while len(self._entries) >= self.max_items:
                evict_idx: int | None = None
                for index in range(len(self._entries) - 1, -1, -1):
                    if not self._entries[index][1].get("pinned"):
                        evict_idx = index
                        break
                if evict_idx is None:
                    evict_idx = len(self._entries) - 1
                del self._entries[evict_idx]
            self._next_seq += 1
            self._entries.insert(0, (self._next_seq, item))
            return dict(item)

    def toggle_pin(self, item_id: str) -> dict[str, object] | None:
        """Toggle the pinned state of *item_id* and return the updated item, or None."""
        if not isinstance(item_id, str) or not item_id:
            return None
        with self._lock:
            for _, item in self._entries:
                if item["id"] == item_id:
                    item["pinned"] = not bool(item.get("pinned"))
                    return dict(item)
            return None

    def get_item(self, item_id: str) -> dict[str, object] | None:
        """Return a copy of the item matching *item_id*, or None if missing."""
        if not item_id:
            return None
        with self._lock:
            for _, item in self._entries:
                if item["id"] == item_id:
                    return dict(item)
            return None

    def delete_item(self, item_id: str) -> bool:
        """Delete the item matching *item_id*. Return True if found and removed."""
        if not item_id:
            return False
        with self._lock:
            for index, (_, item) in enumerate(self._entries):
                if item["id"] == item_id:
                    del self._entries[index]
                    return True
            return False

    def clear(self) -> int:
        """Remove all clipboard items and return the count of cleared entries."""
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            return count


@contextmanager
def _directory_lock(directory: Path):
    if os.name != "nt":
        import fcntl
        fd = os.open(directory, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)
        return

    import ctypes as c
    from ctypes import wintypes as w

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [c.c_void_p, w.BOOL, w.LPCWSTR]
    kernel.CreateMutexW.restype = w.HANDLE
    kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    kernel.WaitForSingleObject.restype = w.DWORD
    kernel.ReleaseMutex.argtypes = [w.HANDLE]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    key = hashlib.sha256(os.fsencode(os.path.normcase(directory))).hexdigest()
    handle = kernel.CreateMutexW(None, False, "Global\\LanDrop.Files." + key)
    if not handle:
        raise c.WinError(c.get_last_error())
    try:
        result = kernel.WaitForSingleObject(handle, 30000)
        if result == 258:
            raise TimeoutError("Timed out waiting for the shared directory")
        if result not in (0, 0x80):
            raise c.WinError(c.get_last_error())
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


class FileStore:
    """Thread-safe streaming file storage confined to *shared_dir*."""

    def __init__(self, shared_dir: str | Path) -> None:
        self.shared_dir: Path = Path(shared_dir).resolve()
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    @staticmethod
    def _cleanup_part_file(part_path: Path) -> None:
        """Remove a temporary `.part` file if it exists."""
        try:
            part_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _allocate_unique_path(self, filename: str) -> Path:
        """Return an unused Path in `shared_dir`, appending ` (N)` on collision."""
        candidate = self.shared_dir / filename
        if not os.path.lexists(candidate):
            return candidate

        counter = 1
        while True:
            marker = f" ({counter})"
            shortened = Path(_truncate_utf8_filename(filename, _MAX_FILENAME_UTF8_BYTES - len(marker)))
            numbered_name = f"{shortened.stem}{marker}{shortened.suffix}"
            if numbered_name.lower().endswith(".part"):
                numbered_name = f"{shortened}{marker}"
            candidate = self.shared_dir / numbered_name
            if not os.path.lexists(candidate):
                return candidate
            counter += 1

    @staticmethod
    def _build_file_meta(file_path: Path, stat_res: os.stat_result | None = None) -> dict[str, str | int]:
        """Build JSON-serializable metadata for a stored file."""
        resolved_stat = stat_res if stat_res is not None else file_path.stat()
        return {
            "name": file_path.name,
            "size": resolved_stat.st_size,
            "modified_at": _format_utc_iso(resolved_stat.st_mtime),
        }

    def _commit_part_file(self, temp_path: Path, clean_name: str) -> dict[str, str | int]:
        """Atomically promote a `.part` file into a unique confined target path."""
        resolved_root = self.shared_dir.resolve()
        try:
            with self._lock, _directory_lock(resolved_root):
                target_path = self._allocate_unique_path(clean_name)
                resolved_target = target_path.resolve()
                if (
                    not resolved_target.is_relative_to(resolved_root)
                    or resolved_target == resolved_root
                    or resolved_target.parent != resolved_root
                ):
                    raise PathSecurityError("Target path escapes shared directory")
                os.replace(temp_path, resolved_target)
                stat_res = resolved_target.stat()
        except BaseException:
            self._cleanup_part_file(temp_path)
            raise
        return self._build_file_meta(resolved_target, stat_res)

    def save_stream(
        self,
        raw_name: str,
        stream: BinaryIO,
        content_length: int,
    ) -> dict[str, str | int]:
        """Stream exactly *content_length* bytes in 64 KiB chunks to disk atomically."""
        if isinstance(content_length, bool) or not isinstance(content_length, int):
            raise ValueError("content_length must be an integer")
        if content_length < 0:
            raise ValueError("content_length must be non-negative")

        clean_name = sanitize_filename(raw_name)
        resolved_root = self.shared_dir.resolve()
        temp_path = resolved_root / f".{uuid.uuid4().hex}.part"

        remaining = content_length
        bytes_written = 0
        try:
            with open(temp_path, "wb") as handle:
                while remaining > 0:
                    chunk = stream.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        raise IncompleteUploadError(
                            f"Upload truncated after {bytes_written} of {content_length} bytes"
                        )
                    handle.write(chunk)
                    bytes_written += len(chunk)
                    remaining -= len(chunk)
        except BaseException:
            self._cleanup_part_file(temp_path)
            raise

        return self._commit_part_file(temp_path, clean_name)

    def save_text(self, raw_name: str, text: str) -> dict[str, str | int]:
        """Write UTF-8 text atomically via a `.part` file with lock-protected deduplication."""
        if not isinstance(text, str):
            raise ValueError("text must be a string")
        clean_name = _validate_strict_target_filename(raw_name)
        resolved_root = self.shared_dir.resolve()
        temp_path = resolved_root / f".{uuid.uuid4().hex}.part"
        try:
            with open(temp_path, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
        except BaseException:
            self._cleanup_part_file(temp_path)
            raise
        return self._commit_part_file(temp_path, clean_name)

    def get_stats(self) -> dict[str, int]:
        """Return file count, total stored bytes, and disk free bytes for `shared_dir`."""
        files = self.list_files()
        return {
            "file_count": len(files),
            "total_bytes": sum(int(item["size"]) for item in files),
            "disk_free_bytes": shutil.disk_usage(self.shared_dir).free,
        }

    def rename_file(self, old_name: str, new_name: str) -> dict[str, str | int]:
        """Safely rename *old_name* to *new_name* without overwriting another file."""
        self._resolve_confined_path(old_name)
        clean_new_name = _validate_strict_target_filename(new_name)
        resolved_root = self.shared_dir.resolve()

        with self._lock, _directory_lock(resolved_root):
            source_path = self.resolve_existing_file(old_name)
            if clean_new_name == source_path.name:
                return self._build_file_meta(source_path)

            candidate = resolved_root / clean_new_name
            try:
                is_same_target = (
                    candidate == source_path
                    and not candidate.is_symlink()
                    and os.path.samefile(source_path, candidate)
                )
            except OSError:
                is_same_target = False

            target_path = candidate if is_same_target else self._allocate_unique_path(clean_new_name)
            resolved_target = target_path.resolve()
            if (
                not resolved_target.is_relative_to(resolved_root)
                or resolved_target == resolved_root
                or resolved_target.parent != resolved_root
            ):
                raise PathSecurityError("Target path escapes shared directory")

            os.replace(source_path, target_path)
            stat_res = target_path.stat()
        return self._build_file_meta(target_path, stat_res)

    def list_files(self) -> list[dict[str, str | int]]:
        """List regular non-`.part` files in `shared_dir`, newest modified first."""
        resolved_root = self.shared_dir.resolve()
        entries: list[tuple[int, str, dict[str, str | int]]] = []
        for entry in resolved_root.iterdir():
            try:
                _validate_stored_name(entry.name)
                if entry.is_symlink():
                    continue
                resolved_entry = entry.resolve()
                if (
                    resolved_entry.parent != resolved_root
                    or not resolved_entry.is_file()
                ):
                    continue
                stat_res = resolved_entry.stat()
            except (OSError, InvalidFilenameError):
                continue

            item: dict[str, str | int] = {
                "name": entry.name,
                "size": stat_res.st_size,
                "modified_at": _format_utc_iso(stat_res.st_mtime),
            }
            entries.append((stat_res.st_mtime_ns, entry.name, item))

        entries.sort(key=lambda row: (row[0], row[1]), reverse=True)
        return [row[2] for row in entries]

    def _resolve_confined_path(self, filename: str) -> Path:
        """Validate *filename* safety and return its resolved Path inside `shared_dir`."""
        _validate_stored_name(filename)
        resolved_root = self.shared_dir.resolve()
        entry = resolved_root / filename
        if entry.is_symlink():
            raise PathSecurityError("Symbolic links cannot be accessed")
        candidate = entry.resolve()
        if (
            not candidate.is_relative_to(resolved_root)
            or candidate == resolved_root
            or candidate.parent != resolved_root
            or candidate.name.lower().endswith(".part")
        ):
            raise PathSecurityError("Requested path escapes shared directory")
        return candidate

    def resolve_existing_file(self, filename: str) -> Path:
        """Validate *filename* and return its resolved Path inside `shared_dir`."""
        candidate = self._resolve_confined_path(filename)
        if not candidate.exists() or not candidate.is_file():
            raise FileNotFoundError(filename)
        return candidate

    def compute_sha256(self, filename: str) -> dict[str, str | int]:
        """Compute SHA-256 hex digest of an existing confined file in 64 KiB chunks."""
        file_path = self.resolve_existing_file(filename)
        digest = hashlib.sha256()
        total_bytes = 0
        with open(file_path, "rb") as handle:
            while True:
                chunk = handle.read(CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
                total_bytes += len(chunk)
        return {
            "name": file_path.name,
            "size": total_bytes,
            "sha256": digest.hexdigest().lower(),
        }

    def delete_file(self, filename: str) -> bool:
        """Safely delete *filename* in `shared_dir`. Return False if missing."""
        with self._lock, _directory_lock(self.shared_dir):
            try:
                target = self.resolve_existing_file(filename)
                target.unlink()
                return True
            except FileNotFoundError:
                return False

    def batch_delete_files(self, filenames: list[str]) -> tuple[list[str], list[str]]:
        """Validate all *filenames* first, then delete existing files atomically under lock."""
        with self._lock, _directory_lock(self.shared_dir):
            validated_targets: list[tuple[str, Path]] = []
            seen_keys: set[str] = set()
            for filename in filenames:
                target = self._resolve_confined_path(filename)
                dedup_key = os.path.normcase(target.name)
                if dedup_key not in seen_keys:
                    seen_keys.add(dedup_key)
                    validated_targets.append((filename, target))

            deleted: list[str] = []
            not_found: list[str] = []
            for filename, target in validated_targets:
                if not target.exists() or not target.is_file():
                    not_found.append(filename)
                    continue
                try:
                    target.unlink()
                    deleted.append(filename)
                except FileNotFoundError:
                    not_found.append(filename)
            return deleted, not_found
