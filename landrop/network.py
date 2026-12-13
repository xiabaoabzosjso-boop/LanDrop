"""Network discovery and access URL helpers for LanDrop."""

from __future__ import annotations

import ipaddress
import socket
import urllib.parse


_NET_192_168 = ipaddress.IPv4Network("192.168.0.0/16")
_NET_10 = ipaddress.IPv4Network("10.0.0.0/8")
_NET_172_16 = ipaddress.IPv4Network("172.16.0.0/12")
_NET_PROXY_FAKE = ipaddress.IPv4Network("198.18.0.0/15")


def normalize_ipv4(ip: str) -> str | None:
    """Validate and normalize a unicast IPv4 address string, or return None."""
    if not isinstance(ip, str):
        return None
    stripped = ip.strip()
    if not stripped:
        return None
    try:
        addr = ipaddress.IPv4Address(stripped)
    except ipaddress.AddressValueError:
        return None
    if addr.is_unspecified or addr.is_multicast or str(addr) == "255.255.255.255":
        return None
    return str(addr)


def _is_usable_lan_ip(ip: str) -> bool:
    """Return True if *ip* is a usable non-loopback, non-link-local IPv4 address."""
    normalized = normalize_ipv4(ip)
    if normalized is None:
        return False
    addr = ipaddress.IPv4Address(normalized)
    return not addr.is_loopback and not addr.is_link_local


def _lan_ip_priority(addr: ipaddress.IPv4Address) -> int:
    """Return sorting priority (lower is better) for LAN reachability."""
    if addr in _NET_192_168:
        return 0
    if addr in _NET_10:
        return 1
    if addr in _NET_172_16:
        return 2
    if addr in _NET_PROXY_FAKE:
        return 5
    if addr.is_private:
        return 3
    return 4


def rank_lan_ips(ips: list[str]) -> list[str]:
    """Filter, deduplicate, and rank candidate LAN IPv4 addresses by usability."""
    unique_usable: list[str] = []
    seen: set[str] = set()
    for raw_ip in ips:
        if not _is_usable_lan_ip(raw_ip):
            continue
        canonical = str(ipaddress.IPv4Address(raw_ip.strip()))
        if canonical not in seen:
            seen.add(canonical)
            unique_usable.append(canonical)

    if not unique_usable:
        return ["127.0.0.1"]

    unique_usable.sort(key=lambda ip: _lan_ip_priority(ipaddress.IPv4Address(ip)))
    return unique_usable


def _probe_udp_route_ip() -> str | None:
    """Probe the outbound LAN IPv4 address via UDP connect without sending packets."""
    for target in (("8.8.8.8", 80), ("10.255.255.255", 1)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(target)
                ip = sock.getsockname()[0]
                if _is_usable_lan_ip(ip):
                    return ip
        except OSError:
            continue
    return None


def list_lan_ips() -> list[str]:
    """Collect and rank host LAN IPv4 candidates, falling back to ['127.0.0.1']."""
    candidates: list[str] = []
    udp_ip = _probe_udp_route_ip()
    if udp_ip is not None:
        candidates.append(udp_ip)
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        for info in infos:
            candidates.append(info[4][0])
    except OSError:
        pass
    return rank_lan_ips(candidates)


def get_lan_ip() -> str:
    """Detect the host's primary LAN IPv4 address, falling back to 127.0.0.1."""
    return list_lan_ips()[0]


def build_access_url(ip: str, port: int, token: str) -> str:
    """Build the browser access URL with a URL-encoded token query parameter."""
    encoded_token = urllib.parse.quote(token, safe="")
    return f"http://{ip}:{port}/?token={encoded_token}"
