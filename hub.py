"""ReceiverHub. Local central console for SerialLanBridge, Python 3.12."""

import collections
from ipaddress import IPv4Address, IPv4Network
import zipfile
import shutil
import logging
from logging.handlers import RotatingFileHandler
import getpass
import uuid
from deployment import REMOTE_PORTS
import hmac
import json
import secrets
import socket
import subprocess
import threading
import tempfile
import time
import webbrowser
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer as BaseServer

from deployment import CENTRAL, KEY_FILE, REMOTE, ROOT, SITE, ensure_key, inventory, inventory_path
from occupancy import (
    decode,
    excluding_monitor,
    local_clients,
    poll_agent,
    tcp_rows,
)
from serial_lan_bridge.config import default_config_path
from serial_lan_bridge.identity import read_identity
from serial_lan_bridge.startup import FirstBurst
from traffic import ANALYZER, NAMES, PACKAGE, Traffic

CONFIG = default_config_path()
SETTINGS = ROOT / "settings.json"
ADDRESS = ("127.0.0.1", SITE["web_port"])
URL = "http://%s:%d" % ADDRESS
TOKEN = secrets.token_hex(24)
LOCK = threading.RLock()
EXPORT_LOCK = threading.Lock()
EVENTS = collections.deque(maxlen=100)
STOP = threading.Event()
LOCAL = "127.0.0.1"
lan_url = ""
DEVICES = inventory(inventory_path(), REMOTE)
PROFILE_FIELDS = dict(
    target_version=100, purpose=4000, project=160, contact=100, wiring=1500, limits=1500, model=100
)
FIELDS = dict(
    name=40, position=40, note=120, owner=40, sn=48, customer=100, version=100, **PROFILE_FIELDS
)
STATES = {"在架", "已下架", "维修中", "已报废"}
TRACKED = (
    "name",
    "sn",
    "version",
    "target_version",
    "waitlist",
    "customer",
    "project",
    "position",
    "owner",
    "lifecycle",
    "host",
    "channels",
    "reason",
    "purpose",
    "active",
    "mapping_issue",
    "review",
    "model",
    "note",
    "contact",
    "limits",
    "wiring",
)


def prepare(base, previous):
    d = dict.fromkeys(FIELDS, "")
    d.update(
        dict(
            position="工作电脑" if base["host"] == LOCAL else "远端电脑",
            active=True,
            revision=0,
            lifecycle="在架",
            history=[],
            waitlist=[],
            offer_until=0,
            reason="",
            review=False,
            detected_sn="",
            since="",
            mapping_issue="",
            asset_id="RX-"
            + uuid.uuid5(uuid.NAMESPACE_URL, "receiver-hub/" + base["id"]).hex[:12].upper(),
        )
    )
    d.update(base)
    d.update(previous)
    return d


def restore(inventory_rows, saved):
    records = []
    for row in inventory_rows:
        prefs = saved.get(row["id"], {})
        if not prefs.get("binding_override"):
            prefs = {k: v for k, v in prefs.items() if k not in ("host", "channels")}
        records.append(prepare(row, prefs))
    existing = {d["id"] for d in records}
    for key, archived in saved.items():
        if key not in existing and archived.get("asset_id"):
            recovered = prepare(archived, {})
            if recovered["lifecycle"] == "在架" and not recovered.get("created"):
                recovered = record(
                    recovered,
                    dict(
                        lifecycle="已下架",
                        active=False,
                        owner="",
                        customer="",
                        project="",
                        position="未部署",
                    ),
                    "台账移除",
                    "系统",
                )
            records.append(recovered)
    return records


def event(message):
    EVENTS.appendleft([time.strftime("%H:%M:%S"), message])


def record(d, changes, action, operator=""):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    updated = {**d, **changes, "revision": d["revision"] + 1}
    if updated["lifecycle"] != d["lifecycle"] or action == "重新绑定":
        updated["since"] = stamp
        if updated["lifecycle"] != "在架":
            updated.update(waitlist=[], offer_until=0)
    entry = dict(
        time=stamp,
        action=action,
        operator=str(operator or getpass.getuser())[:60],
        before={k: d[k] for k in TRACKED},
        after={k: updated[k] for k in TRACKED},
    )
    updated["history"] = [*d["history"], entry]
    return updated


saved = json.loads(SETTINGS.read_text(encoding="utf-8-sig")) if SETTINGS.exists() else {}
DEVICES = restore(DEVICES, saved)


def commit(*updates):
    # One replacement publishes both sides of a swap and their histories.
    by_id = {d["id"]: d for d in DEVICES}
    proposed = {**saved, **by_id, **{d["id"]: d for d in updates}}
    temp = SETTINGS.with_suffix(".tmp")
    temp.write_text(json.dumps(proposed, ensure_ascii=False, indent=2), encoding="utf-8")
    if SETTINGS.exists():
        backup = SETTINGS.with_suffix(".bak.tmp")
        shutil.copyfile(SETTINGS, backup)
        backup.replace(SETTINGS.with_suffix(".bak"))
    temp.replace(SETTINGS)
    for updated in updates:
        current = by_id.get(updated["id"])
        if current is None:
            DEVICES.append(updated)
        else:
            if current["active"] != updated["active"]:
                for ch in CHANNELS:
                    if ch.device is current:
                        ch.generation += 1
            current.update(updated)
        if updated["history"]:
            event(updated["name"] + " · " + updated["history"][-1]["action"])


