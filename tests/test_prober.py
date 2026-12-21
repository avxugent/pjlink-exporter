"""probe_device() against a fake PJLink device over real loopback TCP."""

from __future__ import annotations

import hashlib
import socket

import pytest

from pjlink_exporter import prober
from pjlink_exporter.prober import ProbeResult, probe_device

from .conftest import SEED


def _probe(dev, **kw) -> ProbeResult:
    return probe_device("127.0.0.1", port=dev.port, timeout=3, **kw)


# ---- happy paths ---------------------------------------------------------


def test_class2_device_full_result(projector):
    r = _probe(projector)
    assert r.success and r.error is None
    assert r.pjlink_class == 2
    assert r.power_state == 1
    assert r.errors == {
        "fan": 0, "lamp": 0, "temperature": 0, "cover_open": 0, "filter": 1, "other": 0,
    }
    assert r.lamps == [(1234, True)]
    assert r.filter_hours == 567
    assert (r.name, r.manufacturer, r.product_name, r.version) == (
        "Room 101", "EPSON", "EB-L520U", "1.02",
    )
    assert r.duration_seconds > 0


def test_query_sequence_and_wire_format(projector):
    _probe(projector)
    assert projector.received == [
        "%1CLSS ?", "%1POWR ?", "%1ERST ?", "%1LAMP ?", "%2FILT ?",
        "%1NAME ?", "%1INF1 ?", "%1INF2 ?", "%1INFO ?",
    ]
    assert projector.connections == 1  # one connection per probe, every query on it


def test_class1_device_skips_filt(projector):
    projector.responses["%1CLSS"] = "1"
    r = _probe(projector)
    assert r.success and r.pjlink_class == 1 and r.filter_hours is None
    assert "%2FILT" not in projector.commands()


@pytest.mark.parametrize("clss", ["ERR1", "x"])
def test_clss_failure_assumes_class1(projector, clss):
    projector.responses["%1CLSS"] = clss
    r = _probe(projector)
    assert r.success and r.pjlink_class == 1
    assert "%2FILT" not in projector.commands()


@pytest.mark.parametrize("code", ["0", "1", "2", "3"])
def test_power_states(projector, code):
    projector.responses["%1POWR"] = code
    assert _probe(projector).power_state == int(code)


def test_multiple_lamps(projector):
    projector.responses["%1LAMP"] = "100 1 200 0 0 0"
    assert _probe(projector).lamps == [(100, True), (200, False), (0, False)]


# ---- optional queries are best-effort ------------------------------------


@pytest.mark.parametrize("cmd", ["%1ERST", "%1LAMP", "%2FILT", "%1NAME", "%1INF1", "%1INF2",
                                 "%1INFO"])
@pytest.mark.parametrize("err", ["ERR1", "ERR2", "ERR3", "ERR4"])
def test_optional_query_errx_does_not_fail_probe(projector, cmd, err):
    projector.responses[cmd] = err
    r = _probe(projector)
    assert r.success and r.error is None
    # The rest of the sequence still ran after the declined query.
    assert projector.commands()[-1] == "%1INFO"


def test_all_optional_queries_unsupported(projector):
    projector.responses = {"%1POWR": "0"}
    r = _probe(projector)
    assert r.success and r.power_state == 0 and r.pjlink_class == 1
    assert r.errors == {} and r.lamps == [] and r.filter_hours is None
    assert r.name is r.manufacturer is r.product_name is r.version is None


@pytest.mark.parametrize("erst", ["00000", "0000000", "00a000", ""])
def test_malformed_erst_ignored(projector, erst):
    projector.responses["%1ERST"] = erst
    r = _probe(projector)
    assert r.success and r.errors == {}


@pytest.mark.parametrize("lamp", ["abc 1", "x"])
def test_malformed_lamp_ignored(projector, lamp):
    projector.responses["%1LAMP"] = lamp
    r = _probe(projector)
    assert r.success and r.lamps == []


def test_lamp_odd_field_count_drops_trailing_value(projector):
    projector.responses["%1LAMP"] = "100 1 200"
    assert _probe(projector).lamps == [(100, True)]


