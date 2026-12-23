import json
import time

import hub
import lan_view


def install(monkeypatch, n=2):
    now = time.monotonic()
    devices, channels = [], []
    for i in range(n):
        d = hub.prepare(
            dict(id=str(i), name=f"Unit {i}", host=hub.LOCAL, sn=f"test-sn-{i}", channels=[]),
            dict(customer="private-customer", position=f"A-01-{i + 1:02}"),
        )
        for j in range(2):
            port = 4200 + i * 2 + j
            d["channels"].append(dict(port=port, source="COM1", baud=115200))
            c = hub.Channel(port, "COM1", 115200, d)
            c.last = c.connected = now
            c.allowed = True
            c.clients = []
            channels.append(c)
        devices.append(d)
    monkeypatch.setattr(hub, "DEVICES", devices)
    monkeypatch.setattr(hub, "CHANNELS", channels)
    monkeypatch.setattr(hub, "heartbeat", now)
    return devices, channels


def test_summary_does_not_read_traffic_or_history(monkeypatch):
    devices, channels = install(monkeypatch)
    monkeypatch.setattr(channels[-1].traffic, "rows", lambda: 1 / 0)
    devices[1]["history"] = [None]
    assert not hub.overview()["channels"]
    page = hub.overview("0")
    assert len(page["items"]) == 2
    assert len(page["channels"]) == 2
    assert [d["id"] for d in page["devices"]] == ["0"]
    assert page["items"][0]["state"] == "free"
    channels[1].clients = ["192.0.2.1"]
    assert hub.overview()["items"][0]["state"] == "busy"
    devices[0]["lifecycle"] = "已下架"
    assert not hub.overview("0")["devices"]
    assert len(hub.overview()["items"]) == 1


def test_lan_fields_and_heartbeat(monkeypatch):
    devices, channels = install(monkeypatch)
    devices[0]["owner"] = "private-name"
    channels[0].clients = ["198.51.100.99"]
    raw = hub.lan_snapshot()
    read = lan_view.filtered(raw, board=True)
    manage = lan_view.filtered(raw, manage=True, board=True)
    assert read["items"][0]["use"] == "使用中"
    for value in ["private-name", "private-customer", "test-sn-", "198.51.100.99", "COM1"]:
        assert value not in json.dumps(read)
    assert manage["items"][0]["connection_count"] == 1
    assert "198.51.100.99" not in json.dumps(manage)
    monkeypatch.setattr(hub, "heartbeat", time.monotonic() - 30)
    for d in hub.overview()["items"]:
        assert d["state"] == "lost" and not d["available"] and d["unknown_clients"]


def test_remote_group_and_missing_mapping(monkeypatch):
    devices, channels = install(monkeypatch)
    for d in devices:
        d["host"] = "192.0.2.99"
    for c in channels:
        c.host = c.device["host"]
        c.id = f"{c.host}:{c.port}"
    monkeypatch.setattr(hub, "reports", {})
    assert [i["issue"] for i in hub.overview()["items"]] == ["采集机失联"] * 2
    hub.publish({str(c.port): [] for c in channels}, "test", "192.0.2.99")
    assert all(i["state"] == "free" for i in hub.overview()["items"])
    channels.pop()
    d = hub.overview()["items"][-1]
    assert d["state"] == "bad" and not d["available"]