def save(data):
    with LOCK:
        d = next(d for d in DEVICES if d["id"] == data["id"])
        if data["revision"] != d["revision"]:
            return False
        changes = {k: str(data.get(k, d[k])).strip() for k in FIELDS}
        if (
            any(len(changes[k]) > n for k, n in FIELDS.items())
            or not changes["name"]
            or not changes["position"]
            or not isinstance(data["active"], bool)
        ):
            raise ValueError("请核对名称、位置和字段长度")
        if changes["sn"] != d["sn"]:
            if d["sn"]:
                raise ValueError("请通过更换设备处理 SN 变化")
            if changes["sn"] and any(other["sn"] == changes["sn"] for other in DEVICES):
                raise ValueError("SN 已存在")
        if d["lifecycle"] != "在架" and (
            changes["owner"] or changes["customer"] or changes["project"] or data["active"]
        ):
            raise ValueError("请先重新绑定设备")
        actions = []
        if changes["customer"] != d["customer"] or changes["project"] != d["project"]:
            actions.append("客户 / 项目切换")
            changes["review"] = False
        if changes["target_version"] != d["target_version"]:
            actions.append("更新目标版本")
        if changes["version"] != d["version"]:
            actions.append("固件变更")
            changes["review"] = not data.get("confirmed_project", False)
        if data.get("confirmed_project"):
            changes["review"] = False
            actions.append("项目已确认")
        if changes["owner"] != d["owner"]:
            if changes["owner"] and (
                d["owner"] or d["detected_sn"] or d["mapping_issue"] or d["waitlist"]
            ):
                raise ValueError("请先释放登记并核对设备绑定")
            actions.append("使用登记" if changes["owner"] else "释放登记")
        if changes["position"] != d["position"]:
            actions.append("位置变更")
        changes["active"] = data["active"]
        commit(record(d, changes, "、".join(actions) or "档案修改", data.get("operator")))
        return True


def identify(ch, sn, version):
    d = ch.device
    if not sn or d["lifecycle"] != "在架" or ch.retired:
        return
    if sn != d["sn"] and (d["sn"] or any(other["sn"] == sn for other in DEVICES if other is not d)):
        if d["detected_sn"] != sn:
            commit(record(d, dict(detected_sn=sn), "发现不同 SN · " + sn, "自动识别"))
        return
    changes = {}
    if not d["sn"]:
        changes["sn"] = sn
    if version and version != d["version"]:
        changes.update(version=version, review=bool(d["version"]))
    if d["detected_sn"] and not any(
        c.device is d and c.live_sn and c.live_sn != sn for c in CHANNELS
    ):
        changes["detected_sn"] = ""
    if changes:
        commit(
            record(
                d,
                changes,
                "自动识别固件变更" if "version" in changes and d["version"] else "核对设备信息",
                "自动识别",
            )
        )


def binding(data, old):
    host = data["host"]
    channels = data["channels"]
    position = data["position"].strip()
    if (
        not position
        or len(position) > 40
        or (host != LOCAL and host not in stations)
        or not host
        or not isinstance(channels, list)
        or not 1 <= len(channels) <= 32
    ):
        raise ValueError("请检查主机、位置和通道")
    occupied = {(ch.host, ch.port) for ch in CHANNELS if ch.device is not old}
    clean = []
    for c in channels:
        port, source, baud = c["port"], c["source"].strip(), c["baud"]
        if (
            not source
            or len(source) > 128
            or type(port) is not int
            or not 1 <= port <= 65535
            or type(baud) is not int
            or not 0 <= baud <= 20000000
        ):
            raise ValueError("请检查通道来源、波特率和端口")
        if (host, port) in occupied:
            raise ValueError("该通道已分配")
        if host != LOCAL and fresh(host, time.monotonic()):
            sources = reports[host][1].get("_sources")
            if sources is not None and sources.get(str(port)) != source:
                raise ValueError("与采集端最新映射不符，请重新扫描")
        if host == LOCAL and LOCAL_MAPPING.get(port) != source:
            raise ValueError("请先在本机网桥中创建对应映射")
        occupied.add((host, port))
        clean.append(dict(port=port, source=source, baud=baud))
    return dict(
        host=host,
        channels=clean,
        position=position,
        lifecycle="在架",
        active=True,
        reason="",
        mapping_issue="",
        binding_override=True,
        detected_sn="",
    )


def transition(data):
    with LOCK:
        d = next(item for item in DEVICES if item["id"] == data["id"])
        if d["revision"] != data["revision"]:
            return False
        action = data["action"]
        state = d["lifecycle"]
        valid = {
            "在架": {"下架", "送修", "报废", "重新绑定", "更换设备"},
            "已下架": {"重新绑定", "送修", "报废"},
            "维修中": {"维修完成", "报废"},
            "已报废": set(),
        }
        if action not in valid[state]:
            raise ValueError("当前状态无法执行该操作")
        if d["owner"] or any(c.pending or c.clients for c in CHANNELS if c.device is d):
            raise ValueError("请先释放登记并断开使用中的客户端")
        operator = data.get("operator")
        reason = str(data.get("reason", "")).strip()[:400]
        if action in ("送修", "报废") and not reason:
            raise ValueError("请填写原因")
        next_state = {"送修": "维修中", "报废": "已报废"}.get(action, "已下架")
        changes = dict(
            active=False,
            lifecycle=next_state,
            position="未部署",
            owner="",
            customer="",
            project="",
            reason=reason,
            review=False,
            mapping_issue="",
            detected_sn="",
            binding_override=True,
        )
        updates = []
        if action == "重新绑定":
            changes = binding(data, d)
        if action == "更换设备":
            sn = data["sn"].strip()
            name = data["name"].strip()
            if not sn or sn == d["sn"] or len(sn) > 48 or not name or len(name) > 40:
                raise ValueError("请填写新设备名称和不同的 SN")
            if d["detected_sn"] and sn != d["detected_sn"]:
                raise ValueError("请核对实测 SN")
            previous = next((other for other in DEVICES if other["sn"] == sn), None)
            if previous and previous["lifecycle"] != "已下架":
                raise ValueError("该 SN 已存在，请从资产库核对状态")
            link = dict(
                host=d["host"],
                channels=d["channels"],
                position=d["position"],
                active=True,
                binding_override=True,
                lifecycle="在架",
                reason="",
                detected_sn="",
                mapping_issue="",
            )
            if not previous:
                previous = prepare(
                    dict(
                        id=uuid.uuid4().hex,
                        name=name,
                        sn=sn,
                        created=True,
                        board="",
                        version="",
                        host=d["host"],
                        channels=[],
                        lifecycle="已下架",
                        position="未部署",
                    ),
                    {},
                )
            updates.append(record(previous, link, "换机上架", operator))
        commit(record(d, changes, action, operator), *updates)
        rebuild_channels(d)
        return True


