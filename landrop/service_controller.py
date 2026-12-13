from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import socket
import sys
import threading

from .__main__ import DEFAULT_HOST, DEFAULT_PORT, check_shared_directory
from .config import ConfigError, check_location
from .network import build_access_url, list_lan_ips, rank_lan_ips
from .server import LanDropServer, create_server, is_port_conflict


class ServiceError(Exception):
    pass


@dataclass(frozen=True)
class ServiceState:
    shared_dir: Path
    read_only: bool
    port: int | None = None
    lan_ip: str = ""
    lan_ips: tuple[str, ...] = ()
    lan_url: str = field(default="", repr=False)
    local_url: str = field(default="", repr=False)
    error: str = ""
    warning: str = ""

    @property
    def running(self) -> bool:
        return self.port is not None


def _windows_interfaces() -> dict[str, bool]:
    if sys.platform != "win32":
        return {}
    import ctypes as c

    class Address(c.Structure):
        _fields_ = [
            ("next", c.c_void_p), ("ip", c.c_char * 16), ("mask", c.c_char * 16),
            ("context", c.c_uint32),
        ]

    class Adapter(c.Structure):
        _fields_ = [
            ("next", c.c_void_p), ("combo", c.c_uint32), ("name", c.c_char * 260),
            ("description", c.c_char * 132), ("length", c.c_uint32), ("mac", c.c_ubyte * 8),
            ("index", c.c_uint32), ("kind", c.c_uint32), ("dhcp", c.c_uint32),
            ("current", c.c_void_p), ("addresses", Address), ("gateway", Address),
        ]

    error_buffer_overflow = 111
    ethernet, wireless = 6, 71
    get_adapters = c.WinDLL("iphlpapi").GetAdaptersInfo
    get_adapters.argtypes = [c.c_void_p, c.POINTER(c.c_ulong)]
    get_adapters.restype = c.c_ulong
    size = c.c_ulong(16384)
    for _ in range(3):
        buffer = c.create_string_buffer(size.value)
        result = get_adapters(buffer, c.byref(size))
        if result == 0:
            break
        if result != error_buffer_overflow:
            return {}
    else:
        return {}

    adapters = {}
    pointer = c.addressof(buffer)
    while pointer:
        adapter = Adapter.from_address(pointer)
        address = adapter.addresses
        gateway = adapter.gateway.ip not in (b"", b"0.0.0.0")
        preferred = adapter.kind == wireless or (adapter.kind == ethernet and gateway)
        while True:
            ip = address.ip.decode("ascii")
            adapters[ip] = preferred
            if not address.next:
                break
            address = Address.from_address(address.next)
        pointer = adapter.next
    return adapters


def _local_addresses(server: LanDropServer, detected: list[str]) -> list[str]:
    bound = server.server_address[0]
    if bound != DEFAULT_HOST:
        return [bound]
    interfaces = _windows_interfaces()
    candidates = rank_lan_ips([*detected, *interfaces])
    candidates.sort(key=lambda ip: not interfaces.get(ip, False))
    addresses = []
    for ip in candidates:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind((ip, 0))
            addresses.append(ip)
        except OSError:
            continue
    return addresses or ["127.0.0.1"]


