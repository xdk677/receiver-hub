"""ReceiverHub. Local central console for SerialLanBridge, Python 3.12."""

import collections
import hmac
import json
import secrets
import socket
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer as BaseServer

from deployment import CENTRAL, KEY_FILE, REMOTE, ROOT, SITE, ensure_key, inventory, inventory_path
from occupancy import (
    POLL_ADDRESS,
    decode,
    excluding_monitor,
    local_clients,
    poll_agent,
    tcp_rows,
)
from serial_lan_bridge.config import default_config_path
from serial_lan_bridge.identity import read_identity
from traffic import ANALYZER, NAMES, PACKAGE, Traffic

CONFIG = default_config_path()
SETTINGS = ROOT / "settings.json"
ADDRESS = ("127.0.0.1", SITE["web_port"])
URL = "http://%s:%d" % ADDRESS
TOKEN = secrets.token_hex(24)
LOCK = threading.RLock()
EVENTS = collections.deque(maxlen=100)
STOP = threading.Event()
LOCAL = "127.0.0.1"
DEVICES = inventory(inventory_path(), REMOTE)
PROFILE_FIELDS = dict(purpose=4000, project=160, contact=100, wiring=1500, limits=1500, model=100)
FIELDS = dict(name=40, position=40, note=120, owner=40, sn=48, **PROFILE_FIELDS)
saved = json.loads(SETTINGS.read_text(encoding="utf-8")) if SETTINGS.exists() else {}
for device in DEVICES:
    device.update(
        position="工作电脑" if device["host"] == LOCAL else "远端电脑",
        note="",
        owner="",
        active=True,
        revision=0,
    )
    device.update(dict.fromkeys(PROFILE_FIELDS, ""))
    device.update(saved.get(device["id"], {}))


def event(message):
    EVENTS.appendleft([time.strftime("%H:%M:%S"), message])


def save(data):
    with LOCK:
        device = next(d for d in DEVICES if d["id"] == data["id"])
        if data["revision"] != device["revision"]:
            return False
        changes = {key: str(data.get(key, device[key])).strip() for key in FIELDS}
        if any(len(changes[key]) > limit for key, limit in FIELDS.items()):
            raise ValueError
        if not changes["name"] or not changes["position"] or not isinstance(data["active"], bool):
            raise ValueError
        changes.update(active=data["active"], revision=device["revision"] + 1)
        prefs = {**saved, **{d["id"]: {key: d[key] for key in changes} for d in DEVICES}}
        prefs[device["id"]] = changes
        tmp = SETTINGS.with_suffix(".tmp")
        tmp.write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS)
        if device["active"] != changes["active"]:
            for ch in CHANNELS:
                if ch.device is device:
                    ch.generation += 1
        old = device["owner"]
        device.update(changes)
        if old != device["owner"]:
            event(
                device["name"]
                + " · "
                + ("登记使用人 " + device["owner"] if device["owner"] else "已释放登记 · " + old)
            )
        else:
            event(device["name"] + " · 已更新设备信息")
        return True


