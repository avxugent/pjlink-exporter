"""Basic auth, allowed_clients and allowed_hosts/allowed_ports: parsing, matching, enforcement."""

from __future__ import annotations

import base64
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from pjlink_exporter import __main__ as m


@pytest.fixture(autouse=True)
def _no_env_overrides(monkeypatch):
    for var in ("PJLINK_AUTH_USERNAME", "PJLINK_AUTH_PASSWORD", "PJLINK_ALLOWED_CLIENTS"):
        monkeypatch.delenv(var, raising=False)


def _cfg(tmp_path, body=""):
    p = tmp_path / "c.yaml"
    p.write_text(body)
    return m.load_config(str(p))


# ---- config parsing ------------------------------------------------------


def test_defaults_are_open(tmp_path):
    cfg = _cfg(tmp_path)
    assert cfg["auth"] == {"username": None, "password": None}
    assert cfg["allowed_clients"] == [] and cfg["allowed_hosts"] == []
    assert cfg["allowed_ports"] == [4352]


def test_auth_from_file(tmp_path):
    cfg = _cfg(tmp_path, "auth: {username: u, password: p}\n")
    assert cfg["auth"] == {"username": "u", "password": "p"}


def test_auth_env_overrides_file(tmp_path, monkeypatch):
    monkeypatch.setenv("PJLINK_AUTH_USERNAME", "eu")
    monkeypatch.setenv("PJLINK_AUTH_PASSWORD", "ep")
    cfg = _cfg(tmp_path, "auth: {username: u, password: p}\n")
    assert cfg["auth"] == {"username": "eu", "password": "ep"}


def test_auth_from_env_only(tmp_path, monkeypatch):
    monkeypatch.setenv("PJLINK_AUTH_USERNAME", "eu")
    monkeypatch.setenv("PJLINK_AUTH_PASSWORD", "ep")
    assert _cfg(tmp_path)["auth"] == {"username": "eu", "password": "ep"}


@pytest.mark.parametrize("auth", ["{username: u}", "{password: p}", "{username: u, password: ''}"])
def test_half_configured_auth_fails_at_startup(tmp_path, auth):
    with pytest.raises(ValueError, match="auth"):
        _cfg(tmp_path, f"auth: {auth}\n")


def test_auth_defaults_not_mutated(tmp_path):
    _cfg(tmp_path, "auth: {username: u, password: p}\n")
    assert m._DEFAULT_CONFIG["auth"] == {"username": None, "password": None}


def test_allowed_clients_from_file(tmp_path):
    cfg = _cfg(tmp_path, "allowed_clients:\n  - 10.1.2.3\n  - 10.1.0.0/24\n  - '2001:db8::/32'\n")
    nets = [str(n) for n in cfg["allowed_clients"]]
    assert nets == ["10.1.2.3/32", "10.1.0.0/24", "2001:db8::/32"]


def test_allowed_clients_env_overrides_file(tmp_path, monkeypatch):
    monkeypatch.setenv("PJLINK_ALLOWED_CLIENTS", "192.0.2.1, 198.51.100.0/24 ,")
    cfg = _cfg(tmp_path, "allowed_clients: [10.0.0.1]\n")
    assert [str(n) for n in cfg["allowed_clients"]] == ["192.0.2.1/32", "198.51.100.0/24"]


def test_bad_allowed_clients_entry_fails_at_startup(tmp_path):
    with pytest.raises(ValueError, match="allowed_clients"):
        _cfg(tmp_path, "allowed_clients: [not-an-ip]\n")


def test_bad_allowed_hosts_regex_fails_at_startup(tmp_path):
    with pytest.raises(ValueError, match="allowed_hosts"):
        _cfg(tmp_path, "allowed_hosts: ['(unclosed']\n")


def test_allowed_ports_coerced_to_int(tmp_path):
    assert _cfg(tmp_path, "allowed_ports: ['4353', 4352]\n")["allowed_ports"] == [4353, 4352]


def test_main_exits_on_half_configured_auth(tmp_path, capsys):
    p = tmp_path / "c.yaml"
    p.write_text("auth: {username: u}\n")
    with pytest.raises(SystemExit):
        m.main(["-c", str(p)])
    assert "auth" in capsys.readouterr().err


# ---- shipped default -----------------------------------------------------


@pytest.mark.parametrize(
    ("host", "ok"),
    [
        ("proj0503001.private.ugent.be", True),
        ("proj5604001.ugent.be", True),
        ("proj1.ugent.be", True),
        ("proj.ugent.be", False),
        ("projx1.ugent.be", False),
        ("proj0503001.private.ugent.be.evil.com", False),
        ("xproj0503001.ugent.be", False),
        ("proj0503001.other.ugent.be", False),
        ("proj0503001.evil.be", False),
        ("pwr1.ugent.be", False),
        ("10.0.0.1", False),
        ("proj1.ugent.be/x", False),
        ("PROJ1.UGENT.BE", False),
    ],
)
def test_shipped_example_pattern(host, ok):
    cfg = m.load_config("config.example.yaml")
    assert cfg["allowed_hosts"], "example config should ship an allowed_hosts default"
    assert m._target_allowed(cfg, _dev(host)) is ok