class ServiceController:
    def __init__(
        self, shared_dir: str | Path, *, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
        token: str | None = None, lan_ip: str | None = None, read_only: bool = False,
        auto_port_fallback: bool | None = None, preferred_ip: str | None = None,
        require_existing: bool = False, config_path: Path | None = None, app_dir: Path | None = None,
    ) -> None:
        self.shared_dir = Path(shared_dir).absolute()
        self.host = host
        self.port = port
        self.read_only = read_only
        self.auto_port_fallback = port == DEFAULT_PORT if auto_port_fallback is None else auto_port_fallback
        self._token = token
        self._configured_ip = lan_ip
        self._preferred_ip = lan_ip or preferred_ip
        self.require_existing = require_existing
        self.config_path = config_path
        self.app_dir = app_dir
        self._lock = threading.RLock()
        self._server: LanDropServer | None = None
        self._thread: threading.Thread | None = None
        self._ended = threading.Event()

    def status(self) -> ServiceState:
        with self._lock:
            server = self._server
            if server is None:
                return ServiceState(self.shared_dir, self.read_only)
            if self._ended.is_set():
                return ServiceState(self.shared_dir, self.read_only, error="服务意外停止，请重新启动。")
            bound, port = server.server_address
            local = "127.0.0.1" if bound == DEFAULT_HOST else bound
            selected, candidates = server.network_addresses()
            warning = ""
            if self._preferred_ip and self._preferred_ip not in candidates:
                warning = "所选网卡不可用，已自动选择可用地址。"
            return ServiceState(
                server.shared_dir, server.read_only, port, selected, tuple(candidates),
                server.get_access_url(selected), build_access_url(local, port, server.token), warning=warning,
            )

    def _serve(self, server: LanDropServer) -> None:
        try:
            server.serve_forever(poll_interval=0.1)
        except Exception:
            return
        finally:
            self._ended.set()
            server.server_close()

    def _check_directory(self, path: Path, read_only: bool, require_existing: bool) -> Path:
        try:
            resolved = path.resolve()
            if self.config_path is not None:
                check_location(self.config_path, resolved, self.app_dir)
            if require_existing and not resolved.is_dir():
                raise ServiceError("共享目录已移除或无法访问，请重新选择文件夹。")
            check_shared_directory(resolved, read_only=read_only)
            return resolved
        except ConfigError as exc:
            raise ServiceError(str(exc)) from exc
        except (OSError, ValueError, RuntimeError) as exc:
            access = "可读" if read_only else "可读写"
            raise ServiceError(f"共享目录不可用，请选择{access}的文件夹。") from exc

    def start(self) -> ServiceState:
        return self._start()

    def _start(self, resume_token: str | None = None) -> ServiceState:
        with self._lock:
            state = self.status()
            if state.running:
                return state
            if self._thread is not None:
                self.stop()
            self.shared_dir = self._check_directory(self.shared_dir, self.read_only, self.require_existing)
            try:
                server = create_server(
                    host=self.host, port=self.port, shared_dir=self.shared_dir, token=self._token,
                    read_only=self.read_only, auto_port_fallback=self.auto_port_fallback, quiet=True,
                )
            except OSError as exc:
                if is_port_conflict(exc):
                    ports = f"{self.port}–{min(65535, self.port + 20)}" if self.auto_port_fallback else self.port
                    raise ServiceError(f"端口 {ports} 不可用，请释放端口或使用 --port 0。") from exc
                raise ServiceError("无法启动服务，请检查监听地址和目录权限。") from exc
            try:
                if resume_token is not None and self._token is None:
                    server.token = resume_token
                ips = _local_addresses(server, server.lan_ips)
                if self._configured_ip and self._configured_ip not in ips:
                    raise ServiceError("指定的 IP 不在可用网卡中，请检查 --ip 或 LANDROP_IP。")
                selected = self._preferred_ip if self._preferred_ip in ips else ips[0]
                server.set_network_addresses(selected, ips)
                self._ended.clear()
                thread = threading.Thread(target=self._serve, args=(server,), name="LanDrop-HTTP")
                thread.start()
            except BaseException:
                server.server_close()
                raise
            self._server, self._thread = server, thread
            return self.status()

    def stop(self) -> ServiceState:
        with self._lock:
            if self._server is not None and self._thread is not None:
                if self._thread is threading.current_thread():
                    raise RuntimeError("Stop the service from a different thread")
                if not self._ended.is_set():
                    self._server.shutdown()
                self._thread.join()
                self._server = self._thread = None
            return self.status()

    def restart(self) -> ServiceState:
        with self._lock:
            self.stop()
            return self.start()

    def rotate_token(self) -> ServiceState:
        with self._lock:
            if not self.status().running:
                raise ServiceError("请先启动服务。")
            self.stop()
            self._token = None
            return self.start()

    def reconfigure(self, *, shared_dir=None, port=None, auto_port_fallback=None, read_only=None,
                    preferred_ip=None, require_existing=None, persist=None) -> ServiceState:
        with self._lock:
            previous = self.status()
            old = (self.shared_dir, self.port, self.auto_port_fallback, self.read_only)
            old_ip, old_required = self._preferred_ip, self.require_existing
            mode = self.read_only if read_only is None else read_only
            required = self.require_existing if require_existing is None else require_existing
            target = self._check_directory(Path(shared_dir or self.shared_dir), mode, required)
            new = (target, self.port if port is None else port,
                   self.auto_port_fallback if auto_port_fallback is None else auto_port_fallback, mode)
            restart = previous.running and new != old
            old_token = self._server.token if previous.running else None
            if restart:
                self.stop()
            self.shared_dir, self.port, self.auto_port_fallback, self.read_only = new
            self.require_existing = required
            if preferred_ip is not None:
                self._preferred_ip = self._configured_ip or preferred_ip or None
            try:
                if restart:
                    self._start(resume_token=old_token if target == old[0] else None)
                elif previous.running and old_ip != self._preferred_ip:
                    self.refresh_network()
                if persist is not None:
                    persist()
            except Exception as exc:
                if restart:
                    self.stop()
                self.shared_dir, self.port, self.auto_port_fallback, self.read_only = old
                self._preferred_ip, self.require_existing = old_ip, old_required
                try:
                    if restart:
                        self._start(resume_token=old_token)
                    elif previous.running and self._server is not None:
                        self._server.set_network_addresses(previous.lan_ip, list(previous.lan_ips))
                except ServiceError as rollback:
                    raise ServiceError(f"{exc}\n原服务未能恢复。{rollback}") from exc
                raise
            return self.status()

    def change_directory(self, path: str | Path) -> ServiceState:
        return self.reconfigure(shared_dir=path, require_existing=False)

    def refresh_network(self, selected: str | None = None) -> ServiceState:
        with self._lock:
            server = self._server
            if server is None or self._ended.is_set():
                return self.status()
            try:
                if self.shared_dir.resolve() != self.shared_dir:
                    raise OSError
                with os.scandir(self.shared_dir):
                    pass
                if not self.read_only and not os.access(self.shared_dir, os.W_OK):
                    raise PermissionError
            except (OSError, RuntimeError) as exc:
                self.stop()
                self.require_existing = True
                raise ServiceError("共享目录已移除或无法访问，服务已停止。请重新选择文件夹。") from exc
            ips = _local_addresses(server, list_lan_ips())
            if selected is not None:
                if selected not in ips or selected not in server.lan_ips:
                    raise ServiceError("该网卡已不可用，请重新选择。")
                self._preferred_ip = selected
            active = self._preferred_ip if self._preferred_ip in ips else ips[0]
            server.set_network_addresses(active, ips)
            return self.status()
