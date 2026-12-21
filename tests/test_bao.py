"""bao.get_password with hvac mocked out -- no OpenBao needed."""

from __future__ import annotations

import pytest

from pjlink_exporter import bao


class FakeClient:
    last_kwargs: dict = {}
    last_path: tuple = ()
    v1_data: dict = {"password": "p1"}
    v2_data: dict = {"password": "p2"}

    def __init__(self, **kwargs):
        FakeClient.last_kwargs = kwargs
        self.secrets = self
        self.kv = self
        self.v1 = self
        self.v2 = self

    def read_secret(self, mount_point, path):
        FakeClient.last_path = ("v1", mount_point, path)
        return {"data": FakeClient.v1_data}

    def read_secret_version(self, mount_point, path):
        FakeClient.last_path = ("v2", mount_point, path)
        return {"data": {"data": FakeClient.v2_data}}


@pytest.fixture
def configured(monkeypatch):
    for name, value in {
        "BAO_ADDR": "https://bao.example",
        "BAO_TOKEN": "tok-SECRET",
        "BAO_KV_MOUNT": "secret",
        "BAO_PATH_PREFIX": "pjlink",
        "BAO_KV_VERSION": "2",
        "BAO_CACERT": None,
        "BAO_NAMESPACE": None,
    }.items():
        monkeypatch.setattr(bao, name, value)
    monkeypatch.setattr(bao.hvac, "Client", FakeClient)
    monkeypatch.setattr(FakeClient, "v1_data", {"password": "p1"})
    monkeypatch.setattr(FakeClient, "v2_data", {"password": "p2"})


def test_kv2_lookup(configured):
    assert bao.get_password("proj1") == "p2"
    assert FakeClient.last_path == ("v2", "secret", "pjlink/proj1")


def test_kv1_lookup(configured, monkeypatch):
    monkeypatch.setattr(bao, "BAO_KV_VERSION", "1")
    assert bao.get_password("proj1") == "p1"
    assert FakeClient.last_path == ("v1", "secret", "pjlink/proj1")


@pytest.mark.parametrize("prefix", ["", "/", "/pjlink/"])
def test_prefix_slashes_give_clean_path(configured, monkeypatch, prefix):
    monkeypatch.setattr(bao, "BAO_PATH_PREFIX", prefix)
    bao.get_password("proj1")
    assert FakeClient.last_path[2] in ("proj1", "pjlink/proj1")
    assert not FakeClient.last_path[2].startswith("/")


def test_client_args(configured, monkeypatch):
    bao.get_password("proj1")
    assert FakeClient.last_kwargs == {
        "url": "https://bao.example", "token": "tok-SECRET", "namespace": None, "verify": True,
    }
    monkeypatch.setattr(bao, "BAO_CACERT", "/ca.pem")
    monkeypatch.setattr(bao, "BAO_NAMESPACE", "ns1")
    bao.get_password("proj1")
    assert FakeClient.last_kwargs["verify"] == "/ca.pem"
    assert FakeClient.last_kwargs["namespace"] == "ns1"


@pytest.mark.parametrize("unset", ["BAO_ADDR", "BAO_TOKEN"])
def test_unconfigured_returns_none(configured, monkeypatch, unset):
    monkeypatch.setattr(bao, unset, None)
    assert bao.get_password("proj1") is None


def test_empty_hostname_returns_none(configured):
    assert bao.get_password("") is None


def test_failure_returns_none_and_never_logs_secret(configured, monkeypatch, caplog):
    def boom(**kw):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(bao.hvac, "Client", boom)
    assert bao.get_password("proj1") is None
    assert "connection reset" in caplog.text
    assert "tok-SECRET" not in caplog.text


def test_secret_without_password_key_returns_none(configured, monkeypatch, caplog):
    monkeypatch.setattr(FakeClient, "v2_data", {"username": "nope"})
    assert bao.get_password("proj1") is None


def test_secret_value_never_logged(configured, caplog):
    caplog.set_level("DEBUG")
    assert bao.get_password("proj1") == "p2"
    assert "p2" not in caplog.text


def test_env_fallback_to_vault_vars(monkeypatch):
    import importlib

    for var in ("BAO_ADDR", "BAO_TOKEN", "BAO_CACERT", "BAO_NAMESPACE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example")
    monkeypatch.setenv("VAULT_TOKEN", "vt")
    monkeypatch.setenv("BAO_ADDR", "https://bao.example")
    try:
        reloaded = importlib.reload(bao)
        assert reloaded.BAO_ADDR == "https://bao.example"  # BAO_* wins
        assert reloaded.BAO_TOKEN == "vt"  # VAULT_* fallback
    finally:
        monkeypatch.undo()
        importlib.reload(bao)
