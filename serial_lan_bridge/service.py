"""Threaded transparent TCP-server bridge with idle baud adaptation."""

from __future__ import annotations

from .startup import FirstBurst

import select
import socket
import threading
import time
from dataclasses import dataclass, replace
from typing import Callable, Protocol

from .models import DeviceProfile
from .protocol import (
    QUERY_COMMANDS,
    evidence_score,
    incomplete_frame,
    parse_board_identity,
    parse_version,
    query_frame,
)


class SerialLike(Protocol):
    """The subset of pyserial used by the bridge."""

    in_waiting: int

    @property
    def baudrate(self) -> int: ...

    @baudrate.setter
    def baudrate(self, value: int) -> None: ...

    def read(self, size: int = 1) -> bytes: ...
    def write(self, data: bytes) -> int | None: ...
    def reset_input_buffer(self) -> None: ...
    def close(self) -> None: ...


SerialFactory = Callable[[str, int], SerialLike]
StateCallback = Callable[["BridgeSnapshot"], None]
LogCallback = Callable[[str, str], None]


def _open_pyserial(port: str, baudrate: int) -> SerialLike:
    import serial

    return serial.Serial(
        port=port,
        baudrate=baudrate,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=0,
        write_timeout=0.25,
        xonxoff=False,
        rtscts=False,
        dsrdtr=False,
    )


@dataclass(frozen=True)
class BridgeTiming:
    """Timing knobs; the defaults favor low latency and quiet idle probing."""

    socket_poll: float = 0.01
    startup_grace: float = 3.0
    reconnect_delay: float = 0.8
    serial_retry_max: float = 30.0
    query_timeout: float = 0.8
    baud_scan_window: float = 0.18
    baud_scan_rounds: int = 2
    baud_scan_idle: float = 4.0
    baud_scan_interval: float = 6.0
    baud_scan_backoff_max: float = 90.0
    online_stale_seconds: float = 30.0
    evidence_threshold: int = 16
    client_output_limit: int = 4 * 1024 * 1024
    serial_input_limit: int = 4 * 1024 * 1024
    max_clients: int = 32
    listener_retry_delay: float = 3.0
    query_tail_quiet: float = 0.08
    query_tail_maximum: float = 0.5


@dataclass(frozen=True)
class BridgeSnapshot:
    """Immutable state copied from the bridge's worker thread."""

    profile_id: str
    status: str
    detail: str
    baudrate: int
    bind_host: str
    tcp_port: int
    client_count: int
    version: str | None
    board_hw_type: str | None
    batch_num: str | None
    factory_type: str | None
    serial_to_tcp_bytes: int
    tcp_to_serial_bytes: int
    last_query_at: float | None
    last_baud_change_at: float | None


@dataclass
class _ClientConnection:
    socket: socket.socket
    address: str
    outbound: bytearray