class Channel:
    def __init__(self, port, com, baud, device):
        self.port, self.com, self.baud, self.device = port, com, baud, device
        self.host = device["host"]
        self.id = f"{self.host}:{port}"
        self.monitor = None
        self.clients = None
        self.allowed = self.host != LOCAL
        self.native_total = 0
        self.live_sn = None
        self.live_version = None
        self.pending = False
        self.query_note = ""
        self.actual_baud = None
        self.state = "检查中"
        self.history = collections.deque([0] * 60, maxlen=60)
        self.total = self.previous = 0
        self.traffic = Traffic()
        self.last = self.connected = 0
        self.generation = 0

    def status(self, now):
        if not self.device["active"]:
            return "已暂停"
        if not self.allowed:
            return "待核对映射"
        if (
            self.host == REMOTE
            and now - remote_seen < 7
            and str(self.port) not in remote_clients
            and not self.connected
        ):
            return "远端未监听"
        if not self.connected:
            return "转发未连接"
        if self.last >= self.connected and now - self.last <= 6:
            return "有数据"
        return "等待数据" if now - self.connected <= 6 else "数据中断"

    def sample(self, now, interval, local):
        if self.host == LOCAL:
            peers = local.get(self.port)
        elif now - remote_seen < 7:
            peers = excluding_monitor(remote_clients.get(str(self.port)), self.monitor)
        else:
            peers = None
        if peers != self.clients:
            if peers:
                event(self.device["name"] + " · " + self.com + " 有客户端连接 " + ", ".join(peers))
            elif self.clients:
                event(
                    self.device["name"]
                    + " · "
                    + self.com
                    + (" 占用状态未知" if peers is None else " 客户端已断开")
                )
            self.clients = peers
        self.history.append(round((self.total - self.previous) / interval))
        self.previous = self.total
        state = self.status(now)
        if state != self.state:
            event(self.device["name"] + " · " + self.com + "  " + state)
            self.state = state

    def info(self, now):
        return dict(
            id=self.id,
            clients=self.clients,
            live_sn=self.live_sn,
            live_version=self.live_version,
            port=self.port,
            com=self.com,
            baud=self.actual_baud or self.baud,
            query=self.query_note,
            pending=self.pending,
            state=self.status(now),
            rates=list(self.history),
            last=round(now - self.last) if self.last else None,
            traffic=self.traffic.rows(),
        )

    def perform_query(self, stream):
        with LOCK:
            if self.clients or self.device["owner"]:
                self.pending = False
                self.query_note = "设备使用中，查询已取消"
                return
        result = read_identity(stream)
        with LOCK:
            self.live_sn = result.get("batch_num")
            self.live_version = result.get("version")
            missing = []
            if not self.live_sn:
                missing.append("SN")
            if not self.live_version:
                missing.append("版本")
            self.query_note = ("未收到" + "、".join(missing)) if missing else "查询成功"
            self.pending = False
            event(self.device["name"] + " · " + self.query_note)

    def run(self):
        while not STOP.is_set():
            with LOCK:
                enabled = self.allowed and self.device["active"]
                generation = self.generation
            if not enabled:
                STOP.wait(0.5)
                continue
            try:
                with socket.create_connection((self.host, self.port), 2) as stream:
                    stream.settimeout(0.5)
                    with LOCK:
                        self.connected = time.monotonic()
                        self.monitor = stream.getsockname()
                        self.traffic = Traffic()
                    while not STOP.is_set():
                        with LOCK:
                            if generation != self.generation:
                                break
                            requested = self.pending
                        if requested:
                            self.perform_query(stream)
                            continue
                        try:
                            data = stream.recv(65536)
                        except socket.timeout:
                            continue
                        if not data:
                            break
                        with LOCK:
                            if generation != self.generation:
                                break
                            self.last = time.monotonic()
                            self.total += len(data)
                            self.traffic.feed(data)
            except OSError:
                pass
            finally:
                with LOCK:
                    self.connected = 0
                    self.live_version = self.live_sn = None
                    self.query_note = "连接中断" if self.pending else ""
                    self.pending = False
            STOP.wait(3)


CHANNELS = [Channel(c["port"], c["source"], c["baud"], d) for d in DEVICES for c in d["channels"]]
LOCAL_PORTS = {ch.port for ch in CHANNELS if ch.host == LOCAL}
remote_seen = -100
remote_clients = {}
transport_name = ""
agent_message = "未收到上报"
native = False


def publish(ports, transport):
    global remote_clients, remote_seen, agent_message, transport_name
    with LOCK:
        remote_clients = ports
        remote_seen = time.monotonic()
        agent_message = "远端上报超时"
        transport_name = transport


def read_agent():
    global agent_message
    key = KEY_FILE.read_bytes()
    previous = 0
    while not STOP.is_set():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.settimeout(1)
            try:
                udp.bind(CENTRAL)
            except OSError:
                agent_message = "UDP 18748 绑定失败，检查本机地址或端口占用"
                STOP.wait(4)
                continue
            while not STOP.is_set():
                try:
                    data, source = udp.recvfrom(16384)
                    if source[0] != REMOTE:
                        continue
                    result = decode(data, key, previous)
                    if not result:
                        agent_message = "UDP 上报未通过校验，请核对配对程序和两端时间"
                        continue
                    previous, ports = result
                    publish(ports, "UDP")
                    udp.sendto(hmac.digest(key, b"ack" + data, "sha256"), source)
                except (OSError, ValueError, TypeError):
                    continue


def fallback():
    key = KEY_FILE.read_bytes()
    while not STOP.wait(2):
        if transport_name == "UDP" and time.monotonic() - remote_seen < 5:
            continue
        try:
            ports = poll_agent(POLL_ADDRESS, key)
            if transport_name != "UDP" or time.monotonic() - remote_seen >= 5:
                publish(ports, "TCP")
        except (OSError, ValueError):
            continue


def agent_status(now):
    if not REMOTE:
        return "本机模式"
    age = now - remote_seen
    if age < 7:
        return f"远端采集在线 · {transport_name} · {int(age)} 秒前更新"
    return agent_message + f" · 检查 {REMOTE} 上的 RackAgent 与 TCP 18749"


