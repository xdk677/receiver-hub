import json
import time
import threading
from http.client import HTTPConnection

import pytest
import hub
import lan_view


def test_dashboard_startup_without_listeners(monkeypatch):
    monkeypatch.setattr(hub, "tcp_rows", lambda: [])

    def check(args, **kwargs):
        assert "/FI" not in args
        return b'"ReceiverHub.exe","123"'

    monkeypatch.setattr(hub.subprocess, "check_output", check)
    assert not hub.existing_bridge()
    monkeypatch.setattr(
        hub.subprocess, "check_output", lambda *a, **kw: b'"SerialLanBridge-Hub-v1.2.0.exe","321"'
    )
    assert hub.existing_bridge()

    def failed(*a, **kw):
        raise hub.subprocess.CalledProcessError(1, "tasklist")

    monkeypatch.setattr(hub.subprocess, "check_output", failed)
    assert hub.existing_bridge()


def test_network_boundaries():
    # Documentation-only networks stand in for two local subnets.
    nets = lan_view.networks("192.0.2.2", ["192.0.2.0/24", "198.51.100.0/24"])
    assert all(lan_view.allowed(h, nets) for h in ["192.0.2.5", "198.51.100.241"])
    assert not any(lan_view.allowed(h, nets) for h in ["192.0.3.9", "198.51.101.2", "203.0.113.1"])
    assert not lan_view.allowed("198.51.100.11", lan_view.networks("192.0.2.5", []))
    with pytest.raises(ValueError):
        lan_view.networks("192.0.2.2", ["0.0.0.0/0"])


@pytest.fixture()
def site(tmp_path, monkeypatch):
    d = hub.prepare(
        dict(
            id="test",
            board="",
            name="unit",
            host=hub.LOCAL,
            sn="SN001",
            channels=[dict(port=4511, source="COM3", baud=115200)],
        ),
        {"purpose": "private", "revision": 1},
    )
    c = hub.Channel(4511, "COM3", 115200, d)
    c.last = c.connected = time.monotonic()
    c.clients = []
    c.allowed = True
    for k, v in dict(
        DEVICES=[d],
        CHANNELS=[c],
        LOCAL_PORTS={4511},
        SETTINGS=tmp_path / "settings.json",
        heartbeat=c.last,
        tcp_rows=lambda: [(2, hub.LOCAL, 4511, "", 0, 44)],
    ).items():
        monkeypatch.setattr(hub, k, v)
    server = lan_view.make_server(
        "127.0.0.1",
        0,
        tmp_path,
        hub.lan_snapshot,
        management=True,
        profile=hub.lan_profile,
        usage=hub.change_usage,
    )
    host, port = server.server_address
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()

    def send(path, data=None, role="manage", origin=None):
        conn = HTTPConnection(host, port, timeout=3)
        key = (tmp_path / f"lan-{role}.key").read_text().strip() if role else "wrong"
        headers = {
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "Origin": origin or f"http://{host}:{port}",
        }
        conn.request(
            "POST" if data is not None else "GET",
            path,
            None if data is None else json.dumps(data),
            headers,
        )
        res = conn.getresponse()
        body = res.read()
        conn.close()
        return res.status, json.loads(body) if res.status == 200 else {}

    try:
        yield send, d, c
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_read_only_cannot_write_or_see_details(site):
    send, d, _ = site
    assert send("/view", role=None)[0] == 403
    item = send("/view", role="access")[1]["items"][0]
    assert set(item) == {"name", "position", "lines", "use"}
    assert send("/profile?id=test", role="access")[0] == 403
    for path in ["/profile", "/usage"]:
        assert send(path, {}, role="access")[0] == 403
        assert send(path, {}, origin="http://example.org")[0] == 403
    for path in [
        "/stop",
        "/life",
        "/history",
        "/save",
        "/status",
        "/pair",
        "/bridge-package",
        "/query",
        "/analyze",
    ]:
        assert send(path, {})[0] == 403
        assert send(path)[0] == 403
    assert d["revision"] == 1


def test_claim_release_and_audit(site):
    send, d, c = site
    assert send("/view")[1]["manage"]
    request = dict(action="claim", id="test", revision=1, operator="Li")
    assert send("/usage", dict(request, operator="  "))[0] == 400
    assert send("/usage", request)[0] == 200 and d["owner"] == "Li"
    assert send("/usage", request)[0] == 409
    assert send("/usage", dict(request, action="release", operator="Wang", revision=2))[0] == 409
    assert send("/usage", dict(request, action="release", revision=2))[0] == 200 and not d["owner"]
    assert [e["operator"] for e in d["history"]] == ["Li", "Li"]
    c.clients = ["client"]
    assert send("/usage", dict(request, revision=3))[0] == 409


def test_edit_is_versioned_and_scoped(site):
    send, d, _ = site
    assert send("/profile?id=test")[1]["fields"]["purpose"] == "private"
    req = dict(
        id="test",
        revision=1,
        operator="Li",
        fields=dict(customer="Lab", purpose="Test", version="9.0"),
    )
    for forbidden in [
        "owner",
        "channels",
        "host",
        "history",
        "active",
        "lifecycle",
        "id",
        "operator",
    ]:
        assert send("/profile", dict(req, fields={forbidden: "test"}))[0] == 400
    assert send("/profile", dict(req, operator=" "))[0] == 400
    assert send("/profile", req)[0] == 200
    assert d["customer"] == "Lab" and d["review"] and d["history"][-1]["operator"] == "Li"
    assert send("/profile", req)[0] == 409
    assert send("/profile", dict(req, revision=2, fields={"sn": "SN002"}))[0] == 400
    d["lifecycle"] = "已下架"
    assert send("/profile?id=test")[0] == 409
