"""Local address helpers for displaying usable LAN endpoints."""

from __future__ import annotations

import socket
import time

from .models import DeviceProfile

_ADDRESS_CACHE: tuple[float, tuple[str, ...]] = (0.0, ())


def local_ipv4_addresses() -> tuple[str, ...]:
    """Return unique local IPv4 addresses, preferring reachable non-loopback IPs."""
    global _ADDRESS_CACHE
    now = time.monotonic()
    if now - _ADDRESS_CACHE[0] < 5.0:
        return _ADDRESS_CACHE[1]

    found: list[str] = []

    def add(address: str) -> None:
        if address and address not in found:
            found.append(address)

    try:
        for address in socket.gethostbyname_ex(socket.gethostname())[2]:
            add(address)
    except OSError:
        pass

    # Connecting a UDP socket selects the preferred route without sending a packet.
    for target in (("192.0.2.1", 9), ("8.8.8.8", 53)):
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(target)
            add(str(probe.getsockname()[0]))
        except OSError:
            pass
        finally:
            probe.close()

    def priority(address: str) -> tuple[int, int, str]:
        if address.startswith("192.168."):
            rank = 0
        elif address.startswith("10."):
            rank = 1
        elif address.startswith("172."):
            rank = 2
        elif address.startswith("169.254."):
            rank = 9
        else:
            rank = 5
        return rank, found.index(address), address

    non_loopback = sorted(
        (address for address in found if not address.startswith("127.")),
        key=priority,
    )
    loopback = [address for address in found if address.startswith("127.")]
    if not loopback:
        loopback = ["127.0.0.1"]
    result = tuple(non_loopback + loopback)
    _ADDRESS_CACHE = (now, result)
    return result


def bind_host_choices() -> tuple[str, ...]:
    return ("0.0.0.0", *local_ipv4_addresses())


def accessible_endpoints(profile: DeviceProfile, actual_port: int | None = None) -> str:
    """Describe the addresses a remote TCP client can use."""
    port = profile.tcp_port if actual_port is None else actual_port
    host = profile.bind_host.strip()
    if host in {"0.0.0.0", "::", ""}:
        addresses = [
            address for address in local_ipv4_addresses() if not address.startswith("127.")
        ]
        if not addresses:
            addresses = ["127.0.0.1"]
        return "  ".join(f"{address}:{port}" for address in addresses)
    return f"{host}:{port}"