class DeviceBridge:
    """Run one profile while preserving every transparent payload byte."""

    def __init__(
        self,
        profile: DeviceProfile,
        *,
        serial_factory: SerialFactory | None = None,
        on_state: StateCallback | None = None,
        on_log: LogCallback | None = None,
        timing: BridgeTiming | None = None,
    ):
        profile.validate()
        self.profile = profile
        self.on_payload = None
        self.startup = FirstBurst()
        self._serial_factory = serial_factory or _open_pyserial
        self._on_state = on_state
        self._on_log = on_log
        self._timing = timing or BridgeTiming()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._queries: list[str] = []
        self._queries_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._snapshot = BridgeSnapshot(
            profile_id=profile.id,
            status="stopped",
            detail="未启动",
            baudrate=profile.baudrate,
            bind_host=profile.bind_host,
            tcp_port=profile.tcp_port,
            client_count=0,
            version=None,
            board_hw_type=None,
            batch_num=None,
            factory_type=None,
            serial_to_tcp_bytes=0,
            tcp_to_serial_bytes=0,
            last_query_at=None,
            last_baud_change_at=None,
        )

        self._listener: socket.socket | None = None
        self._clients: dict[socket.socket, _ClientConnection] = {}
        self._serial: SerialLike | None = None
        self._serial_outbound = bytearray()
        self._current_baud = profile.baudrate
        self._evidence_tail = b""
        self._started_at = 0.0
        self._last_valid_at = 0.0
        self._next_scan_at = 0.0
        self._scan_backoff = self._timing.baud_scan_interval
        self._last_tcp_payload_at = 0.0
        self._startup_query_done = False
        self._serial_retry_delay = self._timing.reconnect_delay
        self._serial_open_attempts = 0

    def snapshot(self) -> BridgeSnapshot:
        with self._state_lock:
            return self._snapshot

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError("网桥已经启动")
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"serial-bridge-{self.profile.serial_port}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 4.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                raise TimeoutError("停止网桥超时")
        self._thread = None

    def request_query(self, kind: str = "all") -> None:
        """Queue a status query; it runs as soon as there are no TCP clients."""
        if kind not in {"version", "board", "all"}:
            raise ValueError(f"未知查询类型: {kind}")
        with self._queries_lock:
            if kind == "all":
                self._queries[:] = ["all"]
            elif "all" not in self._queries and kind not in self._queries:
                self._queries.append(kind)
        clients = self.snapshot().client_count
        if clients:
            self._log(
                "INFO",
                f"查询已排队：当前有 {clients} 个透传客户端，断开后自动执行",
            )

    def _has_pending_query(self) -> bool:
        with self._queries_lock:
            return bool(self._queries)

    def _take_query(self) -> str:
        with self._queries_lock:
            return self._queries.pop(0) if self._queries else ""

    def _run(self) -> None:
        self.startup = FirstBurst()
        self._started_at = time.monotonic()
        self._last_valid_at = 0.0
        self._next_scan_at = 0.0
        self._scan_backoff = self._timing.baud_scan_interval
        self._last_tcp_payload_at = 0.0
        self._serial_retry_delay = self._timing.reconnect_delay
        self._serial_open_attempts = 0
        self._evidence_tail = b""
        self._clients.clear()
        self._serial_outbound.clear()
        try:
            if not self._open_listener_with_retry():
                return
            self._set_snapshot(tcp_port=self._listener_port())
            self._update("starting", "正在打开串口", notify=True)

            while not self._stop_event.is_set():
                if self._serial is None:
                    if not self._try_open_serial():
                        self._service_idle_stop_only()
                        continue

                if (
                    self._serial is not None
                    and self.profile.auto_query
                    and not self._startup_query_done
                    and time.monotonic() >= self._probe_after
                    and not self._clients
                    and not self._serial_outbound
                ):
                    try:
                        if self._serial.in_waiting:
                            self._serve_once()
                            continue
                    except Exception as exc:
                        self._serial_failed(exc)
                        continue
                    # Only a quiet startup may enter the management protocol.
                    self._run_query("all")
                    self._startup_query_done = True
                    if self._stop_event.is_set():
                        break
                    self._update(
                        "online" if self.snapshot().version else "waiting",
                        "自动设备识别完成"
                        if self.snapshot().version
                        else "串口已打开，等待设备输出",
                        notify=True,
                    )

                self._serve_once()

                if (
                    self._serial is not None
                    and self._has_pending_query()
                    and not self._clients
                    and not self._serial_outbound
                    and not self._stop_event.is_set()
                ):
                    query_kind = self._take_query()
                    if query_kind:
                        self._run_query(query_kind)

                if (
                    self._serial is not None
                    and self.profile.auto_baud
                    and not self._stop_event.is_set()
                ):
                    self._maybe_scan_baud()
        except BaseException as error:
            if not isinstance(error, SystemExit):
                self._log("ERROR", f"网桥异常终止: {error}")
                self._update("error", f"内部错误: {error}", notify=True)
        finally:
            self._close_clients()
            self._close_serial()
            self._close_listener()
            self._set_snapshot(client_count=0)
            if self.snapshot().status != "error":
                self._update("stopped", "已停止", notify=True)

    def _open_listener_with_retry(self) -> bool:
        """Keep the worker alive while a configured TCP port is temporarily busy."""
        attempt = 0
        while not self._stop_event.is_set():
            periodic_announcement = attempt == 0 or attempt % 20 == 0
            if self._open_listener(announce=periodic_announcement):
                if attempt > 0 and not periodic_announcement:
                    self._log(
                        "INFO",
                        "TCP 端口已释放，监听自动恢复: "
                        f"{self.profile.bind_host}:{self._listener_port()}",
                    )
                return True
            if attempt == 0 or attempt % 20 == 0:
                self._update("tcp_error", "TCP 监听失败，正在自动重试", notify=True)
            attempt += 1
            self._wait_or_stop(self._timing.listener_retry_delay)
        return False

    def _open_listener(self, *, announce: bool = True) -> bool:
        listener: socket.socket | None = None
        try:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((self.profile.bind_host, self.profile.tcp_port))
            listener.listen(64)
            listener.setblocking(False)
            self._listener = listener
            if announce:
                self._log(
                    "INFO",
                    f"TCP 服务已监听 {self.profile.bind_host}:{self._listener_port()}",
                )
            return True
        except OSError as error:
            if listener is not None:
                listener.close()
            if announce:
                self._log(
                    "ERROR",
                    f"TCP 监听 {self.profile.bind_host}:{self.profile.tcp_port} 失败: {error}",
                )
            return False

    def _listener_port(self) -> int:
        if self._listener is None:
            return self.profile.tcp_port
        try:
            port = self._listener.getsockname()[1]
            return int(port)
        except OSError:
            return self.profile.tcp_port

    def _try_open_serial(self) -> bool:
        try:
            self._serial = self._serial_factory(self.profile.serial_port, self._current_baud)
            self._evidence_tail = b""
            self._startup_query_done = False
            self._probe_after = time.monotonic() + self._timing.startup_grace
            self._serial_retry_delay = self._timing.reconnect_delay
            self._serial_open_attempts = 0
            self._scan_backoff = self._timing.baud_scan_interval
            self._next_scan_at = time.monotonic() + self._timing.baud_scan_idle
            self._update(
                "waiting",
                f"{self.profile.serial_port} 已打开，等待设备输出",
                notify=True,
            )
            self._log(
                "INFO",
                f"串口 {self.profile.serial_port} 已打开，当前 {self._current_baud} bps",
            )
            return True
        except Exception as error:
            self._serial = None
            delay = max(0.05, self._serial_retry_delay)
            announce = self._serial_open_attempts == 0 or self._serial_open_attempts % 20 == 0
            if announce:
                self._update(
                    "serial_error",
                    f"无法打开 {self.profile.serial_port}: {error}；{delay:.1f} 秒后自动重试",
                    notify=True,
                )
                self._log(
                    "WARNING",
                    f"串口 {self.profile.serial_port} 不可用，{delay:.1f} 秒后重试: {error}",
                )
            self._serial_open_attempts += 1
            self._wait_or_stop(delay)
            self._serial_retry_delay = min(
                self._timing.serial_retry_max,
                delay * 2,
            )
            return False

    def _serve_once(self) -> None:
        listener = self._listener
        serial_port = self._serial
        if listener is None or serial_port is None:
            self._service_idle_stop_only()
            return
        can_accept_tcp_input = len(self._serial_outbound) < self._timing.serial_input_limit
        readable_sockets = [listener]
        if can_accept_tcp_input:
            readable_sockets.extend(self._clients)
        writable_sockets = [
            connection.socket for connection in self._clients.values() if connection.outbound
        ]
        try:
            readable, writable, _ = select.select(
                readable_sockets,
                writable_sockets,
                [],
                self._timing.socket_poll,
            )
        except (OSError, ValueError):
            self._close_clients()
            readable = []
            writable = []

        for ready in readable:
            if ready is listener:
                self._accept_clients()
            else:
                self._receive_from_client(ready)
        for ready in writable:
            self._flush_client(ready)

        try:
            waiting = int(serial_port.in_waiting)
            data = serial_port.read(min(waiting, 256 * 1024)) if waiting > 0 else b""
        except Exception as error:
            self._serial_failed(error)
            return
        if data:
            self._handle_serial_payload(data)
        self._pump_serial_outbound()

    def _accept_clients(self) -> None:
        assert self._listener is not None
        while True:
            try:
                client, address = self._listener.accept()
            except BlockingIOError:
                break
            except OSError:
                break
            if len(self._clients) >= self._timing.max_clients:
                client.close()
                continue
            try:
                client.setblocking(False)
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                client.close()
                continue
            self._clients[client] = _ClientConnection(
                socket=client,
                address=f"{address[0]}:{address[1]}",
                outbound=bytearray(),
            )
            self._set_snapshot(client_count=len(self._clients))
            self._notify_state()

    def _receive_from_client(self, client: socket.socket) -> None:
        remaining = self._timing.serial_input_limit - len(self._serial_outbound)
        if remaining <= 0:
            return
        try:
            data = client.recv(min(256 * 1024, remaining))
        except BlockingIOError:
            return
        except OSError:
            self._remove_client(client)
            return
        if not data:
            self._remove_client(client)
            return
        self._startup_query_done = True
        self._last_tcp_payload_at = time.monotonic()
        if self._serial is None:
            return
        self._serial_outbound.extend(data)

    def _write_serial(self, data: bytes) -> None:
        assert self._serial is not None
        if not data:
            return
        written = self._serial.write(data)
        if written is not None and written != len(data):
            raise OSError(f"串口只写入了 {written}/{len(data)} 字节")

    def _pump_serial_outbound(self) -> None:
        """Pace inbound TCP bytes to UART speed without blocking the event loop."""
        if not self._serial_outbound or self._serial is None:
            return
        # At 10 data bits per byte, this chunk takes roughly one socket poll
        # interval to leave the UART. Kernel and driver buffers absorb jitter,
        # while the bounded queue applies TCP backpressure during bursts.
        chunk_size = max(
            1,
            min(4096, int(self._current_baud * self._timing.socket_poll / 10)),
        )
        chunk = bytes(self._serial_outbound[:chunk_size])
        try:
            self._write_serial(chunk)
        except Exception as error:
            self._serial_failed(error)
            return
        del self._serial_outbound[: len(chunk)]
        self._add_counter(tcp_to_serial_bytes=len(chunk))

    def _handle_serial_payload(self, data: bytes) -> None:
        now = time.monotonic()
        evidence = self._evidence_tail + data
        score = evidence_score(evidence)
        if score >= self._timing.evidence_threshold:
            self._last_valid_at = now
            self._evidence_tail = b""
            self._scan_backoff = self._timing.baud_scan_interval
            self._next_scan_at = now + self._timing.baud_scan_idle
            if self.snapshot().status in {"waiting", "scanning"}:
                self._update("online", "透传中，设备数据有效", notify=True)
        else:
            # Preserve a split standard binary frame, including its header and CRC.
            start = evidence.find(b"\xaa\x44\x12", max(0, len(evidence) - 65603))
            self._evidence_tail = evidence[start:] if start >= 0 else evidence[-1400:]
            if (
                now - self._last_valid_at > self._timing.online_stale_seconds
                and self.snapshot().status == "online"
            ):
                self._update("waiting", "串口在线，等待有效设备数据", notify=True)
        self._broadcast(data)
        self._add_counter(serial_to_tcp_bytes=len(data))

    def _broadcast(self, data: bytes) -> None:
        self._startup_query_done = True
        self.startup.add(data)
        if self.on_payload:
            self.on_payload(self.profile.tcp_port, data)
        if not data or not self._clients:
            return
        for connection in tuple(self._clients.values()):
            if len(connection.outbound) + len(data) > self._timing.client_output_limit:
                self._remove_client(
                    connection.socket,
                    warning=(
                        "客户端接收过慢，发送积压超过 "
                        f"{self._timing.client_output_limit // (1024 * 1024)} MB，"
                        "已断开该客户端以保护串口透传"
                    ),
                )
                continue
            # Queue the exact bytes; the event loop drains sockets non-blockingly.
            connection.outbound.extend(data)

    def _flush_client(self, client: socket.socket) -> None:
        connection = self._clients.get(client)
        if connection is None or not connection.outbound:
            return
        try:
            sent = client.send(connection.outbound[: min(len(connection.outbound), 256 * 1024)])
        except BlockingIOError:
            return
        except OSError:
            self._remove_client(client)
            return
        if sent:
            del connection.outbound[:sent]
        else:
            self._remove_client(client)

    def _remove_client(self, client: socket.socket, *, warning: str | None = None) -> None:
        connection = self._clients.pop(client, None)
        if connection is None:
            return
        if warning:
            self._log("WARNING", f"{warning}: {connection.address}")
        try:
            client.close()
        except OSError:
            pass
        self._set_snapshot(client_count=len(self._clients))
        self._notify_state()

    def _serial_failed(self, error: BaseException) -> None:
        self._log("WARNING", f"串口连接中断: {error}")
        if self._serial_outbound:
            self._log(
                "WARNING",
                f"串口中断时丢弃 {len(self._serial_outbound)} 字节待发送数据，避免重连后重复写入",
            )
            self._serial_outbound.clear()
        self._close_serial()
        self._update("serial_error", f"串口已断开，准备重连: {error}", notify=True)

    def _close_serial(self) -> None:
        self.startup.seal()
        serial_port, self._serial = self._serial, None
        if serial_port is None:
            return
        try:
            serial_port.close()
        except Exception:
            pass

    def _close_clients(self) -> None:
        for client in tuple(self._clients):
            try:
                client.close()
            except OSError:
                pass
        self._clients.clear()

    def _close_listener(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass

    def _service_idle_stop_only(self) -> None:
        self._stop_event.wait(self._timing.socket_poll)

    def _wait_or_stop(self, seconds: float) -> None:
        self._stop_event.wait(seconds)

    def _maybe_scan_baud(self) -> None:
        if self._serial is None or self._stop_event.is_set():
            return
        if self._serial_outbound:
            return
        if self._has_pending_query():
            # User-requested diagnostics take precedence.
            return
        now = time.monotonic()
        quiet_reference = max(self._started_at, self._last_valid_at)
        if now - quiet_reference < self._timing.baud_scan_idle:
            return
        if now < self._next_scan_at:
            return
        # Never compete with a live request/response TCP session. A streaming
        # client that only receives data does not update this timestamp.
        if now - self._last_tcp_payload_at < self._timing.baud_scan_idle:
            return
        self._passive_baud_scan()

    def _passive_baud_scan(self) -> None:
        """Sample rates passively and retain only the matching rate's raw bytes."""
        serial_port = self._serial
        if serial_port is None:
            return
        original_baud = self._current_baud
        best_baud: int | None = None
        best_score = 0
        best_bytes = b""
        self._update(
            "scanning",
            "正在被动采样候选波特率，不向串口发送任何数据",
            notify=True,
        )
        try:
            for attempt in range(max(1, self._timing.baud_scan_rounds)):
                if best_score >= self._timing.evidence_threshold:
                    break
                rates = self.profile.effective_candidates
                order = dict.fromkeys((original_baud, 115200, 921600, 460800, *rates))
                for candidate in (rate for rate in order if rate in rates or rate == original_baud):
                    if best_score >= self._timing.evidence_threshold:
                        break
                    if self._clients and select.select(list(self._clients), [], [], 0)[0]:
                        raise InterruptedError
                    if self._stop_event.is_set():
                        raise InterruptedError
                    if candidate != self._current_baud:
                        self._clear_serial_input()
                        self._set_baud(candidate)
                    window = self._timing.baud_scan_window
                    # Include a full 1 Hz reporting cycle if the fast scan found nothing.
                    if attempt and window >= 0.18:
                        window = max(window, 1.25)
                    self._update(
                        "scanning", f"第 {attempt + 1} 轮 · 正在校验 {candidate} bps", notify=True
                    )
                    captured = self._capture_serial(window)
                    score = evidence_score(captured)
                    if score > best_score:
                        best_score = score
                        best_baud = candidate
                        best_bytes = captured
            if best_baud is not None and best_score >= self._timing.evidence_threshold:
                self._set_baud(best_baud)
                self._last_valid_at = time.monotonic()
                self._evidence_tail = b""
                if best_baud != original_baud:
                    self._set_snapshot(last_baud_change_at=time.time())
                    self._log(
                        "INFO",
                        f"波特率自适应: {original_baud} -> {best_baud} bps",
                    )
                self._update("online", f"波特率自适应为 {best_baud} bps", notify=True)
                self._scan_backoff = self._timing.baud_scan_interval
                self._next_scan_at = time.monotonic() + self._timing.baud_scan_idle
                if best_bytes:
                    self._broadcast(best_bytes)
                    self._add_counter(serial_to_tcp_bytes=len(best_bytes))
            else:
                self._set_baud(original_baud)
                retry_delay = max(
                    self._timing.baud_scan_interval,
                    self._scan_backoff,
                )
                self._next_scan_at = time.monotonic() + retry_delay
                self._scan_backoff = min(
                    self._timing.baud_scan_backoff_max,
                    retry_delay * 2,
                )
                self._update(
                    "waiting",
                    f"未发现有效帧，保持 {original_baud} bps；{retry_delay:.0f} 秒后按退避策略重试",
                    notify=True,
                )
        except InterruptedError:
            self._restore_baud(original_baud)
            self._next_scan_at = time.monotonic() + self._timing.baud_scan_idle
            self._update("waiting", f"已暂停扫描，保持 {original_baud} bps", notify=True)
        except Exception as error:
            self._serial_failed(error)

    def _capture_serial(self, duration: float) -> bytes:
        serial_port = self._serial
        if serial_port is None:
            return b""
        deadline = time.monotonic() + duration
        data = bytearray()
        limit = deadline + 2.5
        check_at = 0.0
        while not self._stop_event.is_set():
            if self._clients and select.select(list(self._clients), [], [], 0)[0]:
                raise InterruptedError
            now = time.monotonic()
            waiting = int(serial_port.in_waiting)
            if waiting:
                data.extend(serial_port.read(min(waiting, 256 * 1024)))
            if data and (now >= check_at or now >= deadline):
                if evidence_score(bytes(data)) >= self._timing.evidence_threshold:
                    return bytes(data)
                check_at = now + 0.05
            if len(data) >= 512 * 1024:
                break
            if now >= deadline:
                need = incomplete_frame(bytes(data))
                if not need or now >= limit:
                    break
                deadline = min(limit, now + max(0.12, need * 11 / self._current_baud + 0.05))
                limit = deadline if need > 32 else limit
            time.sleep(0.005)
        return bytes(data)

    def _run_query(self, kind: str) -> None:
        if self._serial is None or self._clients:
            return
        self._update("querying", "正在查询设备信息（管理通道）", notify=True)
        if kind == "version":
            self._query_version(discover=self.profile.auto_baud)
        elif kind == "board":
            self._query_board(discover=self.profile.auto_baud)
        else:
            version_found = self._query_version(discover=self.profile.auto_baud)
            self._query_board(discover=self.profile.auto_baud and not version_found)
        # A command response is often split after the line that satisfies the
        # parser (for example a trailing <OK). Drain that management-only tail
        # before accepting the next TCP client so it can never enter the raw
        # transparent stream.
        self._drain_query_tail()
        self._set_snapshot(last_query_at=time.time())
        recent = time.monotonic() - self._last_valid_at < 10.0
        if self.snapshot().version or recent:
            self._update("online", "设备信息查询完成", notify=True)
        else:
            self._update("waiting", "未识别到设备响应，查询超时", notify=True)

    def _query_version(self, *, discover: bool) -> bool:
        result = self._query_bauds(
            "version",
            discover=discover,
            parser=parse_version,
        )
        if result is None:
            self._log("WARNING", "LOG VERSION 查询超时，未收到有效 $BDVER 响应")
            return False
        raw, baud = result
        version = parse_version(raw)
        self._set_snapshot(version=version)
        self._last_valid_at = time.monotonic()
        self._scan_backoff = self._timing.baud_scan_interval
        self._next_scan_at = self._last_valid_at + self._timing.baud_scan_idle
        self._log("INFO", f"版本查询成功: {version or '已识别'} @ {baud} bps")
        return True

    def _query_board(self, *, discover: bool) -> bool:
        result = self._query_bauds(
            "board",
            discover=discover,
            parser=lambda raw: (
                identity if (identity := parse_board_identity(raw)).complete else None
            ),
        )
        if result is None:
            self._log("WARNING", "SETBOARDINFO 查询超时，未取得完整板卡信息")
            return False
        raw, baud = result
        identity = parse_board_identity(raw)
        self._set_snapshot(
            board_hw_type=identity.board_hw_type,
            batch_num=identity.batch_num,
            factory_type=identity.factory_type,
        )
        self._last_valid_at = time.monotonic()
        self._scan_backoff = self._timing.baud_scan_interval
        self._next_scan_at = self._last_valid_at + self._timing.baud_scan_idle
        self._log(
            "INFO",
            "SETBOARDINFO 查询成功: "
            f"HW={identity.board_hw_type}, SN={identity.batch_num}, "
            f"Factory={identity.factory_type} @ {baud} bps",
        )
        return True

    def _query_bauds(
        self,
        kind: str,
        *,
        discover: bool,
        parser: Callable[[bytes], object | None],
    ) -> tuple[bytes, int] | None:
        serial_port = self._serial
        if serial_port is None:
            return None
        original_baud = self._current_baud
        candidates = list(self.profile.effective_candidates if discover else ())
        if original_baud in candidates:
            candidates.remove(original_baud)
        candidates.insert(0, original_baud)
        command = QUERY_COMMANDS[kind]
        try:
            for candidate in candidates:
                if self._stop_event.is_set():
                    break
                self._clear_serial_input()
                self._set_baud(candidate)
                self._write_serial(query_frame(command))
                raw = self._capture_query(parser)
                if raw and parser(raw) is not None:
                    if candidate != original_baud:
                        self._set_snapshot(last_baud_change_at=time.time())
                        self._log(
                            "INFO",
                            f"波特率自适应: {original_baud} -> {candidate} bps",
                        )
                    self._evidence_tail = b""
                    return raw, candidate
            self._set_baud(original_baud)
            return None
        except Exception as error:
            self._serial_failed(error)
            self._restore_baud(original_baud)
            return None

    def _capture_query(self, parser: Callable[[bytes], object | None]) -> bytes:
        deadline = time.monotonic() + self._timing.query_timeout
        captured = bytearray()
        maximum = 4 * 1024 * 1024
        while time.monotonic() < deadline and not self._stop_event.is_set():
            serial_port = self._serial
            if serial_port is None:
                break
            waiting = int(serial_port.in_waiting)
            if waiting > 0:
                chunk = serial_port.read(min(waiting, 256 * 1024))
                if chunk:
                    captured.extend(chunk)
                    if len(captured) > maximum:
                        del captured[: len(captured) - maximum]
                    if parser(bytes(captured)) is not None:
                        break
            time.sleep(0.005)
        return bytes(captured)

    def _drain_query_tail(self) -> None:
        """Discard short, delayed management-response tails while no client exists."""
        serial_port = self._serial
        if serial_port is None:
            return
        hard_deadline = time.monotonic() + self._timing.query_tail_maximum
        quiet_until = time.monotonic() + self._timing.query_tail_quiet
        while (
            time.monotonic() < hard_deadline
            and time.monotonic() < quiet_until
            and not self._stop_event.is_set()
        ):
            waiting = int(serial_port.in_waiting)
            if waiting > 0:
                serial_port.read(min(waiting, 64 * 1024))
                quiet_until = min(
                    hard_deadline,
                    time.monotonic() + self._timing.query_tail_quiet,
                )
            else:
                time.sleep(0.005)

    def _set_baud(self, baudrate: int) -> None:
        serial_port = self._serial
        if serial_port is None:
            return
        if baudrate != self._current_baud:
            serial_port.baudrate = baudrate
            self._current_baud = baudrate
            self._evidence_tail = b""
            self._set_snapshot(baudrate=baudrate)

    def _restore_baud(self, baudrate: int) -> None:
        try:
            self._set_baud(baudrate)
        except Exception:
            pass

    def _clear_serial_input(self) -> None:
        serial_port = self._serial
        if serial_port is None:
            return
        try:
            serial_port.reset_input_buffer()
        except Exception:
            pass

    def _set_snapshot(self, **changes: object) -> None:
        with self._state_lock:
            self._snapshot = replace(self._snapshot, **changes)

    def _update(self, status: str, detail: str, *, notify: bool) -> None:
        self._set_snapshot(status=status, detail=detail)
        if notify:
            self._notify_state()

    def _notify_state(self) -> None:
        callback = self._on_state
        if callback is None:
            return
        try:
            callback(self.snapshot())
        except Exception:
            pass

    def _add_counter(self, **changes: int) -> None:
        with self._state_lock:
            updates = {
                name: getattr(self._snapshot, name) + value for name, value in changes.items()
            }
            self._snapshot = replace(self._snapshot, **updates)

    def _log(self, level: str, message: str) -> None:
        callback = self._on_log
        if callback is None:
            return
        try:
            callback(level, message)
        except Exception:
            pass