def native_update(profiles):
    now = time.monotonic()
    with LOCK:
        for ch in CHANNELS:
            if ch.host != LOCAL:
                continue
            item = profiles.get(ch.port)
            if not item or not item[1] or not ch.allowed or not ch.device["active"]:
                ch.connected = 0
                ch.native_total = 0
                ch.live_sn = ch.live_version = None
                continue
            snap = item[0]
            ch.actual_baud = snap.baudrate
            ch.live_sn = snap.batch_num
            ch.live_version = snap.version
            if not ch.connected:
                ch.connected = now
            delta = snap.serial_to_tcp_bytes - ch.native_total
            ch.native_total = snap.serial_to_tcp_bytes
            if delta > 0:
                ch.total += delta
                ch.last = now


def check_mapping():
    try:
        entries = json.loads(CONFIG.read_text(encoding="utf-8-sig"))["devices"]
        mapping = {
            int(d["tcp_port"]): (
                d["remote_host"] + ":" + str(d["remote_port"])
                if d.get("kind") == "tcp"
                else d["serial_port"]
            )
            for d in entries
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        mapping = {}
    with LOCK:
        for channel in CHANNELS:
            if channel.host != LOCAL:
                continue
            allowed = mapping.get(channel.port) == channel.com
            if allowed != channel.allowed:
                channel.allowed = allowed
                channel.generation += 1


def sample():
    previous = time.monotonic()
    while not STOP.wait(1):
        check_mapping()
        try:
            local = local_clients(list(tcp_rows()), LOCAL_PORTS)
        except OSError:
            local = {}
        now = time.monotonic()
        with LOCK:
            for channel in CHANNELS:
                channel.sample(now, now - previous, local)
        previous = now


def available(d, now):
    channels = [c for c in CHANNELS if c.device is d]
    if d["owner"] or not d["active"] or not channels:
        return False
    if d["host"] != LOCAL and now - remote_seen >= 7:
        return False
    return all(
        c.clients == []
        and not c.pending
        and c.status(now) == "有数据"
        and (not c.live_sn or not d["sn"] or c.live_sn == d["sn"])
        for c in channels
    )


def change_usage(device_id, action, owner, revision):
    if not isinstance(owner, str) or not owner.strip() or len(owner) > 40:
        raise ValueError
    owner = owner.strip()
    with LOCK:
        device = next(d for d in DEVICES if d["id"] == device_id)
        if revision != device["revision"]:
            return False
        if action == "release":
            if device["owner"] != owner:
                return False
            return save(dict(device, owner=""))
        if action != "claim" or not available(device, time.monotonic()):
            return False
    # Refresh connection evidence before committing. Do not hold the UI lock during I/O.
    local = device["host"] == LOCAL
    if local:
        peers = local_clients(list(tcp_rows()), LOCAL_PORTS)
    else:
        try:
            peers = poll_agent(POLL_ADDRESS, KEY_FILE.read_bytes())
        except (OSError, ValueError):
            peers = None
    with LOCK:
        if not available(device, time.monotonic()) or revision != device["revision"]:
            return False
        for ch in CHANNELS:
            if ch.device is not device:
                continue
            if local:
                clients = peers.get(ch.port)
            elif peers is not None:
                clients = excluding_monitor(peers.get(str(ch.port)), ch.monitor)
            else:
                if time.monotonic() - remote_seen > 3:
                    return False
                clients = excluding_monitor(remote_clients.get(str(ch.port)), ch.monitor)
            if clients != []:
                return False
        return save(dict(device, owner=owner))


def native_payload(port, data):
    with LOCK:
        for ch in CHANNELS:
            if ch.host == LOCAL and ch.port == port and ch.allowed and ch.device["active"]:
                ch.traffic.feed(data)


def snapshot():
    with LOCK:
        now = time.monotonic()
        return dict(
            time=time.strftime("%H:%M:%S"),
            devices=[dict(d, available=available(d, now)) for d in DEVICES],
            native=native,
            agent=agent_status(now),
            remote=REMOTE,
            catalog=len(NAMES),
            analysis=ANALYZER.is_file(),
            channels=[c.info(now) for c in CHANNELS],
            events=list(EVENTS),
        )


class ThreadingHTTPServer(BaseServer):
    allow_reuse_address = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, mime="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") != URL[7:]:
            return self.send_error(403)
        if self.path == "/":
            page = (ROOT / "index.html").read_text(encoding="utf-8").replace("SESSION_TOKEN", TOKEN)
            self.reply(page.encode(), "text/html")
        elif self.path == "/profiles":
            page = (
                (ROOT / "profiles.html").read_text(encoding="utf-8").replace("SESSION_TOKEN", TOKEN)
            )
            self.reply(page.encode(), "text/html")
        elif self.path == "/plan":
            self.reply((ROOT / "rack-plan.html").read_bytes(), "text/html")
        elif self.path == "/status":
            with LOCK:
                payload = json.dumps(snapshot()).encode()
            self.reply(payload)
        else:
            self.send_error(404)

    def do_POST(self):
        if self.headers.get("X-Session") != TOKEN or self.headers.get("Host") != URL[7:]:
            return self.send_error(403)
        if self.path == "/stop" and not native:
            self.reply(b"{}")
            STOP.set()
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if self.path == "/analyze":
            try:
                length = int(self.headers["Content-Length"])
                if not 0 < length < 512:
                    raise ValueError
                request = json.loads(self.rfile.read(length))
                if not ANALYZER.is_file():
                    return self.send_error(503)
                args = [str(ANALYZER), "--ui"]
                sample = None
                if request.get("id"):
                    with LOCK:
                        ch = next(c for c in CHANNELS if c.id == request["id"])
                        raw = ch.traffic.sample()
                        if not raw or not ch.device["active"]:
                            return self.send_error(409)
                    folder = ROOT / "samples"
                    folder.mkdir(exist_ok=True)
                    filename = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3) + ".dat"
                    sample = folder / f"{ch.host}_{ch.port}_{filename}"
                    with sample.open("xb") as output:
                        output.write(raw)
                    args.append(str(sample))
                subprocess.Popen(args, cwd=PACKAGE)
                return self.reply(json.dumps(dict(path=str(sample) if sample else "")).encode())
            except (ValueError, TypeError, KeyError, StopIteration, AttributeError):
                return self.send_error(400)
            except OSError:
                return self.send_error(503)
        if self.path == "/usage":
            try:
                length = int(self.headers["Content-Length"])
                if not 0 < length < 1024:
                    raise ValueError
                data = json.loads(self.rfile.read(length))
                if not change_usage(data["id"], data["action"], data["owner"], data["revision"]):
                    return self.send_error(409)
            except (TypeError, KeyError, ValueError, StopIteration):
                return self.send_error(400)
            except OSError:
                return self.send_error(503)
            return self.reply(b"{}")
        if self.path == "/query":
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size < 512:
                    raise ValueError
                data = json.loads(self.rfile.read(size))
                with LOCK:
                    ch = next(c for c in CHANNELS if c.id == data["id"] and not c.baud)
                    if (
                        not ch.connected
                        or ch.pending
                        or ch.clients
                        or ch.device["owner"]
                        or not ch.device["active"]
                        or not ch.allowed
                        or (ch.clients is None and data.get("confirmed") is not True)
                    ):
                        return self.send_error(409)
                    ch.pending = True
                    ch.query_note = "正在查询版本与 SN"
                return self.reply(b"{}")
            except (ValueError, TypeError, KeyError, StopIteration):
                return self.send_error(400)
        if self.path != "/save":
            return self.send_error(404)
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size < 65536:
                raise ValueError
            if not save(json.loads(self.rfile.read(size))):
                return self.send_error(409)
        except (ValueError, TypeError, KeyError, StopIteration):
            return self.send_error(400)
        except OSError:
            return self.send_error(500)
        self.reply(b"{}")


