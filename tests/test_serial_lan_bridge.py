from __future__ import annotations

import socket
import threading
import time
from collections import defaultdict

import pytest

from serial_lan_bridge.config import ConfigStore
from serial_lan_bridge.models import DEVICE_KIND_TCP, DeviceProfile
from serial_lan_bridge.protocol import (
    evidence_score,
    parse_board_identity,
    parse_version,
)
from serial_lan_bridge.runtime_logging import RuntimeFileLogger
from serial_lan_bridge.service import BridgeTiming, DeviceBridge
from serial_lan_bridge.tcp_relay import TcpRelayBridge, TcpRelayTiming


def wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not met before timeout")


def free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def recv_exact(client: socket.socket, size: int, timeout=2.0) -> bytes:
    client.settimeout(timeout)
    result = bytearray()
    while len(result) < size:
        chunk = client.recv(size - len(result))
        if not chunk:
            break
        result.extend(chunk)
    return bytes(result)


class QueueSerial:
    def __init__(self, baudrate: int):
        self._baudrate = baudrate
        self.queues: dict[int, bytearray] = defaultdict(bytearray)
        self.writes: list[tuple[int, bytes]] = []
        self.write_handler = None
        self.closed = False

    @property
    def in_waiting(self) -> int:
        return len(self.queues[self._baudrate])

    @property
    def baudrate(self) -> int:
        return self._baudrate

    @baudrate.setter
    def baudrate(self, value: int) -> None:
        self._baudrate = int(value)

    def push(self, data: bytes, baudrate: int | None = None) -> None:
        self.queues[self._baudrate if baudrate is None else baudrate].extend(data)

    def read(self, size: int = 1) -> bytes:
        queue = self.queues[self._baudrate]
        data = bytes(queue[:size])
        del queue[:size]
        return data

    def write(self, data: bytes) -> int:
        copied = bytes(data)
        self.writes.append((self._baudrate, copied))
        if self.write_handler is not None:
            self.write_handler(self, self._baudrate, copied)
        return len(copied)

    def reset_input_buffer(self) -> None:
        self.queues[self._baudrate].clear()

    def close(self) -> None:
        self.closed = True


class FragmentedQueryTailSerial(QueueSerial):
    """Queues the board response tail in the same read as its final identity line."""

    def __init__(self, baudrate: int):
        super().__init__(baudrate)
        self._tail_queued = False

    def write(self, data: bytes) -> int:
        written = super().write(data)
        if b"SETBOARDINFO" in data and not self._tail_queued:
            self.push(
                b"Board HW Type: M2_1\r\nBatchNum: A12345678901\r\nFactoryType: M21PN\r\n",
                baudrate=self.baudrate,
            )
        return written

    def read(self, size: int = 1) -> bytes:
        data = super().read(size)
        if b"FactoryType:" in data and not self._tail_queued:
            self._tail_queued = True
            self.push(b"<OK\r\n", baudrate=self.baudrate)
        return data