class Channel:
    def __init__(self, port, com, baud, device):
        self.port, self.com, self.baud, self.device = port, com, baud, device
        self.host = device["host"]
        self.id = f"{self.host}:{port}"
        self.monitor = None
        self.mapping = ""
        self.retired = False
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
        self.startup = FirstBurst()
        self.last = self.connected = 0
        self.generation = 0

    def status(self, now):
        if not self.device["active"]:
            return "已暂停"
        if not self.allowed:
            return self.mapping or "待核对映射"
        if (
            self.host != LOCAL
            and fresh(self.host, now)
            and str(self.port) not in reports[self.host][1]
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
        elif fresh(self.host, now):
            peers = excluding_monitor(reports[self.host][1].get(str(self.port)), self.monitor)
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
        clients = (
            self.clients
            if now - heartbeat < 6 and (self.host == LOCAL or fresh(self.host, now))
            else None
        )
        return dict(
            id=self.id,
            clients=clients,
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
            startup_size=self.startup.size(),
            quality=self.traffic.quality(now),
        )

    def perform_query(self, stream):
        with LOCK:
            if (
                self.clients != []
                or self.device["owner"]
                or self.retired
                or (self.host != LOCAL and not fresh(self.host, time.monotonic()))
            ):
                self.pending = False
                self.query_note = "设备使用中，查询已取消"
                return
        result = read_identity(stream)
        with LOCK:
            if self.retired:
                return
            self.live_sn = result.get("batch_num")
            self.live_version = result.get("version")
            identify(self, self.live_sn, self.live_version)
            missing = []
            if not self.live_sn:
                missing.append("SN")
            if not self.live_version:
                missing.append("版本")
            self.query_note = ("未收到" + "、".join(missing)) if missing else "查询成功"
            self.pending = False
            event(self.device["name"] + " · " + self.query_note)

    def run(self):
        delay = 0.15
        while not STOP.is_set() and not self.retired:
            with LOCK:
                enabled = self.allowed and self.device["active"]
                generation = self.generation
            if not enabled:
                STOP.wait(2)
                continue
            try:
                with socket.create_connection((self.host, self.port), 2) as stream:
                    stream.settimeout(0.5)
                    try:
                        stream.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
                    except OSError:
                        pass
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
                            delay = 0.15
                            self.last = time.monotonic()
                            self.total += len(data)
                            self.startup.add(data)
                            self.traffic.feed(data)
            except OSError:
                pass
            finally:
                with LOCK:
                    self.startup.seal()
                    self.connected = 0
                    self.live_version = self.live_sn = None
                    self.query_note = "连接中断" if self.pending else ""
                    self.pending = False
            STOP.wait(delay)
            delay = min(5, delay * 2)


CHANNELS = [
    Channel(c["port"], c["source"], c["baud"], d)
    for d in DEVICES
    if d["lifecycle"] == "在架"
    for c in d["channels"]
]
LOCAL_PORTS = {ch.port for ch in CHANNELS if ch.host == LOCAL}

STATIONS = ROOT / "stations.json"
stations = set(json.loads(STATIONS.read_text("utf8")) if STATIONS.exists() else [])
if REMOTE:
    stations.add(REMOTE)
reports = {}
local_bauds = {}
native = False
agent_message = "未收到上报"


def register_station(data):
    host = str(IPv4Address(data["host"].strip()))
    if (
        not any(
            IPv4Address(host) in IPv4Network(n)
            for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        )
        or host == CENTRAL[0]
    ):
        raise ValueError("请填写另一台采集电脑的局域网 IPv4 地址")
    if not CENTRAL[0]:
        raise ValueError("请先在 site.json 填写 central_ip 并重启平台")
    with LOCK:
        if host not in stations:
            temp = STATIONS.with_suffix(".tmp")
            temp.write_text(json.dumps(sorted(stations | {host})), "utf8")
            temp.replace(STATIONS)
            stations.add(host)
            event("已登记采集电脑 " + host)
    return True


def pair(data):
    host = data["host"]
    if host not in stations:
        raise ValueError("请先登记采集电脑")
    folder = ROOT / "private-agents"
    folder.mkdir(exist_ok=True)
    target = folder / f"RackAgent-{host}.zip"
    cfg = dict(
        central_ip=CENTRAL[0],
        remote_ip=host,
        remote_ports=sorted(REMOTE_PORTS or {4200}),
        web_port=ADDRESS[1],
        integrated_bridge=False,
        analysis_dir="",
        discover_bridge=True,
    )
    if not (ROOT / "RackAgent.exe").is_file():
        raise ValueError("请将新版 RackAgent.exe 放在平台目录")
    with LOCK:
        with zipfile.ZipFile(target.with_suffix(".tmp"), "w") as z:
            z.write(ROOT / "RackAgent.exe", "RackAgent.exe")
            z.write(KEY_FILE, "pairing.key")
            z.writestr("site.json", json.dumps(cfg, indent=2))
        target.with_suffix(".tmp").replace(target)
    return True


PACKAGE_LOCK = threading.Lock()


def bridge_package(data):
    """One private distribution per site. Never include the central ledger."""
    if not CENTRAL[0]:
        raise ValueError("请先在 site.json 填写 central_ip 并重启平台")
    program = ROOT / "SerialLanBridge-Hub-v1.2.0.exe"
    if not program.is_file():
        program = ROOT / "SerialLanBridge-Hub.exe"
    if not program.is_file() or KEY_FILE.stat().st_size != 32:
        raise ValueError("请检查新版网桥程序和配对密钥")
    cfg = dict(
        central_ip=CENTRAL[0],
        remote_ip="",
        remote_ports=[],
        web_port=ADDRESS[1],
        integrated_bridge=False,
        analysis_dir="",
        discover_bridge=True,
        bridge_auto_join=True,
    )
    folder = ROOT / "private-agents"
    folder.mkdir(exist_ok=True)
    target = folder / "SerialLanBridge-Auto.zip"
    with PACKAGE_LOCK:
        temp = target.with_suffix(".tmp")
        try:
            with zipfile.ZipFile(temp, "w") as z:
                z.write(program, "SerialLanBridge-Hub.exe")
                z.write(KEY_FILE, "pairing.key")
                z.writestr("site.json", json.dumps(cfg, indent=2))
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    return True


def add_device(data):
    with LOCK:
        link = binding(data, None)
        name = data["name"].strip()
        sn = data.get("sn", "").strip()
        if not name or len(name) > 40 or len(sn) > 48:
            raise ValueError("请核对设备名称与 SN")
        if sn and any(d["sn"] == sn for d in DEVICES):
            raise ValueError("该 SN 已登记，请从原档案重新绑定或添加通道")
        d = prepare(
            dict(
                id=uuid.uuid4().hex,
                name=name,
                sn=sn,
                created=True,
                board="",
                host=link["host"],
                channels=[],
                lifecycle="已下架",
                position="未部署",
            ),
            {},
        )
        commit(record(d, link, "新增设备", data.get("operator")))
        rebuild_channels(None)
        return True


def fresh(host, now, ttl=7):
    return host in reports and now - reports[host][0] < ttl


def publish(ports, transport, host):
    with LOCK:
        reports[host] = (time.monotonic(), ports, transport)


def discovery(now):
    result = {}
    for host in [LOCAL, *sorted(stations)]:
        local = host == LOCAL
        report = reports[host][1] if fresh(host, now) else {}
        sources = LOCAL_MAPPING if local else report.get("_sources", {})
        bauds = local_bauds if local else report.get("_bauds", {})
        result[host] = dict(
            status="本机" if local else agent_status(now, host),
            integrated=report.get("_bridge") == host,
            channels=[
                dict(
                    source=source,
                    port=int(port),
                    baud=bauds.get(port, 0),
                    assigned=next(
                        (
                            c.device["name"]
                            for c in CHANNELS
                            if c.port == int(port) and c.host == host
                        ),
                        "",
                    ),
                    listening=local or str(port) in report,
                )
                for port, source in sources.items()
            ],
        )
    return result


def accept_report(data, host, key, previous):
    result = decode(data, key, previous.get(host, 0))
    if not result:
        return False
    stamp, ports = result
    if not isinstance(ports, dict):
        return False
    if "_bridge" in ports:
        if ports["_bridge"] != host:
            return False
        if host not in stations:
            register_station(dict(host=host))
    elif host not in stations:
        return False
    previous[host] = stamp
    publish(ports, "UDP", host)
    return True


def read_agent():
    global agent_message
    key = KEY_FILE.read_bytes()
    previous = {}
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
                    if not accept_report(data, source[0], key, previous):
                        continue
                    udp.sendto(hmac.digest(key, b"ack" + data, "sha256"), source)
                except (OSError, ValueError, TypeError):
                    continue


def fallback(host):
    key = KEY_FILE.read_bytes()
    delay = 2
    while not STOP.wait(delay):
        if fresh(host, time.monotonic(), 5) and reports[host][2] == "UDP":
            continue
        try:
            ports = poll_agent((host, 18749), key)
            delay = 2
            if not fresh(host, time.monotonic(), 5) or reports[host][2] != "UDP":
                publish(ports, "TCP", host)
        except (OSError, ValueError):
            delay = min(20, delay * 2)


def watch_stations():
    started = set()
    while not STOP.wait(1):
        with LOCK:
            for host in stations - started:
                threading.Thread(target=guarded, args=(fallback, host), daemon=True).start()
                started.add(host)


def agent_status(now, host=None):
    if not host:
        return "　".join(x + " " + agent_status(now, x) for x in sorted(stations)) or "本机模式"
    if fresh(host, now):
        stamp, _, transport = reports[host]
        label = "网桥直连" if reports[host][1].get("_bridge") == host else "采集在线"
        return f"{label} · {transport} · {int(now - stamp)} 秒前"
    return ("上报超时" if host in reports else agent_message) + " · 检查网桥或旧版采集端"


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
            if (ch.live_sn, ch.live_version) != (snap.batch_num, snap.version):
                ch.live_sn = snap.batch_num
                ch.live_version = snap.version
                try:
                    identify(ch, ch.live_sn, ch.live_version)
                except OSError:
                    event("自动识别写入失败")
            if not ch.connected:
                ch.connected = now
            delta = snap.serial_to_tcp_bytes - ch.native_total
            ch.native_total = snap.serial_to_tcp_bytes
            if delta > 0:
                ch.total += delta
                ch.last = now


LOCAL_MAPPING = {}


def rebuild_channels(changed):
    for ch in list(CHANNELS):
        if ch.device is changed:
            ch.retired = True
            ch.generation += 1
            CHANNELS.remove(ch)
    new = []
    for device in DEVICES:
        if device["lifecycle"] != "在架" or any(c.device is device for c in CHANNELS):
            continue
        for c in device["channels"]:
            new.append(Channel(c["port"], c["source"], c["baud"], device))
    CHANNELS.extend(new)
    LOCAL_PORTS.clear()
    LOCAL_PORTS.update(ch.port for ch in CHANNELS if ch.host == LOCAL)
    check_mapping()
    for ch in new:
        if not native or ch.host != LOCAL:
            threading.Thread(target=guarded, args=(ch.run,), daemon=True).start()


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
        mapping = None
    with LOCK:
        LOCAL_MAPPING.clear()
        LOCAL_MAPPING.update(mapping or {})
        local_bauds.clear()
        if mapping:
            local_bauds.update(
                {
                    int(x["tcp_port"]): x.get("baudrate", 0) if x.get("kind") != "tcp" else 0
                    for x in entries
                }
            )
        for d in DEVICES:
            if d["lifecycle"] != "在架":
                continue
            local = d["host"] == LOCAL
            sources = (
                mapping
                if local
                else reports[d["host"]][1].get("_sources")
                if fresh(d["host"], time.monotonic())
                else None
            )
            issues = []
            for ch in CHANNELS:
                if ch.device is not d:
                    continue
                port = ch.port if local else str(ch.port)
                if sources is None:
                    issue = "配置不可读" if local else ""
                elif port not in sources:
                    issue = "映射已移除"
                elif sources[port] != ch.com:
                    issue = "映射已变更"
                else:
                    issue = ""
                ch.mapping = issue
                if issue:
                    issues.append(issue)
                allowed = not issue
                if ch.allowed != allowed:
                    ch.allowed = allowed
                    ch.generation += 1
            if sources is None:
                continue
            status = issues[0] if issues else ""
            if status != d["mapping_issue"]:
                try:
                    commit(record(d, dict(mapping_issue=status), status or "映射恢复", "系统"))
                except OSError:
                    event("映射变化写入失败，请检查台账目录权限")


BOOT = time.monotonic()
heartbeat = BOOT


def health():
    now = time.monotonic()
    return dict(
        ok=now - heartbeat < 6,
        uptime=int(now - BOOT),
        sample_age=round(now - heartbeat, 1),
        channels=len(CHANNELS),
        stations={h: fresh(h, now) for h in sorted(stations)},
    )


def guarded(fn, *args):
    while not STOP.is_set():
        try:
            fn(*args)
            return
        except Exception:
            logging.exception("Background task failed: %s", fn.__name__)
            event("后台任务异常，3 秒后恢复 · " + fn.__name__)
            STOP.wait(3)


def sample():
    global heartbeat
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
        heartbeat = previous = now
        process_queue()


def available(d, now, channels=None, ignore_queue=False):
    if d.get("waitlist") and not ignore_queue:
        return False
    if channels is None:
        channels = [c for c in CHANNELS if c.device is d]
    if (
        now - heartbeat >= 6
        or d["lifecycle"] != "在架"
        or d["detected_sn"]
        or d["mapping_issue"]
        or d["owner"]
        or not d["active"]
        or not channels
        or len(channels) != len(d["channels"])
    ):
        return False
    if d["host"] != LOCAL and not fresh(d["host"], now):
        return False
    return all(
        c.clients == []
        and not c.pending
        and c.status(now) == "有数据"
        and (not c.live_sn or not d["sn"] or c.live_sn == d["sn"])
        for c in channels
    )


def process_queue():
    """Start the head's grace period only when every channel is usable."""
    with LOCK:
        if not any(d["waitlist"] for d in DEVICES):
            return
        now, wall = time.monotonic(), time.time()
        updates = []
        for d in DEVICES:
            waiting = d["waitlist"]
            if not waiting:
                continue
            until = d["offer_until"]
            free = available(d, now, ignore_queue=True)
            if until and not free:
                updates.append(record(d, dict(offer_until=0), "预约暂停", "系统"))
            elif until and until <= wall:
                updates.append(
                    record(
                        d,
                        dict(waitlist=waiting[1:], offer_until=0),
                        "预约到期 · " + waiting[0],
                        "系统",
                    )
                )
            elif free and not until:
                updates.append(
                    record(
                        d, dict(offer_until=int(wall) + 900), "预约可领取 · " + waiting[0], "系统"
                    )
                )
        if updates:
            commit(*updates)


def queue_action(d, action, name):
    waiting = d["waitlist"]
    if d["lifecycle"] != "在架":
        return False
    if action == "join":
        if d["owner"] == name or name in waiting or len(waiting) >= 100 or not d["active"]:
            return False
        change = dict(waitlist=[*waiting, name])
    else:
        if name not in waiting:
            return False
        change = dict(waitlist=[x for x in waiting if x != name])
        if waiting[0] == name:
            change["offer_until"] = 0
    commit(record(d, change, "加入预约" if action == "join" else "取消预约", name))
    return True


def may_claim(d, owner):
    if d["waitlist"] and (d["waitlist"][0] != owner or d["offer_until"] <= time.time()):
        return False
    return available(d, time.monotonic(), ignore_queue=True)


def change_usage(device_id, action, owner, revision):
    if not isinstance(owner, str) or not owner.strip() or len(owner) > 40:
        raise ValueError
    owner = owner.strip()
    with LOCK:
        device = next(d for d in DEVICES if d["id"] == device_id)
        if revision != device["revision"]:
            return False
        if action in ("join", "cancel"):
            return queue_action(device, action, owner)
        if action == "release":
            if device["owner"] != owner:
                return False
            return save(dict(device, owner="", operator=owner))
        if action != "claim" or not may_claim(device, owner):
            return False
    # Refresh connection evidence before committing. Do not hold the UI lock during I/O.
    local = device["host"] == LOCAL
    if local:
        peers = local_clients(list(tcp_rows()), LOCAL_PORTS)
    else:
        try:
            peers = poll_agent((device["host"], 18749), KEY_FILE.read_bytes())
        except (OSError, ValueError):
            peers = None
    with LOCK:
        if not may_claim(device, owner) or revision != device["revision"]:
            return False
        for ch in CHANNELS:
            if ch.device is not device:
                continue
            if local:
                clients = peers.get(ch.port)
            elif peers is not None:
                clients = excluding_monitor(peers.get(str(ch.port)), ch.monitor)
            else:
                if not fresh(device["host"], time.monotonic(), 3):
                    return False
                clients = excluding_monitor(
                    reports[device["host"]][1].get(str(ch.port)), ch.monitor
                )
            if clients != []:
                return False
        commit(
            record(
                device,
                dict(owner=owner, waitlist=device["waitlist"][1:], offer_until=0),
                "使用登记",
                owner,
            )
        )
        return True


def native_payload(port, data):
    with LOCK:
        for ch in CHANNELS:
            if ch.host == LOCAL and ch.port == port and ch.allowed and ch.device["active"]:
                ch.startup.add(data)
                ch.traffic.feed(data)


def firmware_check(d, ports):
    target = d.get("target_version", "").strip()
    actual = sorted({c.live_version for c in ports if c.live_version and c.connected and c.allowed})
    if d.get("detected_sn"):
        return "身份待核对"
    if len(actual) > 1:
        return "通道版本冲突"
    if not target:
        return "未设目标"
    if not actual:
        return "待实测"
    return "一致" if actual[0].strip().casefold() == target.casefold() else "固件不符"


def batch_edit(data):
    fields = data["fields"]
    rows = data["devices"]
    operator = data["operator"].strip()
    if (
        not operator
        or len(operator) > 60
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= 300
    ):
        raise ValueError("请填写操作人并选择 1 至 300 台在架设备")
    if (
        not isinstance(fields, dict)
        or not fields
        or not set(fields)
        <= {"target_version", "customer", "project", "contact", "purpose", "model"}
    ):
        raise ValueError("请核对批量修改字段")
    if any(
        not isinstance(v, str) or not v.strip() or len(v) > FIELDS[k] for k, v in fields.items()
    ):
        raise ValueError("字段内容无效或过长")
    fields = {k: v.strip() for k, v in fields.items()}
    with LOCK:
        by_id = {d["id"]: d for d in DEVICES if d["lifecycle"] == "在架"}
        updates = []
        for row in rows:
            d = by_id.pop(row["id"], None)
            if not d or d["revision"] != row["revision"]:
                return False
            if any(d[k] != v for k, v in fields.items()):
                updates.append(record(d, fields, "批量修改档案", operator))
        if updates:
            commit(*updates)
        return True


def asset_label(device_id):
    import segno
    from urllib.parse import quote

    with LOCK:
        asset = next(d["asset_id"] for d in DEVICES if d["id"] == device_id)
    value = lan_url + "#asset=" + quote(asset, safe="") if lan_url else asset
    return dict(value=value, image=segno.make(value, micro=False, error="m").png_data_uri(scale=8))


def describe(d, now):
    public = {k: v for k, v in d.items() if k != "history"}
    public["available"] = available(d, now)
    public["history_count"] = len(d["history"])
    public["firmware_changes"] = sum("固件" in e["action"] for e in d["history"])
    public["former_customers"] = list(
        dict.fromkeys(
            e["before"]["customer"]
            for e in reversed(d["history"])
            if e["before"]["customer"] and e["before"]["customer"] != d["customer"]
        )
    )
    return public


LAN_FIELDS = tuple(k for k in FIELDS if k != "owner")


def lan_profile(device_id, fields=None, revision=None, operator=None):
    with LOCK:
        d = next((x for x in DEVICES if x["id"] == device_id and x["lifecycle"] == "在架"), None)
        if d is None:
            return None
        if fields is None:
            return dict(
                id=d["id"],
                revision=d["revision"],
                review=d["review"],
                fields={k: d[k] for k in LAN_FIELDS},
            )
        if revision != d["revision"]:
            return False
        if any(
            k not in LAN_FIELDS or not isinstance(v, str)
            for k, v in fields.items()
            if k != "confirmed_project"
        ):
            raise ValueError("仅可修改设备档案字段")
        if type(fields.get("confirmed_project", False)) is not bool:
            raise ValueError("确认标记不正确")
        return save(
            dict(fields, id=device_id, revision=revision, active=d["active"], operator=operator)
        )


def lan_snapshot():
    """Internal board data. Always project through lan_view.filtered before sending."""
    with LOCK:
        now = time.monotonic()
        by_device = collections.defaultdict(list)
        channels = []
        for c in CHANNELS:
            by_device[id(c.device)].append(c)
            current = now - heartbeat < 6 and (c.host == LOCAL or fresh(c.host, now))
            channels.append(
                dict(
                    id=c.id,
                    state=c.status(now),
                    clients=c.clients if current else None,
                    speed=c.history[-1],
                    pending=c.pending,
                    source=c.com,
                )
            )
        devices = []
        for d in DEVICES:
            if d["lifecycle"] != "在架":
                continue
            ports = by_device[id(d)]
            reason = ""
            if not d["active"]:
                reason = "暂停监测"
            elif now - heartbeat >= 6:
                reason = "采样延迟"
            elif d["host"] != LOCAL and not fresh(d["host"], now):
                reason = "采集机失联"
            elif d["detected_sn"] or any(
                c.live_sn and d["sn"] and c.live_sn != d["sn"] for c in ports
            ):
                reason = "SN 待核对"
            elif d["mapping_issue"]:
                reason = d["mapping_issue"]
            elif not ports or len(ports) != len(d["channels"]):
                reason = "待核对映射"
            elif any(c.pending for c in ports):
                reason = "查询中"
            else:
                reason = next((c.status(now) for c in ports if c.status(now) != "有数据"), "")
                if not reason and any(c.clients is None for c in ports):
                    reason = "占用未知"
            row = {
                k: d.get(k, "")
                for k in (
                    "id",
                    "revision",
                    "name",
                    "host",
                    "position",
                    "channels",
                    "owner",
                    "lifecycle",
                    "asset_id",
                    "sn",
                    "model",
                    "board",
                    "customer",
                    "project",
                    "version",
                    "review",
                )
            }
            row.update(
                available=available(d, now, ports),
                issue=reason,
                target_version=d["target_version"],
                firmware=firmware_check(d, ports),
                waitlist=d["waitlist"],
                offer_until=d["offer_until"],
            )
            devices.append(row)
        return dict(time=time.strftime("%H:%M:%S"), devices=devices, channels=channels)


def overview(selected=""):
    from lan_view import filtered

    with LOCK:
        raw = lan_snapshot()
        board = filtered(raw, manage=True, board=True, local=True)
        now = time.monotonic()
        d = next((x for x in DEVICES if x["id"] == selected and x["lifecycle"] == "在架"), None)
        board.update(
            native=native,
            analysis=ANALYZER.is_file(),
            events=list(EVENTS),
            agent=agent_status(now) if now - heartbeat < 6 else "采样延迟，暂不可分配",
            devices=[
                dict(
                    {k: v for k, v in d.items() if k != "history"},
                    available=available(d, now),
                    history_count=len(d["history"]),
                )
            ]
            if d
            else [],
            channels=[c.info(now) for c in CHANNELS if c.device is d] if d else [],
        )
        return board


def snapshot():
    with LOCK:
        now = time.monotonic()
        return dict(
            time=time.strftime("%H:%M:%S"),
            devices=[describe(d, now) for d in DEVICES],
            mappings=LOCAL_MAPPING.copy(),
            remote_ports=sorted(REMOTE_PORTS),
            native=native,
            agent=agent_status(now) if now - heartbeat < 6 else "采样延迟，暂不可分配",
            remote=REMOTE or next(iter(stations), None),
            stations=discovery(now),
            lan_url=lan_url,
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
            from deployment import dashboard_page

            page = dashboard_page((ROOT / "index.html").read_text(encoding="utf-8"))
            self.reply(page.replace("SESSION_TOKEN", TOKEN).encode(), "text/html")
        elif self.path.partition("?")[0] == "/overview":
            from urllib.parse import parse_qs

            selected = parse_qs(self.path.partition("?")[2]).get("device", [""])[0]
            self.reply(json.dumps(overview(selected), ensure_ascii=False).encode())
        elif self.path == "/health":
            with LOCK:
                result = json.dumps(health()).encode()
            self.reply(result)
        elif self.path == "/history":
            with LOCK:
                payload = json.dumps({d["id"]: d["history"] for d in DEVICES}).encode()
            self.reply(payload)
        elif self.path.partition("?")[0] == "/profiles":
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

    def export_ledger(self):
        from ledger_export import export

        if not EXPORT_LOCK.acquire(blocking=False):
            return self.send_error(409)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 4096:
                return self.send_error(400)
            options = json.loads(self.rfile.read(size))
            with LOCK:
                # commit replaces channels and history lists instead of editing them in place.
                devices = [d.copy() for d in DEVICES]
            with tempfile.TemporaryFile() as output:
                export(output, devices, options)
                length = output.tell()
                output.seek(0)
                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
                self.send_header(
                    "Content-Disposition",
                    time.strftime('attachment; filename="ReceiverHub-%Y%m%d-%H%M%S.xlsx"'),
                )
                self.send_header("Content-Length", str(length))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                shutil.copyfileobj(output, self.wfile, 128 * 1024)
        except (ValueError, TypeError, RecursionError):
            self.send_error(400)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            logging.exception("Ledger export failed")
            self.send_error(500)
        finally:
            EXPORT_LOCK.release()

    def do_POST(self):
        if self.headers.get("X-Session") != TOKEN or self.headers.get("Host") != URL[7:]:
            return self.send_error(403)
        if self.path == "/export.xlsx":
            return self.export_ledger()
        if self.path == "/stop" and not native:
            self.reply(b"{}")
            STOP.set()
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if self.path == "/dispatch":
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size <= 4096:
                    raise ValueError
                self.reply(json.dumps(dispatch_plan(json.loads(self.rfile.read(size)))).encode())
            except (TypeError, KeyError, ValueError, AttributeError):
                self.send_error(400)
            return
        if self.path == "/backups":
            import station_backup

            try:
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 1024:
                    raise ValueError
                data = json.loads(self.rfile.read(length))
                action = data["action"]
                restored = ""
                if action == "create":
                    station_backup.create(ROOT, LOCK)
                elif action == "restore":
                    restored = station_backup.restore(ROOT, data["name"])
                elif action != "list":
                    raise ValueError
                self.reply(
                    json.dumps(
                        dict(
                            restored=restored,
                            files=[p.name for p in station_backup.inventory(ROOT)],
                        )
                    ).encode()
                )
            except (OSError, ValueError, KeyError, TypeError, StopIteration, zipfile.BadZipFile):
                self.send_error(400)
            return
        if self.path == "/asset-label":
            try:
                length = int(self.headers["Content-Length"])
                if not 0 < length < 1024:
                    raise ValueError
                self.reply(
                    json.dumps(asset_label(json.loads(self.rfile.read(length))["id"])).encode()
                )
            except (ValueError, KeyError, StopIteration, TypeError):
                self.send_error(400)
            return
        if self.path == "/startup.dat":
            try:
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 512:
                    raise ValueError
                channel_id = json.loads(self.rfile.read(length))["id"]
                with LOCK:
                    ch = next(c for c in CHANNELS if c.id == channel_id and c.device["active"])
                    raw = ch.startup.sample()
                if not raw:
                    return self.send_error(409)
                self.reply(raw, "application/octet-stream")
            except (ValueError, KeyError, StopIteration, TypeError):
                self.send_error(400)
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
                    ch = next(
                        c
                        for c in CHANNELS
                        if c.id == data["id"] and not (native and c.host == LOCAL)
                    )
                    if (
                        not ch.connected
                        or ch.pending
                        or ch.clients
                        or ch.device["owner"]
                        or not ch.device["active"]
                        or not ch.allowed
                        or ch.clients is None
                    ):
                        return self.send_error(409)
                    ch.pending = True
                    ch.query_note = "正在查询版本与 SN"
                return self.reply(b"{}")
            except (ValueError, TypeError, KeyError, StopIteration):
                return self.send_error(400)
        actions = {
            "/batch": batch_edit,
            "/save": save,
            "/life": transition,
            "/add": add_device,
            "/station": register_station,
            "/pair": pair,
            "/bridge-package": bridge_package,
        }
        if self.path not in actions:
            return self.send_error(404)
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size < 65536:
                raise ValueError
            change = actions[self.path]
            if not change(json.loads(self.rfile.read(size))):
                return self.send_error(409)
        except (ValueError, TypeError, KeyError, StopIteration, AttributeError) as exc:
            self.send_response(400)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"error": str(exc)}).encode())
            return
        except OSError:
            return self.send_error(500)
        self.reply(b"{}")


