import json
import threading
import time
import zipfile

import pytest

import hub
import lan_view
import station_backup
from scheduling import recommend


def test_queue_blocks_bypass_and_requires_real_availability(tmp_path, monkeypatch):
    d = hub.prepare(
        dict(
            id="dev",
            name="tester",
            host=hub.LOCAL,
            channels=[dict(port=4511, source="COM3", baud=115200)],
        ),
        {"owner": "Sam"},
    )
    c = hub.Channel(4511, "COM3", 115200, d)
    c.allowed = True
    c.last = c.connected = time.monotonic()
    c.clients = []
    for k, v in dict(
        DEVICES=[d],
        CHANNELS=[c],
        LOCAL_PORTS={4511},
        SETTINGS=tmp_path / "settings.json",
        saved={},
        heartbeat=c.last,
        tcp_rows=lambda: [(2, hub.LOCAL, 4511, "", 0, 44)],
    ).items():
        monkeypatch.setattr(hub, k, v)

    def use(action, name):
        return hub.change_usage("dev", action, name, d["revision"])

    assert use("join", "Kim")
    assert not use("join", "Kim")
    assert use("join", "Lee")
    assert not use("cancel", "Other")
    assert use("release", "Sam")
    c.clients = ["192.0.2.11"]
    hub.process_queue()
    assert not d["offer_until"]
    c.clients = []
    hub.process_queue()
    assert d["offer_until"] > time.time()
    assert not hub.available(d, time.monotonic())
    assert not use("claim", "Lee")
    assert "Kim" not in json.dumps(lan_view.filtered(hub.lan_snapshot(), board=True))
    with pytest.raises(ValueError):
        hub.save(dict(d, owner="Other"))
    d["offer_until"] = time.time() - 1
    assert not use("claim", "Kim")
    hub.process_queue()
    assert d["waitlist"] == ["Lee"]
    hub.process_queue()
    assert use("claim", "Lee")
    assert d["owner"] == "Lee" and not d["waitlist"]
    assert json.loads(hub.SETTINGS.read_text("utf8"))["dev"]["owner"] == "Lee"


def test_dispatch_with_multiple_constraints():
    base = dict(
        available=True,
        name="rx",
        id="A",
        asset_id="A",
        revision=1,
        version="V8.03_TEST",
        board="M2_X2E",
        purpose="静态 定位",
        position="A",
        lines=["a", "b"],
        firmware="一致",
    )
    items = [
        base,
        dict(base, available=False),
        dict(base, waitlist=["Q"]),
        dict(base, review=True),
        dict(base, firmware="固件不符"),
        dict(base, version="8.030"),
        dict(base, lines=["a"]),
    ]
    result = recommend(
        items, dict(count=2, ports=2, model="m2_x2e", version="8.03", search="静态 定位")
    )
    assert result["matched"] == 1 and len(result["candidates"]) == 1
    with pytest.raises(ValueError):
        recommend(items, dict(count=0))


def test_private_backup_verifies_and_restores_to_new_folder(tmp_path):
    lock = threading.RLock()
    for name, raw in {
        "site.json": b"{}",
        "devices.json": b"[]",
        "settings.json": b'{"unit":{}}',
        "pairing.key": bytes(32),
        "secret.dat": b"sample",
    }.items():
        (tmp_path / name).write_bytes(raw)
    name = station_backup.create(tmp_path, lock, auto=True)
    assert station_backup.create(tmp_path, lock, auto=True) is None
    (tmp_path / "settings.json").write_bytes(b"{}")
    from pathlib import Path

    copy = Path(station_backup.restore(tmp_path, name))
    assert (copy / "settings.json").read_bytes() == b'{"unit":{}}'
    assert (tmp_path / "settings.json").read_bytes() == b"{}"
    assert not (copy / "secret.dat").exists()
    with zipfile.ZipFile(tmp_path / "private-backups" / name, "a") as z:
        z.writestr("../leak", b"bad")
    with pytest.raises(ValueError):
        station_backup.restore(tmp_path, name)
    with pytest.raises(ValueError):
        station_backup.restore(tmp_path, "../other.zip")
