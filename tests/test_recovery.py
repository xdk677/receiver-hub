import json
import time
import hub
from lan_view import filtered
from lan_view import PAGE
from traffic import Traffic
import occupancy


def test_lan_page_preserves_js_separator():
    assert r".join('\n')" in PAGE
    assert "SESSION_TOKEN" not in PAGE


def test_discovery_follows_changed_bridge(tmp_path, monkeypatch):
    path = tmp_path / "bridge.json"
    monkeypatch.setattr("serial_lan_bridge.config.default_config_path", lambda: path)
    monkeypatch.setitem(occupancy.SITE, "discover_bridge", True)
    path.write_text(
        json.dumps({"devices": [{"tcp_port": 4345, "serial_port": "COM21", "baudrate": 921600}]})
    )
    report = occupancy.report([(2, "", 4345, "", 0, 10), (2, "", 4200, "", 0, 10)])
    assert report["_sources"] == {"4345": "COM21"} and report["_bauds"]["4345"] == 921600
    assert 4345 in report and 4200 not in report
    path.write_text('{"devices":[]}')
    assert occupancy.report([])["_sources"] == {}


def test_stale_never_free_and_recovers(monkeypatch):
    host = "192.168.11.6"
    d = hub.prepare(
        dict(
            id="x",
            name="bench",
            host=host,
            channels=[dict(port=4200, source="COM1", baud=9600)],
            board="",
            purpose="confidential",
        ),
        {},
    )
    ch = hub.Channel(4200, "COM1", 9600, d)
    monkeypatch.setattr(hub, "DEVICES", [d])
    monkeypatch.setattr(hub, "CHANNELS", [ch])
    monkeypatch.setattr(hub, "reports", {})
    ch.connected = ch.last = time.monotonic()
    monkeypatch.setattr(hub, "heartbeat", ch.last)
    for i in range(50):
        hub.publish({"4200": []}, "UDP", host)
        now = time.monotonic()
        ch.sample(now, 1, {})
        assert hub.available(d, now)
        assert "confidential" not in json.dumps(filtered(hub.lan_snapshot()))
        hub.reports[host] = (now - 10, {"4200": []}, "UDP")
        assert not hub.available(d, now) and ch.info(now)["clients"] is None
    assert ch.history.maxlen and len(ch.history) <= 60


def test_rolling_raw_sample_and_health(monkeypatch):
    stream = Traffic()
    for _ in range(100):
        stream.feed(bytes(65536))
    assert len(stream.sample()) <= 2 * 1024 * 1024
    monkeypatch.setattr(hub, "heartbeat", time.monotonic() - 9)
    assert not hub.health()["ok"]


def test_previous_ledger_is_recoverable(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(hub, "SETTINGS", path)
    path.write_text('{"old":1}')
    hub.commit()
    assert json.loads(path.with_suffix(".bak").read_text()) == {"old": 1}
