"""PJLinkCollector -> metric families, driven by the fake PJLink device."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, generate_latest

from pjlink_exporter import collector as collector_mod
from pjlink_exporter.collector import PJLinkCollector


def _device(dev, name="proj1", **extra):
    return {"name": name, "host": "127.0.0.1", "port": dev.port, "timeout": 3, **extra}


def _render(devices) -> str:
    reg = CollectorRegistry(auto_describe=True)
    reg.register(PJLinkCollector(devices))
    return generate_latest(reg).decode()


L = 'device="proj1",host="127.0.0.1"'


def test_metrics_for_healthy_device(projector):
    text = _render([_device(projector)])
    assert f"probe_success{{{L}}} 1.0" in text
    assert f"probe_duration_seconds{{{L}}}" in text
    assert f"pjlink_power_status{{{L}}} 1.0" in text
    assert f'pjlink_error_status{{component="filter",{L}}} 1.0' in text
    assert f'pjlink_error_status{{component="fan",{L}}} 0.0' in text
    assert f'pjlink_lamp_hours{{{L},lamp="0"}} 1234.0' in text
    assert f'pjlink_lamp_on{{{L},lamp="0"}} 1.0' in text
    assert f"pjlink_filter_hours{{{L}}} 567.0" in text
    assert (
        f'pjlink_device_info{{{L},manufacturer="EPSON",name="Room 101",pjlink_class="2",'
        f'product_name="EB-L520U",version="1.02"}} 1.0'
    ) in text


def test_power_help_text_documents_codes():
    text = _render([])
    assert "0=off, 1=on, 2=cooling, 3=warm-up" in text


def test_multiple_lamps_get_index_labels(projector):
    projector.responses["%1LAMP"] = "10 1 20 0"
    text = _render([_device(projector)])
    assert f'pjlink_lamp_hours{{{L},lamp="1"}} 20.0' in text
    assert f'pjlink_lamp_on{{{L},lamp="1"}} 0.0' in text


def test_class1_device_has_no_filter_hours(projector):
    projector.responses["%1CLSS"] = "1"
    text = _render([_device(projector)])
    assert "pjlink_filter_hours{" not in text
    assert 'pjlink_class="1"' in text


def test_minimal_device_omits_optional_series(projector):
    projector.responses = {"%1POWR": "0"}
    text = _render([_device(projector)])
    assert f"probe_success{{{L}}} 1.0" in text
    assert f"pjlink_power_status{{{L}}} 0.0" in text
    for family in ("pjlink_error_status{", "pjlink_lamp_hours{", "pjlink_filter_hours{"):
        assert family not in text
    # Only the class (assumed) is known, so the info series carries just that.
    assert f'pjlink_device_info{{{L},pjlink_class="1"}} 1.0' in text


def test_failed_device_does_not_abort_scrape(projector):
    dead = {"name": "dead", "host": "127.0.0.1", "port": 1, "timeout": 2}
    text = _render([dead, _device(projector)])
    assert 'probe_success{device="dead",host="127.0.0.1"} 0.0' in text
    assert f"probe_success{{{L}}} 1.0" in text
    assert 'pjlink_power_status{device="dead"' not in text
    assert 'pjlink_device_info{device="dead"' not in text


def test_bad_config_entry_fails_only_that_device(projector):
    bad = {"name": "bad", "host": "127.0.0.1", "port": "not-a-number"}
    text = _render([bad, _device(projector)])
    assert 'probe_success{device="bad",host="127.0.0.1"} 0.0' in text
    assert f"probe_success{{{L}}} 1.0" in text


def test_probe_arguments_and_defaults(monkeypatch):
    calls = []

    def fake_probe(**kw):
        calls.append(kw)
        return collector_mod.ProbeResult(success=True)

    monkeypatch.setattr(collector_mod, "probe_device", fake_probe)
    _render([
        {"name": "a", "host": "h1"},
        {"name": "b", "host": "h2", "port": "4353", "timeout": "2.5", "password": "pw"},
        {"name": "c", "host": "h3", "password": ""},
    ])
    assert calls == [
        {"host": "h1", "port": 4352, "password": None, "timeout": 10.0},
        {"host": "h2", "port": 4353, "password": "pw", "timeout": 2.5},
        {"host": "h3", "port": 4352, "password": None, "timeout": 10.0},
    ]


def test_password_never_in_metrics(projector):
    projector.password = "s3cret"
    text = _render([_device(projector, password="s3cret")])
    assert f"probe_success{{{L}}} 1.0" in text
    assert "s3cret" not in text


def test_no_devices_yields_empty_families():
    text = _render([])
    assert "probe_success{" not in text and "pjlink_power_status{" not in text


def test_describe_lists_families():
    names = {m.name for m in PJLinkCollector([]).describe()}
    assert names == {
        "probe_success", "probe_duration_seconds", "pjlink_power_status", "pjlink_error_status",
        "pjlink_lamp_hours", "pjlink_lamp_on", "pjlink_filter_hours", "pjlink_device",
    }
