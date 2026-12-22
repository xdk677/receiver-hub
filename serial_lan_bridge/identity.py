"""Idle management queries over the existing upstream connection."""

import socket
import time

from .protocol import QUERY_COMMANDS, parse_board_identity, parse_version, query_frame


def read_identity(stream, kind="all", timeout=1.6):
    """Run only while the caller owns the socket. Preserve the socket mode."""
    if kind not in ("all", "version", "board"):
        raise ValueError("不支持的设备查询")
    prior = stream.gettimeout()
    result = {}
    try:
        for command in ("version", "board") if kind == "all" else (kind,):
            stream.settimeout(timeout)
            stream.sendall(query_frame(QUERY_COMMANDS[command]))
            deadline = time.monotonic() + timeout
            raw = bytearray()
            while (remaining := deadline - time.monotonic()) > 0:
                stream.settimeout(remaining)
                try:
                    data = stream.recv(32768)
                except socket.timeout:
                    break
                if not data:
                    raise ConnectionError("查询过程中上游断开")
                raw.extend(data)
                if len(raw) > 131072:
                    del raw[:-65536]
                if command == "version":
                    version = parse_version(raw)
                    if version:
                        result["version"] = version
                        break
                else:
                    end = max(raw.rfind(b"\r"), raw.rfind(b"\n"))
                    if end < 0:
                        continue
                    identity = parse_board_identity(raw[: end + 1])
                    for field, value in vars(identity).items():
                        if value:
                            result[field] = value
                    if identity.complete:
                        break
                    if identity.batch_num:
                        deadline = min(deadline, time.monotonic() + 0.15)
        # Consume a delayed prompt while new clients are still in the listen backlog.
        until = time.monotonic() + 0.18
        while (remaining := until - time.monotonic()) > 0:
            stream.settimeout(min(remaining, 0.08))
            try:
                if not stream.recv(32768):
                    break
            except socket.timeout:
                break
        return result
    finally:
        stream.settimeout(prior)