def existing_bridge():
    try:
        if any(state == 2 and port in LOCAL_PORTS for state, addr, port, *_ in tcp_rows()):
            return True
        # tasklist accepts a trailing wildcard only. Match versioned EXEs locally.
        listing = subprocess.check_output(
            ["tasklist.exe", "/FO", "CSV", "/NH"],
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        logging.warning("Could not determine bridge state, starting dashboard only")
        return True
    return any(
        line.lstrip(b'"').lower().startswith(b"seriallanbridge") for line in listing.splitlines()
    )


def dispatch_plan(data):
    from scheduling import recommend
    from lan_view import filtered

    with LOCK:
        items = filtered(lan_snapshot(), manage=True, board=True)["items"]
        purposes = {d["id"]: d["purpose"] for d in DEVICES}
        for item in items:
            item["purpose"] = purposes[item["id"]]
    return recommend(items, data)


def station_backups():
    import station_backup

    while not STOP.is_set():
        try:
            name = station_backup.create(ROOT, LOCK, auto=True)
            if name:
                event("站点已自动备份 · " + name)
        except (OSError, ValueError, zipfile.BadZipFile):
            event("自动备份失败，请检查磁盘和站点文件")
            logging.exception("station backup")
        STOP.wait(900)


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
    logging.basicConfig(
        handlers=[
            RotatingFileHandler(
                ROOT / "monitor.log",
                maxBytes=1024 * 1024,
                backupCount=2,
                encoding="utf8",
                delay=True,
            )
        ],
        level=logging.WARNING,
    )
    ensure_key(KEY_FILE)
    if not (ROOT / "site.json").exists():
        (ROOT / "site.json").write_bytes((ROOT / "site.example.json").read_bytes())
    if not (ROOT / "devices.json").exists():
        (ROOT / "devices.json").write_bytes(inventory_path().read_bytes())
    native = SITE["integrated_bridge"] and not existing_bridge()
    check_mapping()
    for ch in CHANNELS:
        if ch.host != LOCAL or not native:
            threading.Thread(target=guarded, args=(ch.run,), daemon=True).start()
    tasks = [sample, server.serve_forever, station_backups]
    if CENTRAL[0]:
        tasks.extend([read_agent, watch_stations])
    if (SITE.get("lan_readonly") is True or SITE.get("lan_management") is True) and CENTRAL[0]:
        global lan_url
        from lan_view import start_view

        try:
            lan_url = start_view(
                CENTRAL[0],
                ADDRESS[1],
                ROOT,
                lan_snapshot,
                subnets=SITE.get("lan_subnets"),
                management=SITE.get("lan_management") is True,
                profile=lan_profile,
                usage=change_usage,
            )
        except (OSError, ValueError) as exc:
            event("局域网看板未启动 " + str(exc))
    for task in tasks:
        threading.Thread(target=guarded, args=(task,), daemon=True).start()
    if not SITE.get("quiet_start"):
        threading.Thread(target=webbrowser.open, args=(URL,), daemon=True).start()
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