def test_malformed_filt_ignored(projector):
    projector.responses["%2FILT"] = "n/a"
    r = _probe(projector)
    assert r.success and r.filter_hours is None


def test_empty_name_is_kept_as_empty_string(projector):
    projector.responses["%1NAME"] = ""
    assert _probe(projector).name == ""


def test_non_ascii_name_decoded(projector):
    projector.responses["%1NAME"] = "Zaal Ω"
    assert _probe(projector).name == "Zaal Ω"


# ---- POWR is mandatory ---------------------------------------------------


@pytest.mark.parametrize("err", ["ERR1", "ERR2", "ERR3", "ERR4"])
def test_powr_errx_fails_probe(projector, err):
    projector.responses["%1POWR"] = err
    r = _probe(projector)
    assert not r.success and "POWR" in r.error
    assert r.power_state is None


def test_powr_non_numeric_fails_probe(projector):
    projector.responses["%1POWR"] = "on"
    r = _probe(projector)
    assert not r.success and "POWR" in r.error


# ---- authentication ------------------------------------------------------


def test_auth_prefix_only_on_first_command(projector):
    projector.password = "s3cret"
    r = _probe(projector, password="s3cret")
    assert r.success and r.version == "1.02"
    digest = hashlib.md5((SEED + "s3cret").encode()).hexdigest()  # noqa: S324
    assert projector.received[0] == f"{digest}%1CLSS ?"
    assert all(not line.startswith(digest) for line in projector.received[1:])


def test_wrong_password_reports_auth_failure(projector):
    projector.password = "s3cret"
    r = _probe(projector, password="wrong")
    assert not r.success and "authentication failed" in r.error


def test_password_required_but_not_configured(projector):
    projector.password = "s3cret"
    r = _probe(projector)
    assert not r.success and "requires a password" in r.error
    assert projector.received == []  # nothing sent without credentials


def test_password_given_to_open_device_is_harmless(projector):
    r = _probe(projector, password="unused")
    assert r.success
    assert projector.received[0] == "%1CLSS ?"  # no prefix when the device didn't ask


def test_erra_greeting(projector):
    projector.greeting = "PJLINK ERRA"
    r = _probe(projector, password="x")
    assert not r.success and "rejected the connection" in r.error


# ---- protocol / connection failures --------------------------------------


@pytest.mark.parametrize("greeting", ["HELLO", "PJLINK", "PJLINK 2", "PJLINK 1", ""])
def test_bad_greeting(projector, greeting):
    projector.greeting = greeting
    r = _probe(projector, password="x")
    assert not r.success and "greeting" in r.error


def test_connection_closed_after_greeting(projector):
    projector.close_after_greeting = True
    r = _probe(projector)
    assert not r.success and "closed by device" in r.error


def test_greeting_without_terminator_is_capped(projector):
    projector.greeting_bytes = b"x" * (prober._MAX_LINE_BYTES + 10)
    r = _probe(projector)
    assert not r.success and "max length" in r.error


def test_response_for_wrong_command(projector):
    projector.raw["%1POWR"] = "%1LAMP=1"
    r = _probe(projector)
    assert not r.success and "unexpected response to POWR" in r.error


def test_protocol_error_after_powr_keeps_success(projector):
    # Power state was already read, so the device is up; a garbled later reply is logged
    # on the result but doesn't retract success.
    projector.raw["%1NAME"] = "garbage"
    r = _probe(projector)
    assert r.success and r.power_state == 1 and r.error


def test_connection_refused():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # bound but not listening -> refused
        r = probe_device("127.0.0.1", port=port, timeout=2)
    assert not r.success and r.error and r.duration_seconds >= 0


def test_timeout_when_device_silent():
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        r = probe_device("127.0.0.1", port=srv.getsockname()[1], timeout=0.3)
    assert not r.success and "timed out" in r.error


@pytest.mark.parametrize(
    "kw",
    [
        {"host": "bad..host"},           # un-encodable hostname (idna)
        {"host": "127.0.0.1", "timeout": -1},
        {"host": "127.0.0.1", "timeout": float("nan")},
    ],
)
def test_bad_inputs_fail_probe_instead_of_raising(kw):
    r = probe_device(**{"port": 1, "timeout": 1, **kw})
    assert not r.success and r.error
