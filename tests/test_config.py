"""load_config, query-param device building, password resolution and log redaction."""

from __future__ import annotations

import math

import pytest

from pjlink_exporter import __main__ as m


def _write(tmp_path, text):
    p = tmp_path / "c.yaml"
    p.write_text(text)
    return str(p)


def test_defaults_when_file_empty(tmp_path):
    cfg = m.load_config(_write(tmp_path, ""))
    assert cfg == {"listen_host": "0.0.0.0", "listen_port": 9878, "log_level": "INFO",
                   "auth": {"username": None, "password": None}, "allowed_clients": [],
                   "allowed_hosts": [], "allowed_ports": [4352], "devices": []}


def test_top_level_override(tmp_path):
    cfg = m.load_config(_write(tmp_path, "listen_port: 1234\nlog_level: DEBUG\n"))
    assert cfg["listen_port"] == 1234 and cfg["log_level"] == "DEBUG"
    assert cfg["listen_host"] == "0.0.0.0"


def test_device_defaults_applied(tmp_path):
    cfg = m.load_config(_write(tmp_path, "devices:\n  - name: a\n    host: h\n"))
    assert cfg["devices"] == [{"name": "a", "host": "h", "port": 4352, "timeout": 10.0,
                               "password": None}]


def test_device_values_kept(tmp_path):
    cfg = m.load_config(_write(
        tmp_path, "devices:\n  - {name: a, host: h, port: 4353, timeout: 2, password: pw}\n"))
    assert cfg["devices"][0] == {"name": "a", "host": "h", "port": 4353, "timeout": 2,
                                 "password": "pw"}


def test_defaults_not_shared_between_loads(tmp_path):
    m.load_config(_write(tmp_path, "devices:\n  - {name: a, host: h}\n"))
    assert m._DEFAULT_CONFIG["devices"] == []


@pytest.mark.parametrize("body", ["devices:\n  - host: h\n", "devices:\n  - name: a\n"])
def test_missing_required_device_fields(tmp_path, body):
    with pytest.raises(ValueError, match="missing the required"):
        m.load_config(_write(tmp_path, body))


def test_missing_file():
    with pytest.raises(FileNotFoundError):
        m.load_config("/nonexistent/config.yaml")


def test_example_config_loads():
    cfg = m.load_config("config.example.yaml")
    assert cfg["listen_port"] == 9878 and cfg["devices"] == []


# ---- URL-parameter mode --------------------------------------------------


def test_device_from_query_params_defaults():
    assert m._device_from_query_params({"host": ["h"]}) == {
        "host": "h", "name": "h", "port": 4352, "timeout": 10.0, "password": None,
    }


def test_device_from_query_params_full():
    d = m._device_from_query_params(
        {"host": ["h"], "name": ["n"], "port": ["4353"], "timeout": ["2.5"], "password": ["p"]}
    )
    assert d == {"host": "h", "name": "n", "port": 4353, "timeout": 2.5, "password": "p"}


def test_device_from_query_params_first_value_wins():
    assert m._device_from_query_params({"host": ["a", "b"]})["host"] == "a"


@pytest.mark.parametrize(
    "bad",
    [
        {"host": [""]},
        {"port": ["abc"]}, {"port": ["0"]}, {"port": ["65536"]}, {"port": ["-1"]},
        {"timeout": ["x"]}, {"timeout": ["0"]}, {"timeout": ["-5"]},
        {"timeout": ["nan"]}, {"timeout": ["inf"]},
    ],
)
def test_device_from_query_params_rejects_bad_values(bad):
    with pytest.raises(ValueError):
        m._device_from_query_params({"host": ["h"], **bad})


def test_device_from_query_params_boundaries():
    d = m._device_from_query_params({"host": ["h"], "port": ["65535"], "timeout": ["0.01"]})
    assert d["port"] == 65535 and math.isclose(d["timeout"], 0.01)


# ---- password resolution -------------------------------------------------


def test_resolve_passwords_prefers_openbao(monkeypatch):
    monkeypatch.setattr(m.bao, "get_password", lambda host: "from-bao")
    orig = {"name": "n", "host": "h", "password": "p"}
    (out,) = m._resolve_passwords([orig])
    assert out["password"] == "from-bao"
    assert orig["password"] == "p"  # input not mutated


def test_resolve_passwords_falls_back(monkeypatch):
    monkeypatch.setattr(m.bao, "get_password", lambda host: None)
    (out,) = m._resolve_passwords([{"name": "n", "host": "h", "password": "p"}])
    assert out["password"] == "p"


def test_resolve_passwords_keyed_by_host(monkeypatch):
    seen = []
    monkeypatch.setattr(m.bao, "get_password", lambda host: seen.append(host))
    m._resolve_passwords([{"name": "a", "host": "h1"}, {"name": "b", "host": "h2"}])
    assert seen == ["h1", "h2"]


def test_resolve_passwords_never_logs_password(monkeypatch, caplog):
    caplog.set_level("DEBUG")
    monkeypatch.setattr(m.bao, "get_password", lambda host: "bao-SECRET")
    m._resolve_passwords([{"name": "n", "host": "h", "password": "cfg-SECRET"}])
    assert "SECRET" not in caplog.text and "source=openbao" in caplog.text


# ---- log redaction -------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/probe", "/probe"),
        ("/probe?host=h", "/probe?host=h"),
        ("/probe?host=h&password=s3cret", "/probe?host=h&password=***"),
        ("/probe?password=a&password=b", "/probe?password=***&password=***"),
        ("/probe?password=", "/probe?password=***"),
    ],
)
def test_redact_query(path, expected):
    assert m._redact_query(path) == expected


# ---- CLI -----------------------------------------------------------------


def test_cli_defaults(monkeypatch):
    monkeypatch.delenv("PJLINK_CONFIG", raising=False)
    args = m._build_arg_parser().parse_args([])
    assert (args.config, args.host, args.port, args.log_level) == ("config.yaml", None, None, None)


def test_cli_config_from_env(monkeypatch):
    monkeypatch.setenv("PJLINK_CONFIG", "/etc/x.yaml")
    assert m._build_arg_parser().parse_args([]).config == "/etc/x.yaml"


def test_cli_rejects_bad_log_level():
    with pytest.raises(SystemExit):
        m._build_arg_parser().parse_args(["--log-level", "LOUD"])


@pytest.mark.parametrize("body", [None, "devices:\n  - host: h\n", "devices: [\n"])
def test_main_exits_on_bad_config(tmp_path, capsys, body):
    path = _write(tmp_path, body) if body is not None else str(tmp_path / "missing.yaml")
    with pytest.raises(SystemExit) as exc:
        m.main(["-c", path])
    assert exc.value.code == 1
    assert "ERROR" in capsys.readouterr().err
