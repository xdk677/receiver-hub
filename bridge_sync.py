"""Optional in-process station reporting for a site-provisioned SerialLanBridge."""

import hmac
import json
import os
from pathlib import Path
import select
import socket
import sys
import threading
import time
from ipaddress import IPv4Address


class BridgeSync:
    def __init__(self, central, key, *, port=18749, collector=None):
        self.central = central
        self.key = key
        self.port = port
        self.collector = collector
        self.stop = threading.Event()
        self.address = None
        self.status = "平台 · 正在连接"

    def run(self):
        while not self.stop.is_set():
            try:
                self.connected()
            except (OSError, ValueError, TypeError, KeyError) as exc:
                self.status = f"平台 · 暂无连接，自动重试 ({type(exc).__name__})"
            self.stop.wait(4)

    def connected(self):
        from occupancy import encode, send_report

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp, socket.socket() as listener:
            udp.connect(self.central)
            host = udp.getsockname()[0]
            if host == self.central[0] and self.port:
                self.status = "平台 · 本机由管理服务直接采集"
                self.stop.wait(30)
                return
            try:
                listener.bind((host, self.port))
                listener.listen(4)
            except OSError:
                self.status = f"平台 · 请检查 {self.port} 端口，退出旧 RackAgent 或重复的网桥"
                self.stop.wait(6)
                return
            self.address = listener.getsockname()
            last_udp = last_tcp = next_send = 0.0
            packet = b""
            failures = 0
            while not self.stop.is_set():
                now = time.monotonic()
                if now >= next_send:
                    ports = self.collector()
                    ports["_bridge"] = host
                    packet = encode(ports, self.key)
                    if len(packet) > 16384:
                        self.status = "平台 · 上报数据超出限制，请检查通道数"
                        return
                    udp.send(packet)
                    next_send = now + 2
                    failures += 1
                    if failures > 4 and now - last_tcp > 7:
                        self.status = "平台 · 等待确认，检查地址、密钥或时钟"
                        return
                ready, _, _ = select.select(
                    [udp, listener], [], [], min(0.5, max(0, next_send - time.monotonic()))
                )
                if udp in ready:
                    try:
                        ack = udp.recv(128)
                    except ConnectionResetError:
                        ack = b""
                    if hmac.compare_digest(ack, hmac.digest(self.key, b"ack" + packet, "sha256")):
                        last_udp = time.monotonic()
                        failures = 0
                if listener in ready:
                    peer, addr = listener.accept()
                    with peer:
                        if addr[0] != self.central[0]:
                            continue
                        peer.settimeout(0.8)
                        try:
                            if send_report(peer, self.key, dict(self.collector(), _bridge=host)):
                                last_tcp = time.monotonic()
                        except OSError:
                            continue
                now = time.monotonic()
                protocol = (
                    "UDP"
                    if last_udp and now - last_udp < 7
                    else "TCP"
                    if last_tcp and now - last_tcp < 7
                    else ""
                )
                self.status = f"平台 · {host} → {self.central[0]} · " + (
                    protocol + " 在线" if protocol else "待确认"
                )


def start_if_configured(config=None):
    # A standalone public executable needs no adjacent site files.
    root = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    path = root / "site.json"
    if not path.is_file():
        return None
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        if cfg.get("bridge_auto_join") is not True:
            return None
        central = IPv4Address(cfg["central_ip"])
        if (
            not central.is_private
            or central.is_loopback
            or central.is_unspecified
            or central.is_multicast
        ):
            raise ValueError()
        key = (root / "pairing.key").read_bytes()
        if len(key) != 32:
            raise ValueError()
        from occupancy import report, tcp_rows

        config_path = Path(config) if config else None

        def collect():
            return report(list(tcp_rows()), bridge_pid=os.getpid(), config=config_path)

        sync = BridgeSync((str(central), 18748), key, collector=collect)
    except (ValueError, KeyError, TypeError, OSError, AttributeError):
        sync = BridgeSync(None, None)
        sync.status = "平台 · 请检查站点包配置和配对密钥"
        return sync
    threading.Thread(target=sync.run, name="ReceiverHub reporting", daemon=True).start()
    return sync
