import pytest
from fastapi.testclient import TestClient

from app.client_address import client_address
from app.main import app

PROXY = "172.30.250.10"


@pytest.fixture(autouse=True)
def trusted(monkeypatch):
    monkeypatch.setenv("M1_TRUSTED_PROXIES", PROXY)


def test_untrusted_peer_cannot_choose_its_address():
    assert client_address("198.51.100.7", [b"203.0.113.1"]) == "198.51.100.7"


def test_trusted_proxy_entry_is_used_and_client_prefix_ignored():
    assert client_address(PROXY, [b"1.1.1.1, 203.0.113.9"]) == "203.0.113.9"
    assert client_address(PROXY, [b"1.1.1.1", b"203.0.113.9"]) == "203.0.113.9"


@pytest.mark.parametrize("header", [[], [b""], [b"garbage"], [b"203.0.113.1, nope"]])
def test_bad_header_falls_back_to_the_proxy(header):
    assert client_address(PROXY, header) == PROXY


@pytest.mark.parametrize("setting", ["", "0.0.0.0/0", "10.0.0.0/8", "not-an-ip"])
def test_empty_broad_or_invalid_setting_trusts_nobody(monkeypatch, setting):
    monkeypatch.setenv("M1_TRUSTED_PROXIES", setting)
    assert client_address("10.1.2.3", [b"203.0.113.1"]) == "10.1.2.3"


def attempt(client, forwarded):
    return client.post(
        "/v1/auth/token", data={"username": "wrong", "password": "wrong"},
        headers={"X-Forwarded-For": forwarded},
    ).status_code


def test_users_behind_proxy_have_separate_limits(monkeypatch):
    monkeypatch.setenv("M1_LOGIN_RATE_PER_MINUTE", "2")
    monkeypatch.setattr("app.operations.time.time", lambda: 1_000_000.0)
    client = TestClient(app, client=(PROXY, 5000))
    assert [attempt(client, "203.0.113.1") for _ in range(3)][-1] == 429
    assert attempt(client, "203.0.113.2") != 429


def test_direct_client_cannot_rotate_forged_addresses(monkeypatch):
    monkeypatch.setenv("M1_LOGIN_RATE_PER_MINUTE", "2")
    monkeypatch.setattr("app.operations.time.time", lambda: 1_000_000.0)
    client = TestClient(app, client=("198.51.100.7", 5000))
    assert [attempt(client, f"203.0.113.{i}") for i in range(3)][-1] == 429