def existing_bridge():
    if any(state == 2 and port in LOCAL_PORTS for state, addr, port, *_ in tcp_rows()):
        return True
    listing = subprocess.check_output(
        ["tasklist.exe", "/FO", "CSV", "/NH", "/FI", "IMAGENAME eq SerialLanBridge*.exe"],
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return b"seriallanbridge" in listing.lower()


def main():
    global native
    try:
        server = ThreadingHTTPServer(ADDRESS, Handler)
    except OSError:
        import urllib.request

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(URL + "/status", timeout=3) as res:
            if "channels" in json.load(res):
                webbrowser.open(URL)
        return
    ensure_key(KEY_FILE)
    if not (ROOT / "site.json").exists():
        (ROOT / "site.json").write_bytes((ROOT / "site.example.json").read_bytes())
    if not (ROOT / "devices.json").exists():
        (ROOT / "devices.json").write_bytes(inventory_path().read_bytes())
    native = SITE["integrated_bridge"] and not existing_bridge()
    check_mapping()
    for ch in CHANNELS:
        if ch.host != LOCAL or not native:
            threading.Thread(target=ch.run, daemon=True).start()
    tasks = [sample, server.serve_forever]
    if REMOTE:
        tasks.extend([read_agent, fallback])
    for task in tasks:
        threading.Thread(target=task, daemon=True).start()
    webbrowser.open(URL)
    try:
        if native:
            from serial_lan_bridge import app

            app.MainWindow.dashboard_url = URL
            app.MainWindow.hub_update = staticmethod(native_update)
            app.MainWindow.hub_payload = staticmethod(native_payload)
            app.main([])
        else:
            STOP.wait()
    finally:
        STOP.set()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
