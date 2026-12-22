"""Read-only protocol recognition used by status queries and baud adaptation."""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass

QUERY_COMMANDS = {
    "version": b"LOG VERSION",
    "board": b"SETBOARDINFO",
}

_BDVER_PATTERN = re.compile(r"\$BDVER,(?P<version>[^,\r\n*]+)(?:,[^\r\n*]*)?\*[0-9A-Fa-f]{2}")
_BOARD_PATTERNS = {
    "board_hw_type": re.compile(
        r"(?:Board\s+HW\s+Type|BoardHWType)\s*:\s*([^\r\n*]+)", re.IGNORECASE
    ),
    "batch_num": re.compile(
        r"\b(?:BatchNum|Batch\s+Num(?:ber)?|SN|S/N|Serial\s+Number)\s*[:=][ \t]*([A-Za-z0-9_.-]+)",
        re.IGNORECASE,
    ),
    "factory_type": re.compile(r"(?:FactoryType|Factory\s+Type)\s*:\s*([^\r\n*]+)", re.IGNORECASE),
}


@dataclass(frozen=True)
class BoardIdentity:
    board_hw_type: str | None = None
    batch_num: str | None = None
    factory_type: str | None = None

    @property
    def complete(self) -> bool:
        return bool(self.board_hw_type and self.batch_num and self.factory_type)


def query_frame(command: bytes) -> bytes:
    """Build the same command envelope used by the device's documented clients."""
    return b"\r\n" + command + b"\r\n"


def parse_version(data: bytes | str) -> str | None:
    """Extract the first firmware identifier from a $BDVER response."""
    text = data.decode("latin-1", errors="ignore") if isinstance(data, (bytes, bytearray)) else data
    match = _BDVER_PATTERN.search(text)
    return match.group("version").strip() if match else None


def parse_board_identity(data: bytes | str) -> BoardIdentity:
    """Extract available identity fields from SETBOARDINFO output."""
    text = data.decode("latin-1", errors="ignore") if isinstance(data, (bytes, bytearray)) else data
    values: dict[str, str | None] = {}
    for field, pattern in _BOARD_PATTERNS.items():
        match = pattern.search(text)
        values[field] = match.group(1).strip() if match else None
    return BoardIdentity(**values)


def _nmea_frame_count(data: bytes) -> int:
    count = 0
    position = 0
    while True:
        start = data.find(b"$", position)
        if start < 0:
            break
        star = data.find(b"*", start + 1, min(len(data), start + 160))
        if star < 0 or star + 2 >= len(data):
            position = start + 1
            continue
        body = data[start + 1 : star]
        checksum_text = data[star + 1 : star + 3]
        if (
            not body
            or any(value < 0x20 or value > 0x7E for value in body)
            or not re.fullmatch(rb"[0-9A-Fa-f]{2}", checksum_text)
        ):
            position = start + 1
            continue
        checksum = 0
        for value in body:
            checksum ^= value
        if checksum == int(checksum_text, 16):
            count += 1
            position = star + 3
        else:
            position = start + 1
    return count


def _crc24q(data: bytes) -> int:
    polynomial = 0x1864CFB
    crc = 0
    for value in data:
        crc ^= value << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= polynomial
    return crc & 0xFFFFFF


def _rtcm_frame_count(data: bytes) -> int:
    count = 0
    position = 0
    while True:
        start = data.find(b"\xd3", position)
        if start < 0 or start + 6 > len(data):
            break
        if data[start + 1] & 0xFC:
            position = start + 1
            continue
        length = ((data[start + 1] & 0x03) << 8) | data[start + 2]
        end = start + 3 + length + 3
        if end > len(data):
            position = start + 1
            continue
        expected = int.from_bytes(data[end - 3 : end], "big")
        if _crc24q(data[start : end - 3]) == expected:
            count += 1
            position = end
        else:
            position = start + 1
    return count


def _binary_frame_count(data: bytes) -> int:
    """ByNav standard and short frames, reflected CRC32 with zero initial state."""
    pos = count = 0
    while (start := data.find(b"\xaa\x44", pos)) >= 0:
        pos = start + 2
        if start + 12 > len(data):
            break
        kind = data[start + 2]
        if kind == 0x12:
            header = data[start + 3]
            if not 20 <= header <= 64:
                continue
            size = int.from_bytes(data[start + 8 : start + 10], "little")
        elif kind == 0x13:
            header, size = 12, data[start + 3]
        else:
            continue
        end = start + header + size
        if end + 4 > len(data):
            continue
        crc = zlib.crc32(data[start:end], 0xFFFFFFFF) ^ 0xFFFFFFFF
        if crc == int.from_bytes(data[end : end + 4], "little"):
            count += 1
            pos = end + 4
    return count


def evidence_score(data: bytes) -> int:
    """Score complete GNSS frames and explicit receiver responses."""
    if not data:
        return 0
    score = _nmea_frame_count(data) * 32
    score += _rtcm_frame_count(data) * 32

    for m in re.finditer(rb"[#%]([A-Za-z][ -)+-~]{2,16384})\*([0-9a-fA-F]{8})", data):
        if zlib.crc32(m[1], 0xFFFFFFFF) ^ 0xFFFFFFFF == int(m[2], 16):
            score += 32
    return score + 32 * _binary_frame_count(data)


def incomplete_frame(data: bytes) -> int:
    """Expected remaining octets at a dwell boundary. Never counts as evidence."""
    i = data.rfind(b"\xaa\x44")
    if i >= 0:
        b = data[i:]
        if len(b) < 4:
            return 32
        if b[2] == 0x12 and 20 <= b[3] <= 64:
            if len(b) < 10:
                return 32
            return max(0, b[3] + int.from_bytes(b[8:10], "little") + 4 - len(b))
        if b[2] == 0x13:
            return max(0, 16 + b[3] - len(b))
    for m in re.finditer(rb"\xd3[\x00-\x03]", data[-1029:]):
        b = data[-1029:][m.start() :]
        if len(b) < 3:
            return 32
        need = 6 + int.from_bytes(b[1:3], "big") - len(b)
        if need > 0:
            return need
    if re.search(rb"[$#%][A-Za-z]{2,}[ -~]{0,2048}$", data[-2052:]):
        return 256
    return 0
