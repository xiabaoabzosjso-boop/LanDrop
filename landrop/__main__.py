"""CLI entry point for LanDrop (`python -m landrop`)."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import os
from pathlib import Path
import sys
import tempfile
import threading
import webbrowser

from . import __version__
from .network import build_access_url, normalize_ipv4
from .qrcode_gen import render_terminal_qr
from .server import create_server, is_port_conflict

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8000
DEFAULT_DIR = "./landrop_shared"
_TRUE_ENV_VALUES = frozenset({"1", "true", "yes"})


def _mark_cli_provided(namespace: argparse.Namespace, dest: str) -> None:
    provided = getattr(namespace, "_cli_provided", None)
    if provided is None:
        provided = set()
        setattr(namespace, "_cli_provided", provided)
    provided.add(dest)


class _TrackedStoreAction(argparse.Action):
    """Store option value and record that the flag was explicitly supplied on CLI."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        _mark_cli_provided(namespace, self.dest)


class _TrackedStoreTrueAction(argparse.Action):
    """Store True and record that the flag was explicitly supplied on CLI."""

    def __init__(
        self,
        option_strings: list[str],
        dest: str,
        default: object = False,
        required: bool = False,
        help: str | None = None,
    ) -> None:
        super().__init__(
            option_strings=option_strings,
            dest=dest,
            nargs=0,
            const=True,
            default=default,
            required=required,
            help=help,
        )

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, True)
        _mark_cli_provided(namespace, self.dest)


class _TrackedStoreFalseAction(argparse.Action):
    """Store False and record that the flag was explicitly supplied on CLI."""

    def __init__(
        self,
        option_strings: list[str],
        dest: str,
        default: object = argparse.SUPPRESS,
        required: bool = False,
        help: str | None = None,
    ) -> None:
        super().__init__(
            option_strings=option_strings,
            dest=dest,
            nargs=0,
            const=False,
            default=default,
            required=required,
            help=help,
        )

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, False)
        _mark_cli_provided(namespace, self.dest)


def _read_env_str(environ: Mapping[str, str], name: str) -> str | None:
    raw = environ.get(name)
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


def _should_use_ascii_qr() -> bool:
    """Return True when stdout cannot safely encode Unicode half-block characters."""
    encoding = getattr(sys.stdout, "encoding", None) or ""
    normalized = encoding.replace("_", "-").lower()
    if normalized in ("utf-8", "utf8", "utf-8-sig", "cp65001"):
        try:
            "▀▄█".encode(encoding)
            return False
        except (LookupError, UnicodeEncodeError):
            return True
    return True


def build_parser(*, portable_dir: Path | None = None) -> argparse.ArgumentParser:
    """Build the command-line argument parser."""
    portable = portable_dir is not None
    dir_help = "landrop_shared next to LanDrop.exe" if portable else DEFAULT_DIR
    parser = argparse.ArgumentParser(
        prog="LanDrop.exe" if portable else "landrop",
        description="LanDrop -- zero-dependency LAN file and clipboard sharing server.",
        epilog=(
            "Environment variables (CLI flags take precedence; blank values are ignored): "
            "LANDROP_HOST, LANDROP_PORT, LANDROP_DIR, LANDROP_TOKEN, LANDROP_IP, "
            "LANDROP_READ_ONLY (1/true/yes)."
        ),
    )
    parser.add_argument(
        "--host",
        action=_TrackedStoreAction,
        default=DEFAULT_HOST,
        help="Host interface to bind (default: 0.0.0.0; env: LANDROP_HOST)",
    )
    parser.add_argument(
        "--port",
        action=_TrackedStoreAction,
        type=int,
        default=DEFAULT_PORT,
        help=(
            "Port to listen on; pass 0 to auto-select a free port "
            "(default: 8000 with auto-fallback to 8001..8020 if omitted; env: LANDROP_PORT)"
        ),
    )
    parser.add_argument(
        "--dir",
        action=_TrackedStoreAction,
        default=str(portable_dir / DEFAULT_DIR) if portable_dir is not None else DEFAULT_DIR,
        help=f"Shared directory path; created if missing (default: {dir_help}; env: LANDROP_DIR)",
    )
    parser.add_argument(
        "--token",
        action=_TrackedStoreAction,
        default=None,
        help="Access token; randomly generated if omitted (env: LANDROP_TOKEN)",
    )
    parser.add_argument(
        "--ip",
        action=_TrackedStoreAction,
        default=None,
        help="LAN IPv4 address to advertise in URLs and QR codes (e.g. 192.168.1.50; env: LANDROP_IP)",
    )
    parser.add_argument(
        "--no-qr",
        action=_TrackedStoreTrueAction,
        default=False,
        help="Disable printing the terminal QR code on startup",
    )
    parser.add_argument(
        "--open",
        action=_TrackedStoreTrueAction,
        default=portable,
        help="Open the local web UI in the default browser after startup" + (" (default)" if portable else ""),
    )
    parser.add_argument(
        "--no-open",
        action=_TrackedStoreFalseAction,
        dest="open",
        default=argparse.SUPPRESS,
        help="Do not open the local web UI in the default browser",
    )
    parser.add_argument(
        "--read-only",
        action=_TrackedStoreTrueAction,
        default=False,
        help=(
            "Start in read-only sharing mode (block all uploads, edits, pins, and deletions; "
            "env: LANDROP_READ_ONLY)"
        ),
    )
    parser.add_argument(
        "--no-read-only",
        action=_TrackedStoreFalseAction,
        dest="read_only",
        default=argparse.SUPPRESS,
        help="Disable read-only mode (overrides LANDROP_READ_ONLY)",
    )
    return parser


