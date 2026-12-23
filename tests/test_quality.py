import time
import pytest
import hub
from traffic import Traffic


def sample(value):
    check = 0
    for v in value:
        check ^= v
    return b"$" + value + f"*{check:02X}\r\n".encode()


def test_gga_uses_valid_recent_fix_only():
    t = Traffic()
    raw = sample(b"GNGGA,010203,1200,N,03000,E,4,18,0.8,1.0,M,1.0,M,1.5,")
    t.feed(raw[:5])
    t.feed(raw[5:])
    assert t.quality(time.monotonic())["gga"] == dict(
        fix="RTK 固定", satellites=18, differential_age=1.5
    )
    assert t.quality(time.monotonic() + 7)["gga"] is None
    t.feed(raw.replace(b",18,", b",10,"))
    assert t.quality(time.monotonic())["gga"] is None
    t.feed(bytes.fromhex("d300063ed0010203047d7045"))
    assert t.quality(time.monotonic())["binary_valid"] == 1


def test_batch_all_or_none_and_label(tmp_path, monkeypatch):
    items = [
        hub.prepare(dict(id=str(i), name="unit", host=hub.LOCAL, channels=[]), {}) for i in range(2)
    ]
    monkeypatch.setattr(hub, "DEVICES", items)
    monkeypatch.setattr(hub, "SETTINGS", tmp_path / "settings.json")
    monkeypatch.setattr(hub, "saved", {})
    monkeypatch.setattr(hub, "lan_url", "http://192.0.2.1:18747/")
    req = dict(
        devices=[dict(id="0", revision=0), dict(id="1", revision=1)],
        operator="Lee",
        fields=dict(target_version="8.03"),
    )
    assert not hub.batch_edit(req)
    assert not items[0]["history"]
    req["devices"][1]["revision"] = 0
    with pytest.raises(ValueError):
        hub.batch_edit(dict(req, fields=dict(owner="x")))
    assert hub.batch_edit(req)
    assert all(d["history"][-1]["operator"] == "Lee" for d in items)
    label = hub.asset_label("0")
    assert label["value"] == hub.lan_url + "#asset=" + items[0]["asset_id"]
    assert label["image"].startswith("data:image/png;base64,")
    ch = hub.Channel(4200, "COM3", 9600, items[0])
    assert hub.firmware_check(items[0], [ch]) == "待实测"
    ch.allowed = True
    ch.connected = time.monotonic()
    ch.live_version = "8.06"
    assert hub.firmware_check(items[0], [ch]) == "固件不符"
    ch.live_version = "8.03"
    assert hub.firmware_check(items[0], [ch]) == "一致"
