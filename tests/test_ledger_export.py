import io
import zipfile
from xml.etree import ElementTree as ET
import pytest
import hub
from ledger_export import export, select_records


def device():
    d = hub.prepare(
        dict(
            id="device-A",
            name="=1+2",
            sn="0001234567890123456789",
            host=hub.LOCAL,
            board="Test",
            version="1.02",
            customer="A",
            channels=[
                dict(port=4012, source="COM3", baud=9600),
                dict(port=4123, source="COM4", baud=115200),
            ],
        ),
        {},
    )
    d = hub.record(d, dict(customer="B", version="1.03"), "固件变更", "Admin")
    d["history"][-1]["time"] = "2025-02-01 23:59:59"
    d = hub.record(d, dict(lifecycle="已下架", owner="", customer=""), "下架", "Worker")
    d["history"][-1]["time"] = "2025-02-02 00:00:00"
    return d


def read_book(data, query):
    stream = io.BytesIO()
    export(stream, data, query)
    with zipfile.ZipFile(stream) as z:
        assert z.testzip() is None
        names = [
            v.get("name") for v in ET.fromstring(z.read("xl/workbook.xml")).findall(".//{*}sheet")
        ]
        assert names == ["设备台账", "变更履历"]
        sheets = []
        for i in (1, 2):
            root = ET.fromstring(z.read(f"xl/worksheets/sheet{i}.xml"))
            assert root.find(".//{*}pane") is not None
            assert root.find(".//{*}autoFilter") is not None
            assert not root.findall(".//{*}f")
            sheets.append(
                [
                    ["".join(c.itertext()) for c in r.findall("{*}c")]
                    for r in root.findall(".//{*}row")
                ][3:]
            )
    return sheets


def test_two_sheets_and_date_boundary():
    d = device()
    devices, events = read_book([d], {"from": "2025-02-01", "to": "2025-02-01"})
    assert len(devices) == len(events) == 1
    assert d["sn"] in devices[0] and d["name"] in devices[0] and "已下架" in devices[0]
    assert any("COM3" in x and "COM4" in x for x in devices[0])
    assert "Admin" in events[0] and "Worker" not in events[0]
    assert any("1.02" in x for x in events[0]) and any("1.03" in x for x in events[0])
    assert float(events[0][0]) > 40000
    assert d["asset_id"] in events[0] and d["asset_id"] in devices[0]


def test_selection_empty_history_and_latest_first():
    d = device()
    other = dict(d, id="other", history=[], asset_id="RX-02")
    devices, events = read_book([d, other], {"id": "other"})
    assert len(devices) == 1 and not events
    devices, events = read_book([d, other], {})
    assert len(devices) == len(events) == 2 and "Worker" in events[0]
    assert len(read_book([d], {"from": "2026-01-01"})[1]) == 0


@pytest.mark.parametrize(
    "options",
    [
        {"id": "missing"},
        {"from": "2025-02-30"},
        {"from": "2026-02-02", "to": "2025-02-02"},
        {"from": 123},
        {"id": []},
        {"other": "all"},
    ],
)
def test_bad_options_never_export_all(options):
    with pytest.raises(ValueError):
        select_records([device()], options)