def resolve_runtime_config(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    environ: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Resolve effective server options with precedence: CLI > env > defaults."""
    env = os.environ if environ is None else environ
    provided: set[str] = getattr(args, "_cli_provided", set())

    if "host" in provided:
        host = str(args.host)
    else:
        env_host = _read_env_str(env, "LANDROP_HOST")
        host = env_host if env_host is not None else DEFAULT_HOST

    if "port" in provided:
        port = int(args.port)
        auto_port_fallback = False
    else:
        env_port_raw = _read_env_str(env, "LANDROP_PORT")
        if env_port_raw is not None:
            try:
                port = int(env_port_raw)
            except ValueError:
                parser.error(
                    f"Invalid LANDROP_PORT value: {env_port_raw!r} (must be an integer between 0 and 65535)"
                )
            if not (0 <= port <= 65535):
                parser.error(
                    f"Invalid LANDROP_PORT value: {env_port_raw!r} (must be between 0 and 65535)"
                )
            auto_port_fallback = port == DEFAULT_PORT
        else:
            port = DEFAULT_PORT
            auto_port_fallback = True

    if not (0 <= port <= 65535):
        parser.error("--port must be between 0 and 65535")

    if "dir" in provided:
        shared_dir = str(args.dir)
    else:
        env_dir = _read_env_str(env, "LANDROP_DIR")
        shared_dir = env_dir if env_dir is not None else str(args.dir)

    if "token" in provided:
        token: str | None = args.token
    else:
        token = _read_env_str(env, "LANDROP_TOKEN")

    if token is not None and not token.strip():
        parser.error("--token must not be empty")

    selected_ip: str | None = None
    if "ip" in provided:
        if args.ip is not None:
            selected_ip = normalize_ipv4(args.ip)
            if selected_ip is None:
                parser.error(f"--ip must be a valid unicast IPv4 address, got: {args.ip!r}")
    else:
        env_ip = _read_env_str(env, "LANDROP_IP")
        if env_ip is not None:
            selected_ip = normalize_ipv4(env_ip)
            if selected_ip is None:
                parser.error(
                    f"LANDROP_IP must be a valid unicast IPv4 address, got: {env_ip!r}"
                )

    if "read_only" in provided:
        read_only = bool(args.read_only)
    else:
        env_read_only = _read_env_str(env, "LANDROP_READ_ONLY")
        read_only = (
            env_read_only.lower() in _TRUE_ENV_VALUES
            if env_read_only is not None
            else False
        )

    return {
        "host": host,
        "port": port,
        "auto_port_fallback": auto_port_fallback,
        "shared_dir": shared_dir,
        "token": token,
        "lan_ip": selected_ip,
        "read_only": read_only,
        "no_qr": bool(args.no_qr),
        "open": bool(args.open),
    }


def check_shared_directory(path: Path, *, read_only: bool) -> None:
    path.mkdir(parents=True, exist_ok=True)
    with os.scandir(path):
        pass
    if not read_only:
        with tempfile.TemporaryFile(dir=path, suffix=".part") as probe:
            probe.write(b"\0")


def main(argv: list[str] | None = None, *, portable_dir: Path | None = None) -> int:
    """Parse CLI arguments, start LanDropServer, and block until interrupted."""
    parser = build_parser(portable_dir=portable_dir)
    if portable_dir is not None:
        parser.prog = Path(sys.executable).name
    args = parser.parse_args(argv)
    config = resolve_runtime_config(parser, args)

    host = str(config["host"])
    port = int(config["port"])
    auto_port_fallback = bool(config["auto_port_fallback"])
    shared_path = Path(str(config["shared_dir"]))

    try:
        if shared_path.exists() and not shared_path.is_dir():
            raise NotADirectoryError("path exists and is not a directory")
        if portable_dir is not None:
            check_shared_directory(shared_path, read_only=bool(config["read_only"]))
    except OSError as exc:
        print(
            f"Error: cannot use shared directory '{shared_path}': {exc}. "
            "Choose a writable folder with --dir.",
            file=sys.stderr,
        )
        return 1

    try:
        server = create_server(
            host=host,
            port=port,
            shared_dir=shared_path,
            token=config["token"],
            lan_ip=config["lan_ip"],
            read_only=bool(config["read_only"]),
            auto_port_fallback=auto_port_fallback,
        )
    except OSError as exc:
        if auto_port_fallback and is_port_conflict(exc):
            print(
                f"Error starting server: port {port} and fallback ports up to "
                f"{min(65535, port + 20)} are unavailable ({exc})",
                file=sys.stderr,
            )
        else:
            print(
                f"Error starting server on {host}:{port}: {exc}",
                file=sys.stderr,
            )
        return 1

    bound_ip, actual_port = server.server_address
    local_ip = "127.0.0.1" if bound_ip == DEFAULT_HOST else bound_ip
    if bound_ip != DEFAULT_HOST and config["lan_ip"] is None:
        server.set_network_addresses(bound_ip, [bound_ip])
    lan_url = server.get_access_url()
    local_url = build_access_url(local_ip, actual_port, server.token)
    alt_ips = [ip for ip in server.lan_ips if ip != server.lan_ip]

    mode_label = (
        "READ-ONLY (uploads, edits, pins, and deletions blocked)"
        if server.read_only
        else "READ-WRITE"
    )
    print(f"LanDrop v{__version__} is running")
    if auto_port_fallback and actual_port != port:
        print(
            f"  Port Notice: Default port {port} is in use; automatically switched to port {actual_port}."
        )
    print(f"  Mode       : {mode_label}")
    print(f"  LAN URL    : {lan_url}")
    if alt_ips:
        print(f"  Other IPs  : {', '.join(alt_ips)}")
    print(f"  Local URL  : {local_url}")
    print(f"  Token      : {server.token}")
    print(f"  Shared Dir : {server.shared_dir}")
    if not config["no_qr"]:
        try:
            use_ascii = _should_use_ascii_qr()
            qr_output = render_terminal_qr(lan_url, ascii_only=use_ascii)
            print("\nScan QR code to connect:")
            try:
                print(qr_output)
            except UnicodeEncodeError:
                print(render_terminal_qr(lan_url, ascii_only=True))
        except ValueError as exc:
            print(f"  QR Notice  : {exc}")
    print("Press Ctrl+C to stop.", flush=True)

    server_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.2},
        daemon=True,
    )
    server_thread.start()

    browser_stop_event = threading.Event()
    if config["open"]:
        def _open_browser_later(url: str) -> None:
            if not browser_stop_event.wait(0.25):
                try:
                    webbrowser.open(url)
                except Exception:
                    pass

        threading.Thread(
            target=_open_browser_later,
            args=(local_url,),
            daemon=True,
        ).start()

    try:
        while server_thread.is_alive():
            server_thread.join(timeout=0.3)
    except KeyboardInterrupt:
        print("\nShutting down LanDrop...")
    finally:
        browser_stop_event.set()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5.0)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
