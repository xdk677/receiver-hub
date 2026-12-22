import time
import pytest
import hub


def test_station_isolation():
    first, second = "192.168.10.11", "192.168.10.12"
    hub.publish({"4200": [["client", 5020]]}, "UDP", first)
    hub.publish({"4200": []}, "TCP", second)
    assert hub.reports[first][1]["4200"] and not hub.reports[second][1]["4200"]
    assert hub.fresh(first, time.monotonic()) and not hub.fresh(first, time.monotonic() + 10)
    assert hub.agent_status(time.monotonic(), second).find("TCP") >= 0


def test_no_arbitrary_host():
    with pytest.raises(ValueError):
        hub.register_station(dict(host="8.8.8.8"))
    with pytest.raises(ValueError):
        hub.register_station(dict(host="127.0.0.1"))


def test_new_device(tmp_path, monkeypatch):
    monkeypatch.setattr(hub, "SETTINGS", tmp_path / "settings.json")
    monkeypatch.setattr(hub, "DEVICES", [])
    monkeypatch.setattr(hub, "CHANNELS", [])
    monkeypatch.setattr(hub, "LOCAL_MAPPING", {4321: "COM6"})
    monkeypatch.setattr(hub, "rebuild_channels", lambda _: None)
    data = dict(
        name="Receiver",
        position="A",
        host=hub.LOCAL,
        channels=[dict(port=4321, source="COM6", baud=9600)],
        sn="A123",
    )
    assert hub.add_device(data)
    assert hub.restore([], {hub.DEVICES[0]["id"]: hub.DEVICES[0]})[0]["lifecycle"] == "在架"
    with pytest.raises(ValueError):
        hub.add_device(data)
