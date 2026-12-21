"""The exporter's HTTP surface, served by the real handler on an ephemeral port."""

from __future__ import annotations

import logging
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from pjlink_exporter import __main__ as m


@pytest.fixture
def serve(monkeypatch):
    monkeypatch.setattr(m.bao, "get_password", lambda host: None)
    servers = []

    def start(devices=()):
        cfg = {**m._DEFAULT_CONFIG, "devices": list(devices)}
        srv = ThreadingHTTPServer(("127.0.0.1", 0), m._make_handler(cfg))
        threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:  # noqa: S310 - local test server
            return r.status, r.read().decode(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), e.headers


def _counter(result: str) -> float:
    return m.REGISTRY.get_sample_value(
        "pjlink_exporter_probe_requests_total", {"result": result}) or 0.0


def test_healthz(serve):
    code, body, _ = _get(serve() + "/healthz")
    assert (code, body) == (200, "OK")


def test_unknown_path_404(serve):
    assert _get(serve() + "/nope")[0] == 404


def test_index_lists_endpoints(serve):
    code, body, headers = _get(serve() + "/")
    assert code == 200 and headers["Content-Type"].startswith("text/html")
    assert "/probe" in body and "No devices configured" in body


def test_index_lists_configured_devices(serve):
    code, body, _ = _get(serve([{"name": "proj1", "host": "10.0.0.1", "port": 4352}]) + "/")
    assert code == 200 and "Pre-configured devices (1)" in body
    assert "<td>proj1</td><td>10.0.0.1</td><td>4352</td>" in body


def test_index_escapes_device_fields(serve):
    dev = {"name": "<script>alert(1)</script>", "host": "h&x", "port": "<b>"}
    code, body, _ = _get(serve([dev]) + "/")
    assert code == 200
    assert "<script>alert(1)</script>" not in body and "<b>" not in body
    assert "&lt;script&gt;" in body and "h&amp;x" in body


def test_index_never_shows_passwords(serve):
    body = _get(serve([{"name": "a", "host": "h", "port": 1, "password": "s3cret"}]) + "/")[1]
    assert "s3cret" not in body


def test_metrics_are_self_metrics(serve):
    code, body, _ = _get(serve() + "/metrics")
    assert code == 200 and "pjlink_exporter_probe_requests_total" in body
    assert "pjlink_power_status" not in body and "probe_success" not in body


def test_probe_without_host_or_devices_is_400(serve):
    before = _counter("error")
    assert _get(serve() + "/probe")[0] == 400
    assert _counter("error") == before + 1


@pytest.mark.parametrize("query", ["host=h&port=abc", "host=h&port=70000", "host=h&timeout=0",
                                   "host=h&timeout=nan", "host="])
def test_probe_bad_param_is_400(serve, query):
    assert _get(serve() + "/probe?" + query)[0] == 400


def test_probe_url_param_mode(serve, projector):
    before = _counter("success")
    code, body, headers = _get(serve() + f"/probe?host=127.0.0.1&port={projector.port}&name=p1")
    assert code == 200
    assert 'probe_success{device="p1",host="127.0.0.1"} 1.0' in body
    assert 'pjlink_power_status{device="p1",host="127.0.0.1"} 1.0' in body
    assert "no-store" in headers["Cache-Control"]
    assert headers["Content-Type"].startswith("text/plain")
    assert _counter("success") == before + 1


def test_probe_url_param_password(serve, projector):
    projector.password = "s3cret"
    url = serve() + f"/probe?host=127.0.0.1&port={projector.port}&password=s3cret"
    code, body, _ = _get(url)
    assert code == 200 and "} 1.0" in body.split("probe_success{")[1].split("\n")[0]
    assert "s3cret" not in body


def test_probe_openbao_password_wins(serve, projector, monkeypatch):
    projector.password = "from-bao"
    base = serve()
    monkeypatch.setattr(m.bao, "get_password", lambda host: "from-bao")
    code, body, _ = _get(base + f"/probe?host=127.0.0.1&port={projector.port}&password=wrong")
    assert code == 200 and 'probe_success{device="127.0.0.1",host="127.0.0.1"} 1.0' in body


def test_probe_config_mode(serve, projector):
    dev = {"name": "cfg", "host": "127.0.0.1", "port": projector.port, "timeout": 3,
           "password": None}
    code, body, _ = _get(serve([dev]) + "/probe")
    assert code == 200 and 'probe_success{device="cfg",host="127.0.0.1"} 1.0' in body


def test_url_param_mode_wins_over_config(serve, projector):
    cfg_dev = {"name": "cfg", "host": "127.0.0.1", "port": 1, "timeout": 1, "password": None}
    code, body, _ = _get(serve([cfg_dev]) + f"/probe?host=127.0.0.1&port={projector.port}&name=u")
    assert code == 200 and 'device="u"' in body and 'device="cfg"' not in body


def test_probe_unreachable_device_still_200_with_success_zero(serve):
    code, body, _ = _get(serve() + "/probe?host=127.0.0.1&port=1&timeout=2")
    assert code == 200
    assert 'probe_success{device="127.0.0.1",host="127.0.0.1"} 0.0' in body


def test_probe_bad_hostname_still_200(serve):
    code, body, _ = _get(serve() + "/probe?host=bad..host&timeout=1")
    assert code == 200 and "} 0.0" in body


def test_access_log_redacts_password(serve, projector, caplog):
    caplog.set_level(logging.DEBUG, logger=m.__name__)
    _get(serve() + f"/probe?host=127.0.0.1&port={projector.port}&password=s3cret")
    assert "/probe?" in caplog.text
    assert "s3cret" not in caplog.text and "password=***" in caplog.text
