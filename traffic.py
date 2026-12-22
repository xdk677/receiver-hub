"""Incremental frame statistics. Keep only incomplete bytes and 15 s of counters."""

import json
import re
import time
from collections import Counter, deque
from pathlib import Path

from deployment import SITE
from serial_lan_bridge.protocol import _binary_frame_count, _rtcm_frame_count

PACKAGE = Path(
    SITE.get("analysis_dir")
    or Path.home() / "Desktop" / "自制小工具" / "KB-00115_01_数据分析应用包"
)
ANALYZER = PACKAGE / "msg_ana_multi_process.exe"


def load_catalog():
    try:
        table = PACKAGE / "_internal" / "msg_field_tables.json"
        messages = json.loads(table.read_text(encoding="utf-8-sig"))["messages"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}, set()
    names = {}
    for name, row in messages.items():
        head = row["head_type"]
        if head in ("long", "short"):
            prefix = "标准 " if head == "long" else "短帧 "
            names[prefix + str(row["msg_id"])] = name
    return names, set(messages)


BINARY_NAMES, NAMES = load_catalog()


def message_label(name):
    if name in BINARY_NAMES:
        return BINARY_NAMES[name]
    if name in NAMES:
        return name
    if name.endswith("A") and name[:-1] in NAMES:
        return name[:-1]
    if (
        len(name) >= 5
        and name[:2] in ("GP", "GN", "GL", "GB", "BD", "GA", "GQ", "GI")
        and name[2:] in NAMES
    ):
        return name[2:]
    return ""


START = re.compile(rb"\xaa\x44[\x12\x13]|\xd3[\x00-\x03]|[$#%][A-Za-z]")
TEXT = re.compile(rb"[$#%]([A-Za-z][A-Za-z0-9_]{1,35})[,;][ -~]*\r?\n")


class Traffic:
    def __init__(self):
        self.buffer = b""
        self.started = time.monotonic()
        self.buckets = deque()
        self.chunks = deque()
        self.retained = 0

    def feed(self, data):
        now = time.monotonic()
        self.chunks.append((now, data))
        self.retained += len(data)
        if not self.buckets or now - self.buckets[-1][0] >= 0.5:
            self.buckets.append((now, Counter(), Counter()))
        _, counts, sizes = self.buckets[-1]
        buf = self.buffer + data
        pos = 0
        while pos < len(buf):
            found = START.search(buf, pos)
            if not found:
                # Save a possible partial preamble.
                keep = max(pos, len(buf) - 2)
                if keep > pos:
                    sizes["未识别"] += keep - pos
                pos = keep
                break
            start = found.start()
            if start > pos:
                sizes["未识别"] += start - pos
            pos = start
            if buf[pos] == 170:
                if len(buf) - pos < 12:
                    break
                short = buf[pos + 2] == 19
                header = 12 if short else buf[pos + 3]
                if not short and not 20 <= header <= 64:
                    sizes["未识别"] += 1
                    pos += 1
                    continue
                length = (
                    buf[pos + 3] if short else int.from_bytes(buf[pos + 8 : pos + 10], "little")
                )
                end = pos + header + length + 4
                if end > len(buf):
                    break
                number = int.from_bytes(buf[pos + 4 : pos + 6], "little")
                name = ("短帧 " if short else "标准 ") + str(number)
                if not _binary_frame_count(buf[pos:end]):
                    name = "校验失败"
            elif buf[pos] == 211:
                if len(buf) - pos < 6:
                    break
                end = pos + 6 + int.from_bytes(buf[pos + 1 : pos + 3], "big")
                if end > len(buf):
                    break
                name = "RTCM " + str(int.from_bytes(buf[pos + 3 : pos + 5], "big") >> 4)
                if not _rtcm_frame_count(buf[pos:end]):
                    name = "校验失败"
            else:
                raw = buf[pos : pos + 16384]
                match = TEXT.match(raw)
                if not match:
                    if len(raw) < 16384 and re.fullmatch(rb"[ -~]*\r?", raw):
                        break
                    sizes["未识别"] += 1
                    pos += 1
                    continue
                end = pos + match.end()
                name = match[1].decode("ascii")
            if name == "校验失败":
                end = pos + 1
            counts[name] += 1
            sizes[name] += end - pos
            pos = end
        self.buffer = buf[pos:]
        self._expire(now)

    def _expire(self, now):
        while self.chunks and (
            now - self.chunks[0][0] >= 15
            or self.retained > 2 * 1024 * 1024
            or len(self.chunks) > 4096
        ):
            self.retained -= len(self.chunks.popleft()[1])
        while self.buckets and now - self.buckets[0][0] >= 15:
            self.buckets.popleft()

    def sample(self):
        self._expire(time.monotonic())
        return b"".join(chunk for _, chunk in self.chunks)

    def rows(self):
        now = time.monotonic()
        self._expire(now)
        counts, sizes = Counter(), Counter()
        for _, frames, volumes in self.buckets:
            counts.update(frames)
            sizes.update(volumes)
        duration = min(15, max(1, now - self.started))
        total = sum(sizes.values())
        return [
            dict(
                name=name,
                label=message_label(name),
                count=counts[name],
                bytes=size,
                hz=round(counts[name] / duration, 1),
                speed=round(size / duration),
                percent=round(100 * size / total, 1),
            )
            for name, size in sizes.most_common()
        ]