class EchoTcpServer:
    """Small upstream TCP server used to test transparent network relay."""

    def __init__(self, port: int = 0):
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", port))
        self._listener.listen(16)
        self._listener.settimeout(0.05)
        self.port = int(self._listener.getsockname()[1])
        self._running = threading.Event()
        self._running.set()
        self._lock = threading.Lock()
        self._connections: set[socket.socket] = set()
        self._threads: list[threading.Thread] = []
        self.accepted = 0
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def _accept_loop(self):
        while self._running.is_set():
            try:
                connection, _address = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self._connections.add(connection)
                self.accepted += 1
            thread = threading.Thread(
                target=self._echo_loop,
                args=(connection,),
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def _echo_loop(self, connection):
        try:
            while self._running.is_set():
                data = connection.recv(256 * 1024)
                if not data:
                    break
                connection.sendall(data)
        except OSError:
            pass
        finally:
            with self._lock:
                self._connections.discard(connection)
            try:
                connection.close()
            except OSError:
                pass

    def broadcast(self, data: bytes) -> None:
        with self._lock:
            connections = tuple(self._connections)
        for connection in connections:
            connection.sendall(data)

    def close_connections(self) -> None:
        with self._lock:
            connections = tuple(self._connections)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()

    def stop(self) -> None:
        self._running.clear()
        try:
            self._listener.close()
        except OSError:
            pass
        self.close_connections()
        self._accept_thread.join(timeout=1)
        for thread in self._threads:
            thread.join(timeout=1)


def make_profile(**changes) -> DeviceProfile:
    values = {
        "id": "device-1",
        "name": "GNSS",
        "serial_port": "COM12",
        "baudrate": 921600,
        "bind_host": "127.0.0.1",
        "tcp_port": free_tcp_port(),
        "enabled": True,
        "auto_baud": False,
        "auto_query": False,
        "baud_candidates": (9600, 115200, 921600),
    }
    values.update(changes)
    return DeviceProfile(**values)


def test_exact_bytes_are_mirrored_in_both_directions() -> None:
    profile = make_profile(auto_baud=False, auto_query=False)
    serial_port = QueueSerial(profile.baudrate)
    bridge = DeviceBridge(
        profile,
        serial_factory=lambda _port, _baud: serial_port,
        timing=BridgeTiming(baud_scan_idle=60),
    )
    bridge.start()
    try:
        wait_for(lambda: bridge.snapshot().status == "waiting")
        with socket.create_connection((profile.bind_host, profile.tcp_port), timeout=2) as client:
            wait_for(lambda: bridge.snapshot().client_count == 1)
            serial_payload = b"\x00\xff\xaaD\x12$BDVER,raw\r\nwithout-changes\x80"
            serial_port.push(serial_payload)
            assert recv_exact(client, len(serial_payload)) == serial_payload

            tcp_payload = b"\r\n\x00binary client payload\xff\x10"
            client.sendall(tcp_payload)
            wait_for(lambda: bool(serial_port.writes) and serial_port.writes[-1][1] == tcp_payload)
            assert serial_port.writes[-1][1] == tcp_payload
            assert bridge.snapshot().serial_to_tcp_bytes == len(serial_payload)
            assert bridge.snapshot().tcp_to_serial_bytes == len(tcp_payload)
    finally:
        bridge.stop()


def test_large_tcp_burst_is_paced_without_loss_or_duplication() -> None:
    profile = make_profile(auto_baud=False, auto_query=False, baudrate=115200)
    serial_port = QueueSerial(profile.baudrate)
    bridge = DeviceBridge(
        profile,
        serial_factory=lambda _port, _baud: serial_port,
        timing=BridgeTiming(
            baud_scan_idle=60,
            serial_input_limit=2048,
        ),
    )
    payload = bytes(range(256)) * 128
    bridge.start()
    try:
        wait_for(lambda: bridge.snapshot().status == "waiting")
        with socket.create_connection((profile.bind_host, profile.tcp_port), timeout=2) as client:
            client.sendall(payload)
            wait_for(
                lambda: sum(len(data) for _baud, data in serial_port.writes) == len(payload),
                timeout=4,
            )
        written = b"".join(data for _baud, data in serial_port.writes)
        assert written == payload
        assert bridge.snapshot().tcp_to_serial_bytes == len(payload)
    finally:
        bridge.stop()


def test_tcp_relay_is_raw_bidirectional_and_logs_no_transfer_data() -> None:
    upstream = EchoTcpServer()
    profile = make_profile(
        kind=DEVICE_KIND_TCP,
        serial_port="",
        baudrate=0,
        remote_host="127.0.0.1",
        remote_port=upstream.port,
        bind_host="127.0.0.1",
        tcp_port=free_tcp_port(),
        auto_baud=False,
        auto_query=False,
    )
    logs: list[tuple[str, str]] = []
    bridge = TcpRelayBridge(
        profile,
        on_log=lambda level, message: logs.append((level, message)),
        timing=TcpRelayTiming(socket_poll=0.002),
    )
    bridge.start()
    try:
        wait_for(lambda: bridge.snapshot().status == "online")
        baseline = len(logs)
        with socket.create_connection((profile.bind_host, profile.tcp_port), timeout=2) as client:
            wait_for(lambda: bridge.snapshot().client_count == 1)
            local_payload = b"\x00LOCAL\xff\r\nraw"
            client.sendall(local_payload)
            assert recv_exact(client, len(local_payload)) == local_payload
            wait_for(lambda: upstream.accepted == 1)

            remote_payload = b"\xaaREMOTE-broadcast\x00"
            upstream.broadcast(remote_payload)
            assert recv_exact(client, len(remote_payload)) == remote_payload

            assert bridge.snapshot().tcp_to_serial_bytes == len(local_payload)
            assert bridge.snapshot().serial_to_tcp_bytes == len(local_payload) + len(remote_payload)
        wait_for(lambda: bridge.snapshot().client_count == 0)
        assert len(logs) == baseline
        assert all(
            b"LOCAL" not in message.encode("utf-8", errors="ignore")
            and "REMOTE-broadcast" not in message
            for _level, message in logs
        )
    finally:
        bridge.stop()
        upstream.stop()


def test_tcp_relay_reconnects_upstream_without_dropping_local_client() -> None:
    upstream = EchoTcpServer()
    profile = make_profile(
        kind=DEVICE_KIND_TCP,
        serial_port="",
        baudrate=0,
        remote_host="127.0.0.1",
        remote_port=upstream.port,
        bind_host="127.0.0.1",
        tcp_port=free_tcp_port(),
        auto_baud=False,
        auto_query=False,
    )
    bridge = TcpRelayBridge(
        profile,
        timing=TcpRelayTiming(
            socket_poll=0.002,
            upstream_retry_initial=0.02,
            upstream_retry_max=0.05,
        ),
    )
    bridge.start()
    try:
        wait_for(lambda: bridge.snapshot().status == "online")
        with socket.create_connection((profile.bind_host, profile.tcp_port), timeout=2) as client:
            wait_for(lambda: bridge.snapshot().client_count == 1)
            first_payload = b"before-reconnect"
            client.sendall(first_payload)
            assert recv_exact(client, len(first_payload)) == first_payload

            upstream.close_connections()
            wait_for(lambda: upstream.accepted >= 2, timeout=4)
            wait_for(lambda: bridge.snapshot().status == "online")

            second_payload = b"after-reconnect"
            client.sendall(second_payload)
            assert recv_exact(client, len(second_payload)) == second_payload
            assert bridge.snapshot().client_count == 1
    finally:
        bridge.stop()
        upstream.stop()


def test_tcp_relay_queues_local_data_until_upstream_becomes_available() -> None:
    upstream_port = free_tcp_port()
    profile = make_profile(
        kind=DEVICE_KIND_TCP,
        serial_port="",
        baudrate=0,
        remote_host="127.0.0.1",
        remote_port=upstream_port,
        bind_host="127.0.0.1",
        tcp_port=free_tcp_port(),
        auto_baud=False,
        auto_query=False,
    )
    bridge = TcpRelayBridge(
        profile,
        timing=TcpRelayTiming(
            socket_poll=0.002,
            upstream_retry_initial=0.02,
            upstream_retry_max=0.05,
        ),
    )
    upstream = None
    bridge.start()
    try:
        wait_for(lambda: bridge.snapshot().status == "waiting")
        with socket.create_connection((profile.bind_host, profile.tcp_port), timeout=2) as client:
            payload = b"queued-before-upstream"
            client.sendall(payload)
            upstream = EchoTcpServer(port=upstream_port)
            wait_for(lambda: bridge.snapshot().status == "online", timeout=4)
            assert recv_exact(client, len(payload)) == payload
    finally:
        bridge.stop()
        if upstream is not None:
            upstream.stop()


def test_repeated_client_reconnects_do_not_leave_stale_clients() -> None:
    profile = make_profile(auto_baud=False, auto_query=False)
    serial_port = QueueSerial(profile.baudrate)
    bridge = DeviceBridge(
        profile,
        serial_factory=lambda _port, _baud: serial_port,
        timing=BridgeTiming(socket_poll=0.002, baud_scan_idle=60),
    )
    bridge.start()
    try:
        wait_for(lambda: bridge.snapshot().status == "waiting")
        for index in range(30):
            payload = f"cycle-{index:02d}".encode("ascii")
            with socket.create_connection(
                (profile.bind_host, profile.tcp_port), timeout=2
            ) as client:
                wait_for(lambda: bridge.snapshot().client_count == 1)
                serial_port.push(payload)
                assert recv_exact(client, len(payload)) == payload
            wait_for(lambda: bridge.snapshot().client_count == 0)
        assert len(bridge._clients) == 0
        assert bridge.snapshot().status in {"waiting", "online"}
    finally:
        bridge.stop()


def test_routine_client_traffic_is_not_written_to_key_log() -> None:
    profile = make_profile(auto_baud=False, auto_query=False)
    serial_port = QueueSerial(profile.baudrate)
    logs: list[tuple[str, str]] = []
    bridge = DeviceBridge(
        profile,
        serial_factory=lambda _port, _baud: serial_port,
        on_log=lambda level, message: logs.append((level, message)),
        timing=BridgeTiming(socket_poll=0.002, baud_scan_idle=60),
    )
    bridge.start()
    try:
        wait_for(lambda: bridge.snapshot().status == "waiting")
        baseline = len(logs)
        with socket.create_connection((profile.bind_host, profile.tcp_port), timeout=2) as client:
            wait_for(lambda: bridge.snapshot().client_count == 1)
            payload = b"payload-that-must-not-appear-in-log"
            client.sendall(payload)
            serial_port.push(payload)
            assert recv_exact(client, len(payload)) == payload
        wait_for(lambda: bridge.snapshot().client_count == 0)
        assert len(logs) == baseline
        assert all("payload-that-must-not-appear" not in message for _level, message in logs)
    finally:
        bridge.stop()


def test_passive_baud_scan_switches_rate_and_forwards_captured_bytes() -> None:
    profile = make_profile(
        baudrate=9600,
        auto_baud=True,
        auto_query=False,
        baud_candidates=(9600, 115200),
    )
    serial_port = QueueSerial(profile.baudrate)
    bridge = DeviceBridge(
        profile,
        serial_factory=lambda _port, _baud: serial_port,
        timing=BridgeTiming(
            baud_scan_idle=0.04,
            baud_scan_interval=0.05,
            baud_scan_window=0.05,
            baud_scan_rounds=2,
        ),
    )
    bridge.start()
    try:
        wait_for(lambda: bridge.snapshot().status == "waiting")
        valid_nmea = b"$BDVER,V9.01,20261217*5F\r\n"
        # Correct checksum is inserted by computing it instead of depending on
        # this hand-written text.
        body = valid_nmea[1 : valid_nmea.index(b"*")]
        checksum = 0
        for value in body:
            checksum ^= value
        valid_nmea = b"$" + body + f"*{checksum:02X}\r\n".encode("ascii")
        with socket.create_connection((profile.bind_host, profile.tcp_port), timeout=2) as client:
            wait_for(lambda: bridge.snapshot().client_count == 1)
            serial_port.push(valid_nmea, baudrate=115200)
            assert recv_exact(client, len(valid_nmea)) == valid_nmea
        wait_for(lambda: bridge.snapshot().baudrate == 115200)
        assert serial_port.baudrate == 115200
    finally:
        bridge.stop()


def test_query_discovers_baud_and_parses_version_and_board_info() -> None:
    profile = make_profile(
        baudrate=9600,
        auto_baud=True,
        auto_query=True,
        baud_candidates=(9600, 115200),
    )
    serial_port = QueueSerial(profile.baudrate)
    responses = {
        b"LOG VERSION": b"noise\r\n$BDVER,V8.06_TEST,20261217*00\r\n<OK\r\n",
        b"SETBOARDINFO": (
            b"Board HW Type: M2_1\r\nBatchNum:      BE2526101302\r\nFactoryType:   M21PN\r\n"
        ),
    }

    def answer(_port, baud, frame):
        if baud != 115200:
            return
        for command, response in responses.items():
            if command in frame:
                serial_port.push(response, baudrate=115200)

    serial_port.write_handler = answer
    bridge = DeviceBridge(
        profile,
        serial_factory=lambda _port, _baud: serial_port,
        timing=BridgeTiming(query_timeout=0.08, baud_scan_idle=60, startup_grace=0),
    )
    bridge.start()
    try:
        wait_for(
            lambda: (
                bridge.snapshot().status == "online" and bridge.snapshot().factory_type == "M21PN"
            )
        )
        snapshot = bridge.snapshot()
        assert snapshot.baudrate == 115200
        assert snapshot.version == "V8.06_TEST"
        assert snapshot.board_hw_type == "M2_1"
        assert snapshot.batch_num == "BE2526101302"
        assert snapshot.factory_type == "M21PN"
    finally:
        bridge.stop()


def test_manual_query_waits_until_stream_clients_disconnect() -> None:
    profile = make_profile(auto_baud=False, auto_query=False)
    serial_port = QueueSerial(profile.baudrate)
    serial_port.write_handler = lambda port, baud, _frame: port.push(
        b"\r\n$BDVER,V1.0_TEST*00\r\n", baud
    )
    bridge = DeviceBridge(
        profile,
        serial_factory=lambda _port, _baud: serial_port,
        timing=BridgeTiming(query_timeout=0.08, baud_scan_idle=60, startup_grace=0),
    )
    bridge.start()
    try:
        wait_for(lambda: bridge.snapshot().status == "waiting")
        with socket.create_connection((profile.bind_host, profile.tcp_port), timeout=2):
            wait_for(lambda: bridge.snapshot().client_count == 1)
            bridge.request_query("version")
            time.sleep(0.15)
            assert serial_port.writes == []

        wait_for(lambda: bridge.snapshot().version == "V1.0_TEST")
        assert len(serial_port.writes) == 1
        assert b"LOG VERSION" in serial_port.writes[0][1]
    finally:
        bridge.stop()


def test_fragmented_query_response_tail_never_leaks_to_new_client() -> None:
    profile = make_profile(
        baudrate=921600,
        auto_baud=False,
        auto_query=True,
    )
    serial_port = FragmentedQueryTailSerial(profile.baudrate)
    serial_port.write_handler = lambda port, baud, frame: (
        port.push(b"$BDVER,V2.0_TEST*00\r\n", baud) if b"LOG VERSION" in frame else None
    )
    bridge = DeviceBridge(
        profile,
        serial_factory=lambda _port, _baud: serial_port,
        timing=BridgeTiming(query_timeout=0.08, baud_scan_idle=60, startup_grace=0),
    )
    bridge.start()
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        deadline = time.monotonic() + 2.0
        while client.connect_ex((profile.bind_host, profile.tcp_port)) != 0:
            assert time.monotonic() < deadline
            time.sleep(0.002)
        wait_for(
            lambda: (
                bridge.snapshot().status == "online" and bridge.snapshot().factory_type == "M21PN"
            )
        )
        serial_port.push(b"RAW4", baudrate=profile.baudrate)
        assert recv_exact(client, 4) == b"RAW4"
    finally:
        client.close()
        bridge.stop()


BINARY = [
    bytes.fromhex("aa44121c2a0000100600000000000000000000000000000000000000010203040506529f7d76"),
    bytes.fromhex("aa441306b80b000000000000010203040506df5bf2ee"),
    bytes.fromhex("d300063ed0010203047d7045"),
]


@pytest.mark.parametrize("frame", BINARY)
def test_binary_evidence_needs_complete_frame_and_crc(frame):
    assert evidence_score(frame[:-1]) == 0
    assert evidence_score(frame[:-1] + bytes([frame[-1] ^ 1])) == 0
    assert evidence_score(b"\x00\xff" + frame) >= 32


@pytest.mark.parametrize("frame", BINARY)
def test_binary_auto_baud_keeps_payload(frame):
    profile = make_profile(baudrate=9600, auto_baud=True, baud_candidates=(9600, 115200))
    port = QueueSerial(9600)
    bridge = DeviceBridge(
        profile,
        serial_factory=lambda *_: port,
        timing=BridgeTiming(baud_scan_idle=0.1, baud_scan_window=0.06, baud_scan_rounds=1),
    )
    bridge.start()
    try:
        wait_for(lambda: bridge.snapshot().status == "waiting")
        with socket.create_connection(("127.0.0.1", profile.tcp_port), 2) as peer:
            wait_for(lambda: bridge.snapshot().client_count == 1)
            port.push(frame, baudrate=115200)
            assert recv_exact(peer, len(frame), 1) == frame
            assert bridge.snapshot().baudrate == 115200
            assert not port.writes
    finally:
        bridge.stop()


def test_tcp_query_after_client_leaves_and_no_truncated_sn():
    with socket.socket() as upstream:
        upstream.bind(("127.0.0.1", 0))
        upstream.listen()
        upstream.settimeout(2)
        profile = make_profile(
            kind=DEVICE_KIND_TCP,
            remote_host="127.0.0.1",
            remote_port=upstream.getsockname()[1],
            auto_query=False,
        )
        bridge = TcpRelayBridge(profile)
        bridge.start()
        try:
            with upstream.accept()[0] as device:
                with socket.create_connection(("127.0.0.1", profile.tcp_port), 2):
                    wait_for(lambda: bridge.snapshot().client_count == 1)
                    bridge.request_query("all")
                    device.settimeout(0.1)
                    with pytest.raises(socket.timeout):
                        device.recv(1)
                device.settimeout(1)
                assert device.recv(64) == b"\r\nLOG VERSION\r\n"
                device.sendall(b"\x00$BDVER,V8.09_TEST*00\r\n")
                assert device.recv(64) == b"\r\nSETBOARDINFO\r\n"
                device.sendall(b"BatchNum: BB123")
                time.sleep(0.05)
                device.sendall(b"456\r\n")
                wait_for(lambda: bridge.snapshot().batch_num == "BB123456")
                assert bridge.snapshot().version == "V8.09_TEST"
        finally:
            bridge.stop()


def test_listener_is_exclusive():
    import hub

    assert not hub.ThreadingHTTPServer.allow_reuse_address


def test_tcp_status_reply_is_bound_to_request():
    import occupancy

    assert hasattr(occupancy, "poll_agent")
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(2)

        def respond():
            with server.accept()[0] as peer:
                occupancy.send_report(peer, b"pair", {4202: [("192.0.2.63", 12345)]})

        worker = threading.Thread(target=respond)
        worker.start()
        result = occupancy.poll_agent(server.getsockname(), b"pair")
        worker.join(2)
        assert result == {"4202": [["192.0.2.63", 12345]]}


def test_mixed_stream_reports_every_frame_when_split():
    import hub

    channel = hub.Channel(4200, "test", 0, dict(host=hub.REMOTE, active=True))
    assert hasattr(channel, "traffic")
    payload = b"".join(BINARY) + b"$GPGGA,1*4B\r\n"
    for start in range(0, len(payload), 7):
        channel.traffic.feed(payload[start : start + 7])
    rows = channel.traffic.rows()
    assert {r["name"] for r in rows} == {"标准 42", "短帧 3000", "RTCM 1005", "GPGGA"}
    assert sum(r["bytes"] for r in rows) == len(payload)
    assert all(r["count"] == 1 for r in rows)


def test_claim_conflicts_and_owner_release(monkeypatch, tmp_path):
    import hub

    assert hasattr(hub, "change_usage")
    d = dict(hub.DEVICES[0], owner="", active=True, revision=0)
    ch = hub.Channel(4200, "COM1", 115200, d)
    ch.connected = ch.last = time.monotonic()
    ch.allowed = True
    monkeypatch.setattr(hub, "DEVICES", [d])
    monkeypatch.setattr(hub, "CHANNELS", [ch])
    monkeypatch.setattr(hub, "SETTINGS", tmp_path / "settings.json")
    monkeypatch.setattr(hub, "tcp_rows", lambda: [])
    monkeypatch.setattr(hub, "heartbeat", hub.time.monotonic())
    monkeypatch.setattr(hub, "local_clients", lambda *_: {4200: []})
    assert not hub.change_usage(d["id"], "claim", "A", 0)
    ch.clients = []
    assert hub.change_usage(d["id"], "claim", "A", 0)
    assert not hub.change_usage(d["id"], "claim", "B", 1)
    assert not hub.change_usage(d["id"], "release", "B", 1)
    assert hub.change_usage(d["id"], "release", "A", 1)
    assert not hub.change_usage(d["id"], "claim", "B", 0)
    ch.clients = ["127.0.0.1"]
    assert not hub.change_usage(d["id"], "claim", "B", 2)


def test_purpose_survives_quick_edit_and_stale_save(monkeypatch, tmp_path):
    import json

    import hub

    device = dict(hub.DEVICES[0], revision=0)
    other = dict(hub.DEVICES[1], revision=0, purpose="keep")
    monkeypatch.setattr(hub, "DEVICES", [device, other])
    monkeypatch.setattr(hub, "SETTINGS", tmp_path / "settings.json")
    assert hub.save(dict(device, purpose="RTK\n长稳", wiring="COM49"))
    assert (
        json.loads(hub.SETTINGS.read_text(encoding="utf-8"))[device["id"]].get("purpose")
        == "RTK\n长稳"
    )
    quick = {
        k: device[k]
        for k in ("id", "name", "active", "revision", "owner", "sn", "note", "position")
    }
    assert hub.save(dict(quick, name="new"))
    assert not hub.save(dict(quick, purpose="stale"))
    assert device["purpose"] == "RTK\n长稳" and device["wiring"] == "COM49"
    assert other["purpose"] == "keep"


def test_message_id_collisions_require_header_kind(monkeypatch):
    import traffic

    monkeypatch.setattr(
        traffic,
        "BINARY_NAMES",
        {"短帧 3000": "BYLOG0", "标准 20007": "COMMONDIAG", "短帧 20007": "GWMDIAG"},
    )
    monkeypatch.setattr(traffic, "NAMES", {"GGA", "BESTGNSSPOS"})
    from traffic import Traffic

    traffic = Traffic()
    traffic.feed(BINARY[1])
    assert traffic.rows()[0].get("label") == "BYLOG0"
    from traffic import message_label

    assert message_label("标准 20007") == "COMMONDIAG"
    assert message_label("短帧 20007") == "GWMDIAG"
    assert message_label("GPGGA") == "GGA"
    assert message_label("BESTGNSSPOSA") == "BESTGNSSPOS"
    assert message_label("PXX") == ""


def test_protocol_parsers_and_checksum_evidence() -> None:
    body = b"GGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,"
    checksum = 0
    for value in body:
        checksum ^= value
    nmea = b"$" + body + f"*{checksum:02X}\r\n".encode("ascii")
    assert evidence_score(nmea) >= 32
    assert evidence_score(nmea[:-8] + b"bad*00") == 0

    version_body = b"BDVER,V7.82_AB1AD3_T,24081625"
    version_checksum = 0
    for value in version_body:
        version_checksum ^= value
    version = b"$" + version_body + f"*{version_checksum:02X}\r\n".encode("ascii")
    assert parse_version(version + b"trailing") == "V7.82_AB1AD3_T"
    identity = parse_board_identity("Board HW Type: M2_1\nBatchNum: A123\nFactoryType: M21PN")
    assert identity.complete
    assert identity.batch_num == "A123"


def test_configuration_round_trip(tmp_path) -> None:
    store = ConfigStore(tmp_path / "devices.json")
    original = make_profile(
        name="COM12 -> 4200",
        baudrate=921600,
        tcp_port=4200,
        auto_baud=True,
        auto_query=True,
        baud_candidates=(9600, 115200, 921600),
    )
    store.save([original])
    loaded = store.load()
    assert loaded == [original]

    tcp_profile = make_profile(
        id="tcp-relay-1",
        name="192.0.2.151:1111 -> LAN",
        kind=DEVICE_KIND_TCP,
        serial_port="",
        baudrate=0,
        remote_host="192.0.2.151",
        remote_port=1111,
        tcp_port=1111,
        auto_baud=False,
        auto_query=False,
        baud_candidates=(),
    )
    store.save([tcp_profile])
    assert store.load() == [tcp_profile]


def test_listener_keeps_retrying_after_port_becomes_available() -> None:
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = int(blocker.getsockname()[1])
    profile = make_profile(tcp_port=port, auto_baud=False, auto_query=False)
    serial_port = QueueSerial(profile.baudrate)
    bridge = DeviceBridge(
        profile,
        serial_factory=lambda _port, _baud: serial_port,
        timing=BridgeTiming(
            listener_retry_delay=0.04,
            baud_scan_idle=60,
        ),
    )
    bridge.start()
    try:
        wait_for(lambda: bridge.snapshot().status == "tcp_error")
        blocker.close()
        wait_for(lambda: bridge.snapshot().status == "waiting")
        with socket.create_connection((profile.bind_host, port), timeout=2):
            wait_for(lambda: bridge.snapshot().client_count == 1)
    finally:
        blocker.close()
        bridge.stop()


def test_runtime_log_is_rotated_and_bounded(tmp_path) -> None:
    log_path = tmp_path / "logs" / "bridge.log"
    file_logger = RuntimeFileLogger(
        log_path,
        max_bytes=1024,
        backup_count=3,
    )
    try:
        for index in range(80):
            file_logger.write("INFO", f"long-running event {index:03d} " + "x" * 40)
    finally:
        file_logger.close()
    files = sorted(tmp_path.joinpath("logs").glob("bridge.log*"))
    assert 2 <= len(files) <= 4
    assert log_path.exists()
    assert all(path.stat().st_size <= 1100 for path in files)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"serial_port": ""}, "串口不能为空"),
        ({"tcp_port": 0}, "TCP 端口"),
        ({"baud_candidates": ()}, "候选列表"),
    ],
)
def test_profile_validation(changes, message) -> None:
    with pytest.raises(ValueError, match=message):
        make_profile(**changes).validate()


