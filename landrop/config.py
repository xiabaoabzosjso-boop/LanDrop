from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import tempfile

from .network import normalize_ipv4


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    shared_dir: str = ""
    preferred_port: int | None = None
    preferred_ip: str = ""
    read_only: bool = False
    minimize_to_tray: bool = True
    open_browser_on_start: bool = False
    theme: str = "system"


def default_path(portable_dir: Path | None = None, *, user_dir: Path | None = None) -> Path:
    if portable_dir is not None:
        return portable_dir / "config" / "settings.json"
    if user_dir is not None:
        return user_dir / "LanDrop" / "settings.json"
    return Path(__file__).resolve().parents[1] / "config" / "settings.json"


def desktop_paths(portable_dir: Path | None) -> tuple[Path, Path | None]:
    if portable_dir is None or not (portable_dir / "_internal" / "landrop" / "installed.txt").is_file():
        return default_path(portable_dir), None
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    if not local.is_absolute():
        raise ConfigError("无法确定当前用户的本地配置目录。")
    return default_path(user_dir=local), home / "LanDrop Shared"


def check_location(path: Path, shared_dir: str | Path, app_dir: Path | None = None) -> None:
    try:
        if path.is_symlink():
            raise ConfigError("配置文件不能是符号链接。")
        target = path.resolve()
        shared = Path(shared_dir).resolve()
        if target.is_relative_to(shared) or shared.is_relative_to(target.parent):
            raise ConfigError("配置目录与共享目录不能相同或相互包含。请更换目录。")
        if app_dir is not None:
            app = app_dir.resolve()
            if (target.parent == app or app.is_relative_to(shared)
                    or target.is_relative_to(app / "_internal") or shared.is_relative_to(app / "_internal")
                    or target.is_relative_to(app / "landrop") or shared.is_relative_to(app / "landrop")):
                raise ConfigError("请将程序文件、配置和共享文件分别放在独立目录中。")
    except (OSError, ValueError, RuntimeError) as exc:
        raise ConfigError("无法检查配置文件和共享目录的位置。") from exc


def _valid(name, value):
    if name == "preferred_port":
        return value is None or (type(value) is int and 0 <= value <= 65535)
    if name == "preferred_ip":
        return value == "" or (isinstance(value, str) and normalize_ipv4(value) == value)
    if name == "shared_dir":
        return isinstance(value, str) and (not value or (
            not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
            and Path(value).is_absolute()
        ))
    if name == "theme":
        return value in ("light", "dark", "system")
    return isinstance(value, bool)


def load_settings(path: Path) -> tuple[Settings, tuple[str, ...]]:
    try:
        with path.open(encoding="utf-8") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        version = data.get("config_version", 1)
        if type(version) is not int or version != 1:
            raise ConfigError("设置文件版本不受支持。")
    except FileNotFoundError:
        return Settings(), ()
    except (ValueError, RecursionError, OSError) as exc:
        raise ConfigError("无法读取设置，文件可能损坏或没有访问权限。") from exc
    values = asdict(Settings())
    invalid = []
    for name in values:
        if name in data:
            if _valid(name, data[name]):
                values[name] = data[name]
            else:
                invalid.append(name)
    return Settings(**values), tuple(invalid)


def save_settings(path: Path, settings: Settings, shared_dir: str | Path, app_dir: Path | None = None) -> None:
    values = asdict(settings)
    if any(not _valid(name, value) for name, value in values.items()):
        raise ConfigError("设置无效，请检查目录、端口和网卡地址。")
    check_location(path, shared_dir, app_dir)
    if settings.shared_dir:
        check_location(path, settings.shared_dir, app_dir)
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=".landrop-", suffix=".tmp", delete=False) as stream:
            temp = Path(stream.name)
            json.dump({"config_version": 1, **values}, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        temp = None
    except (ValueError, OSError) as exc:
        raise ConfigError(f"无法保存设置。请检查目录、权限和磁盘空间。\n{path}") from exc
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
