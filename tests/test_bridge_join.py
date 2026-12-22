import json
import os
import socket
import threading
import time
import zipfile

import pytest

import hub
from occupancy import encode, poll_agent, report, decode

HOST = "192.168.10.41"
CENTRAL = "192.168.10.5"


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    key = os.urandom(32)
    monkeypatch.setattr(hub, "ROOT", tmp_path)
    monkeypatch.setattr(hub, "KEY_FILE", tmp_path / "pairing.key")
    hub.KEY_FILE.write_bytes(key)
    monkeypatch.setattr(hub, "STATIONS", tmp_path / "stations.json")
    monkeypatch.setattr(hub, "stations", set())
    monkeypatch.setattr(hub, "reports", {})
    monkeypatch.setattr(hub, "CENTRAL", (CENTRAL, 18748))
    return key


def test_signed_join_only_and_idempotent(isolated):
    key = isolated
    data = {"_bridge": HOST, "_sources": {"4561": "COM1"}, "_bauds": {"4561": 9600}, "4561": []}
    prev = {}
    for packet in (
        encode(data, os.urandom(32)),
        encode({"4561": []}, key),
        encode(dict(data, _bridge="192.168.10.42"), key),
    ):
        assert not hub.accept_report(packet, HOST, key, prev)
    assert not hub.stations and not hub.STATIONS.exists()
    packet = encode(data, key)
    assert hub.accept_report(packet, HOST, key, prev)
    assert not hub.accept_report(packet, HOST, key, prev)
    assert hub.accept_report(encode(data, key), HOST, key, prev)
    assert json.loads(hub.STATIONS.read_text()) == [HOST]
    assert hub.discovery(time.monotonic())[HOST]["channels"][0]["source"] == "COM1"
    assert hub.accept_report(encode({"4561": []}, key), HOST, key, prev)


def test_portable_site_package(isolated):
    (hub.ROOT / "SerialLanBridge-Hub.exe").write_bytes(b"test")
    assert hub.bridge_package({})
    with zipfile.ZipFile(hub.ROOT / "private-agents" / "SerialLanBridge-Auto.zip") as z:
        assert set(z.namelist()) == {"site.json", "pairing.key", "SerialLanBridge-Hub.exe"}
        cfg = json.loads(z.read("site.json"))
        assert cfg["central_ip"] == CENTRAL and not cfg["remote_ip"] and cfg["bridge_auto_join"]
        assert z.read("pairing.key") == isolated


def test_integrated_only_counts_own_process(tmp_path, monkeypatch):
    file = tmp_path / "devices.json"
    file.write_text('{"devices":[{"serial_port":"COM4","tcp_port":4290,"baudrate":115200}]}')
    monkeypatch.setattr("serial_lan_bridge.config.default_config_path", lambda: file)
    rows = [(2, "", 4290, "", 0, 100), (5, "", 4290, HOST, 91, 100), (5, "", 4290, HOST, 99, 101)]
    assert report(rows, bridge_pid=100)[4290] == [(HOST, 91)]
    assert 4290 not in report(rows, bridge_pid=101)
    file.write_text('{"devices":[]}')
    assert report(rows, bridge_pid=100)["_sources"] == {}


def test_integrated_udp_and_fallback(isolated):
    from bridge_sync import BridgeSync
    import hmac

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.settimeout(4)
        sync = BridgeSync(
            srv.getsockname(),
            isolated,
            port=0,
            collector=lambda: {"_sources": {"4591": "COM2"}, "4591": []},
        )
        worker = threading.Thread(target=sync.run, daemon=True)
        worker.start()
        try:
            packet, src = srv.recvfrom(16384)
            assert decode(packet, isolated, 0)[1]["_bridge"] == src[0]
            srv.sendto(hmac.digest(isolated, b"ack" + packet, "sha256"), src)
            assert poll_agent(sync.address, isolated)["4591"] == []
        finally:
            sync.stop.set()
            worker.join(3)
        assert not worker.is_alive()