def test_tcp_relay_profile_requires_upstream_endpoint() -> None:
    profile = make_profile(
        kind=DEVICE_KIND_TCP,
        serial_port="",
        baudrate=0,
        remote_host="",
        remote_port=0,
        baud_candidates=(),
    )
    with pytest.raises(ValueError, match="上游网口地址不能为空"):
        profile.validate()


@pytest.mark.parametrize("tcp", [False, True])
def test_boot_burst_before_monitor_is_saved_without_replay(tcp):
    payload = b"".join(i.to_bytes(4, "little") + b"\x00\xff" for i in range(50000))
    if tcp:
        origin = EchoTcpServer()
        profile = make_profile(
            kind=DEVICE_KIND_TCP,
            serial_port="",
            baudrate=0,
            remote_host="127.0.0.1",
            remote_port=origin.port,
            auto_baud=False,
            auto_query=True,
        )
        bridge = TcpRelayBridge(profile, timing=TcpRelayTiming(startup_grace=0.2))
        push = origin.broadcast
    else:
        profile = make_profile(auto_baud=False, auto_query=True)
        port = QueueSerial(profile.baudrate)
        port.push(payload)
        bridge = DeviceBridge(
            profile, serial_factory=lambda *args: port, timing=BridgeTiming(startup_grace=0.2)
        )
        push = port.push
    bridge.start()
    try:
        if tcp:
            wait_for(lambda: origin.accepted == 1)
            push(payload)
        wait_for(lambda: bridge.startup.size() >= len(payload))
        time.sleep(0.25)
        assert bridge.startup.sample() == payload
        if not tcp:
            assert not port.writes
        with socket.create_connection((profile.bind_host, profile.tcp_port), timeout=2) as client:
            wait_for(lambda: bridge.snapshot().client_count == 1)
            push(b"live")
            assert recv_exact(client, 4) == b"live"
            assert bridge.startup.sample() == payload + b"live"
    finally:
        bridge.stop()
        if tcp:
            origin.stop()


def test_startup_size_and_session_boundary():
    from serial_lan_bridge.startup import FirstBurst

    first = FirstBurst(limit=4)
    first.add(b"AB")
    first.add(b"CDEF")
    assert first.sample() == b"ABCD"
    other = FirstBurst()
    other.add(b"old")
    other.seal()
    other.add(b"new")
    assert other.sample() == b"old"