def test_shipped_example_ports():
    cfg = m.load_config("config.example.yaml")
    assert cfg["allowed_ports"] == [4352]
    assert not m._target_allowed(cfg, _dev("proj1.ugent.be", 22))


def test_shipped_example_auth_and_clients_off():
    cfg = m.load_config("config.example.yaml")
    assert cfg["auth"] == {"username": None, "password": None}
    assert cfg["allowed_clients"] == []


# ---- matching ------------------------------------------------------------


def test_client_allowed(tmp_path):
    cfg = _cfg(tmp_path, "allowed_clients: [10.1.0.0/24, '2001:db8::/32']\n")
    assert m._client_allowed(cfg, "10.1.0.77")
    assert m._client_allowed(cfg, "::ffff:10.1.0.77")  # dual-stack mapped IPv4
    assert m._client_allowed(cfg, "2001:db8::1")
    assert m._client_allowed(cfg, "fe80::1%eth0") is False
    assert not m._client_allowed(cfg, "10.2.0.1")
    assert not m._client_allowed(cfg, "garbage")


def test_client_allowed_when_unrestricted(tmp_path):
    assert m._client_allowed(_cfg(tmp_path), "203.0.113.9")


def _dev(host, port=4352):
    return {"host": host, "port": port}


def test_target_allowed(tmp_path):
    cfg = _cfg(tmp_path, "allowed_hosts: ['proj\\d+\\.example\\.org']\n")
    assert m._target_allowed(cfg, _dev("proj12.example.org"))
    assert not m._target_allowed(cfg, _dev("proj12.example.org", 22))
    assert not m._target_allowed(cfg, _dev("proj12.example.org.evil.com"))  # fullmatch
    assert not m._target_allowed(cfg, _dev("evilproj12.example.org"))
    assert not m._target_allowed(cfg, _dev("169.254.169.254"))


def test_target_ports_configurable(tmp_path):
    cfg = _cfg(tmp_path, "allowed_hosts: ['h']\nallowed_ports: [4353]\n")
    assert m._target_allowed(cfg, _dev("h", 4353))
    assert not m._target_allowed(cfg, _dev("h"))  # default 4352 no longer allowed


def test_target_allowed_when_unrestricted(tmp_path):
    assert m._target_allowed(_cfg(tmp_path), _dev("anything", 1234))


# ---- enforcement over real HTTP -----------------------------------------


@pytest.fixture
def serve(monkeypatch):
    calls = []

    def fake_password(host):
        calls.append(host)

    monkeypatch.setattr(m.bao, "get_password", fake_password)
    servers = []

    def start(tmp_path, body=""):
        cfg = _cfg(tmp_path, body)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), m._make_handler(cfg))
        threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    start.bao_calls = calls
    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def _get(url, auth=None, header=None):
    req = urllib.request.Request(url)  # noqa: S310 - local test server
    if auth is not None:
        req.add_header("Authorization", "Basic " + base64.b64encode(auth.encode()).decode())
    if header is not None:
        req.add_header("Authorization", header)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 - local test server
            return r.status, r.headers, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read().decode()


AUTH = "auth: {username: prom, password: s3cret}\n"
GUARDED = ["/", "/metrics", "/probe", "/probe?host=127.0.0.1&port=1&timeout=1", "/nope"]


@pytest.mark.parametrize("path", GUARDED)
def test_no_auth_configured_means_open(serve, tmp_path, path):
    assert _get(serve(tmp_path) + path)[0] != 401


@pytest.mark.parametrize("path", GUARDED)
def test_auth_required_on_guarded_endpoints(serve, tmp_path, path):
    code, headers, _ = _get(serve(tmp_path, AUTH) + path)
    assert code == 401
    assert headers["WWW-Authenticate"].startswith('Basic realm="pjlink-exporter"')
    assert serve.bao_calls == []  # nothing looked up / probed without auth


@pytest.mark.parametrize(
    "kw",
    [
        {"auth": "prom:wrong"},
        {"auth": "other:s3cret"},
        {"auth": "prom:s3cret "},
        {"auth": "prom"},
        {"header": "Bearer s3cret"},
        {"header": "basic " + base64.b64encode(b"prom:s3cret").decode()},  # scheme is exact
        {"header": ""},
    ],
)
def test_auth_bad_credentials(serve, tmp_path, kw):
    assert _get(serve(tmp_path, AUTH) + "/metrics", **kw)[0] == 401


