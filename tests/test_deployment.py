import json
from pathlib import Path

import pytest


def test_delivery_has_an_example_without_real_secrets():
    root = Path(__file__).resolve().parents[1]
    assert (root / "devices.example.json").exists()
    assert (root / "site.example.json").exists()


def test_first_launch_and_unique_pairing(tmp_path):
    from deployment import ensure_key

    first = tmp_path / "pairing.key"
    second = tmp_path / "second.key"
    ensure_key(first)
    before = first.read_bytes()
    ensure_key(first)
    ensure_key(second)
    assert first.read_bytes() == before
    assert len(before) == 32
    assert before != second.read_bytes()


def test_device_mapping_rejects_duplicate_channel_and_foreign_host(tmp_path):
    from deployment import inventory

    path = tmp_path / "devices.json"
    entry = dict(
        id="one",
        host="127.0.0.1",
        name="Test",
        channels=[dict(source="COM4", baud=115200, port=4202)],
    )
    path.write_text(json.dumps([entry, dict(entry, id="two")]))
    with pytest.raises(ValueError):
        inventory(path, None)
    path.write_text(json.dumps([dict(entry, host="192.0.2.8")]))
    with pytest.raises(ValueError):
        inventory(path, "192.0.2.7")
    assert inventory(path, "192.0.2.8")[0]["channels"][0]["port"] == 4202
