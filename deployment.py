"""Portable site configuration shared by ReceiverHub and its remote agent."""

import json
import secrets
import sys
from ipaddress import IPv4Address
from pathlib import Path

ROOT = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
KEY_FILE = ROOT / "pairing.key"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def port_number(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError(f"端口无效 {value!r}")
    return value


def load_site(folder):
    config = folder / "site.json"
    site = read_json(config if config.exists() else folder / "site.example.json")
    port_number(site["web_port"])
    if type(site["integrated_bridge"]) is not bool:
        raise ValueError("integrated_bridge 必须为 true 或 false")
    if site["remote_ip"]:
        for field in ("remote_ip", "central_ip"):
            address = IPv4Address(site[field])
            if address.is_loopback or address.is_multicast or address.is_unspecified:
                raise ValueError(f"{field} 需要填写局域网 IPv4 地址")
        if site["remote_ip"] == site["central_ip"]:
            raise ValueError("两台电脑的地址必须不同")
        if not site["remote_ports"]:
            raise ValueError("请指定需要监测的远端端口")
    for port in site["remote_ports"]:
        port_number(port)
    return site


SITE = load_site(ROOT)
REMOTE = SITE["remote_ip"] or None
CENTRAL = (SITE["central_ip"], 18748)
REMOTE_PORTS = set(SITE["remote_ports"])


def inventory_path():
    path = ROOT / "devices.json"
    return path if path.exists() else ROOT / "devices.example.json"


def inventory(path, remote):
    devices = read_json(path)
    if not isinstance(devices, list) or not devices:
        raise ValueError("请配置至少一台设备")
    ids, endpoints = set(), set()
    for d in devices:
        if not d["id"] or d["id"] in ids or not d["name"].strip():
            raise ValueError("设备 ID 必须唯一，名称不能为空")
        ids.add(d["id"])
        host = d["host"]
        if not host or host not in ("127.0.0.1", remote) or not d["channels"]:
            raise ValueError(f"{d['id']} 的主机或通道配置无效")
        for field in ("sn", "board", "version"):
            d.setdefault(field, "")
        for channel in d["channels"]:
            port = port_number(channel["port"])
            if host == remote and port not in REMOTE_PORTS:
                raise ValueError(f"远端端口 {port} 未列入 remote_ports")
            if (host, port) in endpoints:
                raise ValueError(f"通道重复 {host}:{port}")
            endpoints.add((host, port))
            if not channel["source"] or type(channel["baud"]) is not int or channel["baud"] < 0:
                raise ValueError("请核对通道来源和波特率")
    return devices


def ensure_key(path):
    try:
        with path.open("xb") as output:
            output.write(secrets.token_bytes(32))
    except FileExistsError:
        if path.stat().st_size != 32:
            raise ValueError("pairing.key 长度异常，请从原配对备份恢复")


def dashboard_page(template):
    return template.replace(
        "<!--DASHBOARD-->", (ROOT / "dashboard.html").read_text(encoding="utf-8")
    )