def test_auth_ok(serve, tmp_path):
    base = serve(tmp_path, AUTH)
    assert _get(base + "/metrics", auth="prom:s3cret")[0] == 200
    assert _get(base + "/", auth="prom:s3cret")[0] == 200


def test_auth_ok_probe(serve, tmp_path, projector):
    base = serve(tmp_path, AUTH)
    code, _, body = _get(
        base + f"/probe?host=127.0.0.1&port={projector.port}&name=p", auth="prom:s3cret")
    assert code == 200 and 'probe_success{device="p",host="127.0.0.1"} 1.0' in body


def test_auth_non_ascii_password(serve, tmp_path):
    base = serve(tmp_path, "auth: {username: prom, password: 'pässwörd'}\n")
    assert _get(base + "/metrics", auth="prom:pässwörd")[0] == 200
    assert _get(base + "/metrics", auth="prom:passwort")[0] == 401


def test_healthz_open_with_auth(serve, tmp_path):
    code, _, body = _get(serve(tmp_path, AUTH) + "/healthz")
    assert (code, body) == (200, "OK")


@pytest.mark.parametrize("path", GUARDED)
def test_client_outside_allowlist_gets_403(serve, tmp_path, path):
    base = serve(tmp_path, "allowed_clients: [203.0.113.0/24]\n")
    assert _get(base + path)[0] == 403
    assert serve.bao_calls == []  # rejected before any credential lookup


def test_healthz_open_to_any_client(serve, tmp_path):
    base = serve(tmp_path, "allowed_clients: [203.0.113.0/24]\n" + AUTH)
    assert _get(base + "/healthz")[0] == 200


def test_client_inside_allowlist_ok(serve, tmp_path):
    base = serve(tmp_path, "allowed_clients: [127.0.0.0/8]\n")
    assert _get(base + "/metrics")[0] == 200


def test_allowlist_is_checked_before_auth(serve, tmp_path):
    # Correct credentials don't help a client outside the allowlist.
    base = serve(tmp_path, "allowed_clients: [203.0.113.0/24]\n" + AUTH)
    assert _get(base + "/metrics", auth="prom:s3cret")[0] == 403


def test_auth_and_allowlist_together(serve, tmp_path):
    base = serve(tmp_path, "allowed_clients: [127.0.0.1]\n" + AUTH)
    assert _get(base + "/metrics")[0] == 401
    assert _get(base + "/metrics", auth="prom:s3cret")[0] == 200


def test_url_mode_target_outside_allowlist_gets_403_without_lookup(serve, tmp_path):
    base = serve(tmp_path, "allowed_hosts: ['proj\\d+\\.example\\.org']\n")
    assert _get(base + "/probe?host=evil.example.com")[0] == 403
    assert _get(base + "/probe?host=proj1.example.org&port=22")[0] == 403
    assert _get(base + "/probe?host=proj1.example.org.evil.com")[0] == 403
    assert serve.bao_calls == []  # OpenBao never consulted for rejected targets


def test_rejected_target_counts_as_error(serve, tmp_path):
    base = serve(tmp_path, "allowed_hosts: ['only']\n")
    sample = {"result": "error"}
    before = m.REGISTRY.get_sample_value("pjlink_exporter_probe_requests_total", sample) or 0
    _get(base + "/probe?host=other")
    after = m.REGISTRY.get_sample_value("pjlink_exporter_probe_requests_total", sample)
    assert after == before + 1


def test_bad_params_still_400_with_allowlist(serve, tmp_path):
    base = serve(tmp_path, "allowed_hosts: ['h']\n")
    assert _get(base + "/probe?host=h&port=abc")[0] == 400


def test_url_mode_allowed_target_proceeds(serve, tmp_path, projector):
    body = f"allowed_hosts: ['127\\.0\\.0\\.1']\nallowed_ports: [{projector.port}]\n"
    base = serve(tmp_path, body)
    code, _, body = _get(base + f"/probe?host=127.0.0.1&port={projector.port}")
    assert code == 200 and "} 1.0" in body
    assert serve.bao_calls == ["127.0.0.1"]


def test_config_devices_bypass_target_restriction(serve, tmp_path):
    body = (
        "allowed_hosts: ['only\\.this\\.host']\n"
        "devices:\n  - name: d\n    host: 127.0.0.1\n    port: 1\n    timeout: 1\n"
    )
    assert _get(serve(tmp_path, body) + "/probe")[0] == 200


def test_auth_header_never_logged(serve, tmp_path, caplog):
    caplog.set_level("DEBUG")
    base = serve(tmp_path, AUTH)
    _get(base + "/metrics", auth="prom:s3cret")
    _get(base + "/metrics", auth="prom:wrong")
    token = base64.b64encode(b"prom:s3cret").decode()
    assert "s3cret" not in caplog.text and token not in caplog.text
