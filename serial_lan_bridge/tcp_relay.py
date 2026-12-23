"""Transparent upstream-TCP to local TCP-server relay."""

from __future__ import annotations

import select
import socket
import threading
import time
from dataclasses import dataclass, replace

from .identity import read_identity
from .startup import FirstBurst
from .models import DEVICE_KIND_TCP, DeviceProfile
from .service import BridgeSnapshot, LogCallback, StateCallback


@dataclass(frozen=True)
class TcpRelayTiming:
    socket_poll: float = 0.01
    startup_grace: float = 3.0
    listener_retry_delay: float = 3.0
    connect_timeout: float = 0.8
    upstream_retry_initial: float = 1.0
    upstream_retry_max: float = 10.0
    upstream_outbound_limit: int = 4 * 1024 * 1024
    client_output_limit: int = 4 * 1024 * 1024
    max_clients: int = 32


@dataclass
class _ClientConnection:
    socket: socket.socket
    address: str
    outbound: bytearray


class TcpRelayBridge:
    """Relay one upstream TCP server to a local multi-client TCP server."""

    def __init__(
        self,
        profile: DeviceProfile,
        *,
        on_state: StateCallback | None = None,
        on_log: LogCallback | None = None,
        timing: TcpRelayTiming | None = None,
    ):
        profile.validate()
        if profile.kind != DEVICE_KIND_TCP:
            raise ValueError("TcpRelayBridge 只能用于网口设备")
        self.profile = profile
        self.on_payload = None
        self.startup = FirstBurst()
        self._probe_after = None
        self._on_state = on_state
        self._on_log = on_log
        self._timing = timing or TcpRelayTiming()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._snapshot = BridgeSnapshot(
            profile_id=profile.id,
            status="stopped",
            detail="未启动",
            baudrate=0,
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
        self._upstream: socket.socket | None = None
        self._clients: dict[socket.socket, _ClientConnection] = {}
        self._upstream_outbound = bytearray()
        self._pending_query = None
        self._upstream_retry_delay = self._timing.upstream_retry_initial
        self._upstream_attempts = 0
        self._upstream_was_connected = False
        self._next_upstream_attempt = 0.0

    def snapshot(self) -> BridgeSnapshot:
        with self._state_lock:
            return self._snapshot

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError("网桥已经启动")
        self.startup = FirstBurst()
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"tcp-relay-{self.profile.remote_host}:{self.profile.remote_port}",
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
        if kind not in ("version", "board", "all"):
            raise ValueError("不支持的设备查询")
        with self._state_lock:
            if self._pending_query and self._pending_query != kind:
                kind = "all"
            self._pending_query = kind

    def _query_when_idle(self) -> None:
        if not self._upstream or self._clients or self._upstream_outbound:
            return
        with self._state_lock:
            kind, self._pending_query = self._pending_query, None
        if not kind:
            return
        self._update("querying", "网口设备信息查询中", notify=True)
        try:
            result = read_identity(self._upstream, kind)
        except OSError as error:
            self._upstream_disconnected(error)
            return
        self._set_snapshot(last_query_at=time.time(), **result)
        message = "已收到网口设备信息" if result else "网口查询超时，未识别到设备信息"
        self._log("INFO" if result else "WARNING", message)
        self._update("online", message, notify=True)

    def _run(self) -> None:
        self._upstream_retry_delay = self._timing.upstream_retry_initial
        self._upstream_attempts = 0
        self._upstream_was_connected = False
        self._next_upstream_attempt = 0.0
        self._clients.clear()
        self._upstream_outbound.clear()
        try:
            if not self._open_listener_with_retry():
                return
            self._set_snapshot(tcp_port=self._listener_port())
            self._update(
                "starting",
                f"正在连接上游 {self._upstream_label()}",
                notify=True,
            )
            while not self._stop_event.is_set():
                if self._upstream is None and time.monotonic() >= self._next_upstream_attempt:
                    self._connect_upstream()
                self._serve_once()
                if self._probe_after is not None and self._upstream:
                    if self._clients or self._pending_query:
                        self._probe_after = None
                    elif time.monotonic() >= self._probe_after:
                        self._probe_after = None
                        if not select.select([self._upstream], [], [], 0)[0]:
                            self.request_query()
                self._query_when_idle()
        except BaseException as error:
            self._log("ERROR", f"网口转接异常终止: {error}")
            self._update("error", f"内部错误: {error}", notify=True)
        finally:
            self._close_clients()
            self._close_upstream()
            self._close_listener()
            self._set_snapshot(client_count=0)
            if self.snapshot().status != "error":
                self._update("stopped", "已停止", notify=True)

    def _open_listener_with_retry(self) -> bool:
        attempt = 0
        while not self._stop_event.is_set():
            periodic = attempt == 0 or attempt % 20 == 0
            if self._open_listener(announce=periodic):
                if attempt > 0 and not periodic:
                    self._log(
                        "INFO",
                        "本地转接端口已释放，监听自动恢复: "
                        f"{self.profile.bind_host}:{self._listener_port()}",
                    )
                return True
            if periodic:
                self._update("tcp_error", "本地监听失败，正在自动重试", notify=True)
            attempt += 1
            self._stop_event.wait(self._timing.listener_retry_delay)
        return False

    def _open_listener(self, *, announce: bool) -> bool:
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
                    "网口转接服务已监听 "
                    f"{self.profile.bind_host}:{self._listener_port()} -> "
                    f"{self._upstream_label()}",
                )
            return True
        except OSError as error:
            if listener is not None:
                listener.close()
            if announce:
                self._log(
                    "ERROR",
                    f"本地转接监听 {self.profile.bind_host}:{self.profile.tcp_port} 失败: {error}",
                )
            return False

    def _connect_upstream(self) -> None:
        upstream: socket.socket | None = None
        try:
            upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            upstream.settimeout(self._timing.connect_timeout)
            upstream.connect((self.profile.remote_host, self.profile.remote_port))
            upstream.setblocking(False)
            upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._upstream = upstream
            self._set_snapshot(version=None, batch_num=None, board_hw_type=None, factory_type=None)
            self._probe_after = (
                time.monotonic() + self._timing.startup_grace if self.profile.auto_query else None
            )
            recovered = self._upstream_was_connected
            self._upstream_was_connected = True
            self._upstream_retry_delay = self._timing.upstream_retry_initial
            self._upstream_attempts = 0
            self._log(
                "INFO",
                "上游网口连接已恢复: "
                if recovered
                else f"上游网口已连接: {self._upstream_label()}",
            )
            self._update(
                "online",
                f"网口转接中：{self._upstream_label()}",
                notify=True,
            )
        except OSError as error:
            if upstream is not None:
                upstream.close()
            announce = self._upstream_attempts == 0 or self._upstream_attempts % 20 == 0
            delay = max(0.1, self._upstream_retry_delay)
            self._next_upstream_attempt = time.monotonic() + delay
            self._upstream_attempts += 1
            self._upstream_retry_delay = min(
                self._timing.upstream_retry_max,
                delay * 2,
            )
            if announce:
                self._log(
                    "WARNING",
                    f"无法连接上游 {self._upstream_label()}，{delay:.1f} 秒后重试: {error}",
                )
                self._update(
                    "waiting",
                    f"上游 {self._upstream_label()} 不可达，正在自动重连",
                    notify=True,
                )

    def _serve_once(self) -> None:
        listener = self._listener
        if listener is None:
            self._stop_event.wait(self._timing.socket_poll)
            return
        upstream = self._upstream
        readable: list[socket.socket] = [listener]
        if upstream is not None:
            readable.append(upstream)
        if len(self._upstream_outbound) < self._timing.upstream_outbound_limit:
            readable.extend(self._clients)
        writable = [
            connection.socket for connection in self._clients.values() if connection.outbound
        ]
        if upstream is not None and self._upstream_outbound:
            writable.append(upstream)
        try:
            ready_read, ready_write, _ = select.select(
                readable,
                writable,
                [],
                self._timing.socket_poll,
            )
        except (OSError, ValueError):
            self._close_clients()
            ready_read, ready_write = [], []

        for ready in ready_read:
            if ready is listener:
                self._accept_clients()
            elif ready is upstream:
                self._receive_upstream()
            else:
                self._receive_client(ready)
        for ready in ready_write:
            if ready is upstream:
                self._flush_upstream()
            else:
                self._flush_client(ready)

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

    def _receive_upstream(self) -> None:
        upstream = self._upstream
        if upstream is None:
            return
        try:
            data = upstream.recv(256 * 1024)
        except BlockingIOError:
            return
        except OSError as error:
            self._upstream_disconnected(error)
            return
        if not data:
            self._upstream_disconnected(ConnectionError("上游主动关闭连接"))
            return
        self._broadcast(data)
        self._add_counter(serial_to_tcp_bytes=len(data))

    def _receive_client(self, client: socket.socket) -> None:
        remaining = self._timing.upstream_outbound_limit - len(self._upstream_outbound)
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
        self._upstream_outbound.extend(data)
        self._add_counter(tcp_to_serial_bytes=len(data))

    def _broadcast(self, data: bytes) -> None:
        self._probe_after = None
        self.startup.add(data)
        if self.on_payload:
            self.on_payload(self.profile.tcp_port, data)
        for connection in tuple(self._clients.values()):
            if len(connection.outbound) + len(data) > self._timing.client_output_limit:
                self._remove_client(
                    connection.socket,
                    warning=(
                        "本地客户端接收过慢，发送积压超过 "
                        f"{self._timing.client_output_limit // (1024 * 1024)} MB，"
                        "已断开该客户端"
                    ),
                )
                continue
            connection.outbound.extend(data)

    def _flush_upstream(self) -> None:
        upstream = self._upstream
        if upstream is None or not self._upstream_outbound:
            return
        try:
            sent = upstream.send(
                self._upstream_outbound[: min(len(self._upstream_outbound), 256 * 1024)]
            )
        except BlockingIOError:
            return
        except OSError as error:
            self._upstream_disconnected(error)
            return
        if sent:
            del self._upstream_outbound[:sent]
        else:
            self._upstream_disconnected(ConnectionError("上游发送返回 0"))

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

    def _upstream_disconnected(self, error: BaseException) -> None:
        self._log(
            "WARNING",
            f"上游网口连接断开，准备自动重连: {self._upstream_label()}: {error}",
        )
        if self._upstream_outbound:
            self._log(
                "WARNING",
                f"上游中断时丢弃 {len(self._upstream_outbound)} 字节未发送队列，避免重连后重复发送",
            )
            self._upstream_outbound.clear()
        self._close_upstream()
        self._upstream_retry_delay = self._timing.upstream_retry_initial
        self._upstream_attempts = 0
        self._next_upstream_attempt = 0.0
        self._update(
            "waiting",
            f"上游 {self._upstream_label()} 已断开，正在自动重连",
            notify=True,
        )

    def _listener_port(self) -> int:
        if self._listener is None:
            return self.profile.tcp_port
        try:
            return int(self._listener.getsockname()[1])
        except OSError:
            return self.profile.tcp_port

    def _upstream_label(self) -> str:
        return f"{self.profile.remote_host}:{self.profile.remote_port}"

    def _close_upstream(self) -> None:
        self.startup.seal()
        upstream, self._upstream = self._upstream, None
        if upstream is not None:
            try:
                upstream.close()
            except OSError:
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
            self._snapshot = replace(
                self._snapshot,
                **{name: getattr(self._snapshot, name) + value for name, value in changes.items()},
            )

    def _log(self, level: str, message: str) -> None:
        callback = self._on_log
        if callback is None:
            return
        try:
            callback(level, message)
        except Exception:
            pass
