"""Read only Windows IPv4 TCP connections for configured bridge listeners."""

import ctypes
import hmac
import json
import os
import socket
import struct
import time

from deployment import REMOTE, REMOTE_PORTS, SITE


def tcp_rows():
    query = ctypes.windll.iphlpapi.GetExtendedTcpTable
    size = ctypes.c_ulong(0)
    for _ in range(4):
        buffer = ctypes.create_string_buffer(size.value or 4)
        code = query(buffer, ctypes.byref(size), False, socket.AF_INET, 5, 0)
        if code == 122:
            continue
        if code:
            raise ctypes.WinError(code)
        count = struct.unpack_from("<I", buffer)[0]
        for index in range(count):
            state, local, port, remote, peer, pid = struct.unpack_from(
                "<I4sI4sII", buffer, 4 + 24 * index
            )
            if state in (2, 5):
                yield (
                    state,
                    socket.inet_ntoa(local),
                    socket.ntohs(port & 65535),
                    socket.inet_ntoa(remote),
                    socket.ntohs(peer & 65535),
                    pid,
                )
        return
    raise OSError("TCP table changed during sampling")


def local_clients(rows, ports):
    watchers = {os.getpid()}
    # The original local dashboard listens on this loopback address.
    watchers.update(
        pid
        for state, addr, port, _, _, pid in rows
        if state == 2 and addr == "127.0.0.1" and port == 18746
    )
    own = {
        (addr, port, remote, peer)
        for state, addr, port, remote, peer, pid in rows
        if state == 5 and pid in watchers
    }
    listeners = {(port, pid) for state, _, port, _, _, pid in rows if state == 2 and port in ports}
    clients = {port: [] for port, pid in listeners}
    for state, addr, port, remote, peer, pid in rows:
        if state != 5 or (port, pid) not in listeners:
            continue
        if (remote, peer, addr, port) not in own:
            clients[port].append(remote)
    return clients


def report(rows, *, bridge_pid=None, config=None):
    monitored = set(REMOTE_PORTS) if bridge_pid is None else set()
    from serial_lan_bridge.config import default_config_path

    try:
        payload = json.loads((config or default_config_path()).read_text(encoding="utf-8-sig"))
        entries = payload["devices"] if isinstance(payload, dict) else payload
        if bridge_pid is not None or SITE.get("discover_bridge"):
            monitored = {int(d["tcp_port"]) for d in entries}
    except (ValueError, OSError, KeyError, TypeError):
        entries = None
    if bridge_pid is not None:
        rows = [row for row in rows if row[5] == bridge_pid]
    ports = {p: [] for state, _, p, _, _, _ in rows if state == 2 and p in monitored}
    for state, _, port, addr, peer, _ in rows:
        if state == 5 and port in ports:
            ports[port].append((addr, peer))
    try:
        ports["_bauds"] = {
            str(d["tcp_port"]): d.get("baudrate", 0) if d.get("kind") != "tcp" else 0
            for d in entries
            if d["tcp_port"] in monitored
        }
        ports["_sources"] = {
            str(d["tcp_port"]): (
                d["remote_host"] + ":" + str(d["remote_port"])
                if d.get("kind") == "tcp"
                else d["serial_port"]
            )
            for d in entries
            if d["tcp_port"] in monitored
        }
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        pass
    return ports


def encode(ports, key):
    payload = json.dumps([time.time(), ports], separators=(",", ":")).encode()
    return hmac.digest(key, payload, "sha256") + payload


def decode(packet, key, previous):
    payload = packet[32:]
    if not hmac.compare_digest(packet[:32], hmac.digest(key, payload, "sha256")):
        return None
    stamp, clients = json.loads(payload)
    if stamp <= previous or abs(time.time() - stamp) > 30:
        return None
    return stamp, clients


def excluding_monitor(peers, monitor):
    if peers is None:
        return None
    return [ip for ip, port in peers if (ip, port) != monitor]


POLL_ADDRESS = (REMOTE, 18749)


def receive_exact(sock, size):
    payload = bytearray()
    while len(payload) < size:
        block = sock.recv(size - len(payload))
        if not block:
            raise ConnectionError("状态连接已关闭")
        payload.extend(block)
    return bytes(payload)


def send_report(peer, key, ports):
    nonce = receive_exact(peer, 32)
    auth = receive_exact(peer, 32)
    if not hmac.compare_digest(auth, hmac.digest(key, b"poll" + nonce, "sha256")):
        return False
    payload = json.dumps(ports, separators=(",", ":")).encode()
    signature = hmac.digest(key, b"reply" + nonce + payload, "sha256")
    peer.sendall(struct.pack("!I", len(payload)) + signature + payload)
    return True


def poll_agent(address, key):
    nonce = os.urandom(32)
    with socket.create_connection(address, timeout=1.2) as peer:
        peer.sendall(nonce + hmac.digest(key, b"poll" + nonce, "sha256"))
        size = struct.unpack("!I", receive_exact(peer, 4))[0]
        if size > 16384:
            raise ValueError("状态包过长")
        signature = receive_exact(peer, 32)
        payload = receive_exact(peer, size)
    if not hmac.compare_digest(signature, hmac.digest(key, b"reply" + nonce + payload, "sha256")):
        raise ValueError("采集端配对不一致")
    return json.loads(payload)
