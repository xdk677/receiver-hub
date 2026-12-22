import zlib
import socket
from types import SimpleNamespace
from serial_lan_bridge.protocol import evidence_score
from serial_lan_bridge.service import BridgeTiming
import serial_lan_bridge.service as service
import pytest


def checksum(data):
    return zlib.crc32(data, 0xFFFFFFFF) ^ 0xFFFFFFFF


def test_noise_and_ascii():
    assert evidence_score(b"<OK\r\n$BDVER,xxx\r\n") == 0
    body = b"BESTPOSA,COM1,0;SOL_COMPUTED,SINGLE"
    raw = b"#" + body + b"*%08X\r\n" % checksum(body)
    assert evidence_score(raw) >= 32 and not evidence_score(raw[:-4])


def test_capture_extended_and_interrupt(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(service.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(service.time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))
    frame = b"\xaa\x44\x12\x1c" + bytes(4) + (1200).to_bytes(2, "little") + bytes(1218)
    frame += checksum(frame).to_bytes(4, "little")

    class Serial:
        parts = [(0.17, frame[:300]), (0.26, frame[300:])]

        @property
        def in_waiting(self):
            return len(self.parts[0][1]) if self.parts and clock[0] >= self.parts[0][0] else 0

        def read(self, n):
            return self.parts.pop(0)[1]

    obj = SimpleNamespace(
        _serial=Serial(),
        _clients={},
        _stop_event=SimpleNamespace(is_set=lambda: False),
        _timing=BridgeTiming(),
        _current_baud=115200,
    )
    cls = service.DeviceBridge
    assert cls._capture_serial(obj, 0.18) == frame
    a, b = socket.socketpair()
    with a, b:
        b.sendall(b"request")
        obj._clients[a] = None
        with pytest.raises(InterruptedError):
            cls._capture_serial(obj, 0.18)
        assert a.recv(7) == b"request"
