import json
import time
import pytest
import hub


@pytest.fixture
def device(tmp_path, monkeypatch):
    d = hub.prepare(
        dict(
            id="old-id",
            name="unit",
            host=hub.LOCAL,
            sn="SN1",
            board="board",
            version="v1",
            channels=[dict(source="COM9", port=4200, baud=115200)],
        ),
        {"project": "old test", "customer": "old", "revision": 3},
    )
    monkeypatch.setattr(hub, "SETTINGS", tmp_path / "settings.json")
    monkeypatch.setattr(hub, "CONFIG", tmp_path / "bridge.json")
    monkeypatch.setattr(hub, "DEVICES", [d])
    monkeypatch.setattr(hub, "CHANNELS", [hub.Channel(4200, "COM9", 115200, d)])
    monkeypatch.setattr(hub, "LOCAL_PORTS", {4200})
    monkeypatch.setattr(hub, "native", True)
    return d


def act(d, action, **values):
    return hub.transition(dict(id=d["id"], revision=d["revision"], action=action, **values))


def test_removal_requires_valid_configuration(device):
    hub.CONFIG.write_text("{")
    hub.check_mapping()
    assert hub.CHANNELS[0].status(time.monotonic()) != "映射已移除"
    hub.CONFIG.write_text('{"devices":[]}')
    hub.check_mapping()
    assert hub.CHANNELS[0].status(time.monotonic()) == "映射已移除"
    assert not hub.available(device, time.monotonic())
    act(device, "下架")
    assert not hub.CHANNELS and not device["owner"] and not device["customer"]
    assert not hub.change_usage(device["id"], "claim", "user", device["revision"])
    hub.CONFIG.write_text('{"devices":[{"serial_port":"COM10","tcp_port":4205}]}')
    hub.check_mapping()
    act(
        device,
        "重新绑定",
        position="B-01",
        host=hub.LOCAL,
        channels=[dict(source="COM10", baud=9600, port=4205)],
    )
    assert hub.CHANNELS[0].port == 4205 and device["id"] == "old-id"
    assert device["sn"] == "SN1" and device["lifecycle"] == "在架"


def test_confirmed_identity_and_project_history(device):
    ch = hub.CHANNELS[0]
    hub.identify(ch, "SN1", "v2")
    hub.identify(ch, "SN1", "v2")
    assert device["version"] == "v2" and device["review"]
    assert len([e for e in device["history"] if "固件" in e["action"]]) == 1
    assert hub.save(dict(device, customer="new", project="new test", operator="tester"))
    saved = json.loads(hub.SETTINGS.read_text(encoding="utf8"))["old-id"]
    assert saved["history"][-1]["before"]["customer"] == "old"
    assert saved["customer"] == "new" and not saved["review"]
    assert not hub.save(dict(device, revision=3))
    hub.identify(ch, "SN2", "other")
    assert device["sn"] == "SN1" and device["version"] == "v2"
    assert not hub.available(device, time.monotonic())
    act(device, "更换设备", sn="SN2", name="next")
    assert device["lifecycle"] == "已下架"
    assert hub.DEVICES[-1]["sn"] == "SN2" and not hub.DEVICES[-1]["customer"]
    assert hub.DEVICES[-1]["asset_id"] != device["asset_id"]


def test_repair_retire_and_rollback(device, monkeypatch):
    with pytest.raises(ValueError):
        act(device, "送修", reason="")
    act(device, "送修", reason="test repair")
    assert device["lifecycle"] == "维修中" and not hub.CHANNELS
    act(device, "维修完成")
    assert device["lifecycle"] == "已下架"
    act(device, "报废", reason="end")
    with pytest.raises(ValueError):
        act(device, "重新绑定", position="A", channels=device["channels"], host=hub.LOCAL)
    assert device["lifecycle"] == "已报废"


def test_duplicate_port_and_write_failure_leave_original(device, monkeypatch):
    old = hub.CHANNELS[0]
    data = [dict(source="COM5", baud=9600, port=4205)] * 2
    with pytest.raises(ValueError):
        act(device, "重新绑定", position="new", channels=data, host=hub.LOCAL)
    monkeypatch.setattr(hub, "SETTINGS", hub.SETTINGS.parent / "absent" / "settings.json")
    with pytest.raises(OSError):
        act(device, "下架")
    assert device["lifecycle"] == "在架" and hub.CHANNELS == [old]
