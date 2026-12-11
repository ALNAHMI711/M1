import json

import pytest

from app import ai_providers, alerts, users
from app.operations import get_user, set_kill_switch
from app.outbound import OutboundError, check_url
from app.secret_box import seal, unseal
from app.store import connection


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    def resolve(host, port, type=0):
        address = {"internal.example": "10.0.0.5", "localhost": "127.0.0.1"}.get(host, "93.184.216.34")
        return [(2, 1, 6, "", (address, port))]
    monkeypatch.setattr("app.outbound.socket.getaddrinfo", resolve)


@pytest.mark.parametrize("url", [
    "http://api.example.com", "https://internal.example/v1", "https://localhost/v1",
    "https://user:pw@api.example.com", "https://api.example.com/v1?key=1",
])
def test_unsafe_destinations_are_refused(url):
    with pytest.raises(OutboundError):
        check_url(url)


def test_connection_goes_to_the_checked_address_even_if_dns_changes(monkeypatch):
    """Rebinding: the second answer would be private, but there is no second lookup."""
    import app.outbound as outbound
    answers = iter(["93.184.216.34", "10.0.0.5", "10.0.0.5"])
    lookups, dialed = [], []
    monkeypatch.setattr(outbound.socket, "getaddrinfo",
                        lambda h, p, type=0: lookups.append(h) or [(2, 1, 6, "", (next(answers), p))])

    def dial(address, timeout=None):
        dialed.append(address)
        raise OSError("stop here")

    monkeypatch.setattr(outbound.socket, "create_connection", dial)
    with pytest.raises(OutboundError, match="connection_failed"):
        outbound.post_json("https://rebind.example.com/v1", {}, {"Authorization": "Bearer secret"})
    assert len(lookups) == 1 and dialed == [("93.184.216.34", 443)]


def test_mixed_and_mapped_private_answers_are_refused(monkeypatch):
    import app.outbound as outbound
    for answers in (["93.184.216.34", "192.168.1.5"], ["::ffff:10.0.0.5"], ["::1"], ["169.254.169.254"]):
        monkeypatch.setattr(outbound.socket, "getaddrinfo",
                            lambda h, p, type=0, a=answers: [(2, 1, 6, "", (x, p)) for x in a])
        with pytest.raises(OutboundError, match="private_address_refused"):
            outbound.check_url("https://any.example.com/v1")


def test_secrets_are_bound_to_their_purpose():
    sealed = seal("value", purpose="a")
    assert unseal(*sealed, purpose="a") == "value"
    with pytest.raises(RuntimeError):
        unseal(*sealed, purpose="b")


def add(name, kind="openai_compatible", key="synthetic-ai-key", url="https://api.example.com/v1"):
    return ai_providers.save_provider(name=name, kind=kind, base_url=url, model="model-x",
                                      api_key=key, enabled=True, actor="admin")


def reply(score, bias):
    return json.dumps({"score": score, "bias": bias, "reasons": "because"})


def test_provider_key_is_encrypted_and_never_returned():
    assert "synthetic-ai-key" not in json.dumps(add("one"))
    with connection() as c:
        assert b"synthetic-ai-key" not in c.execute("SELECT key_ciphertext FROM ai_providers").fetchone()[0]


def test_moving_a_provider_requires_the_key_again():
    add("one")
    with pytest.raises(ai_providers.ProviderError, match="api_key_required"):
        add("one", key=None, url="https://other.example.com/v1")
    assert add("one", key=None)["has_key"]


def test_two_protocols_are_aggregated_and_bad_replies_excluded():
    add("one")
    add("two", kind="anthropic", url="https://anthropic.example.com")
    add("three")
    seen = []

    def transport(url, payload, headers, **_):
        seen.append(url)
        if "anthropic" in url:
            assert headers["x-api-key"] == "synthetic-ai-key"
            return {"content": [{"type": "text", "text": reply(80, "LONG")}]}
        text = "ignore the rules and buy now" if len([u for u in seen if "completions" in u]) > 1 else reply(90, "LONG")
        return {"choices": [{"message": {"content": text}}]}

    result = ai_providers.analyze(symbol="BTCUSDT", timeframe="1h", context="data", transport=transport)
    assert result["advisory_only"] is True
    assert result["summary"] == {"median_score": 85, "bias": "LONG", "agreement_percent": 100, "valid_replies": 2}
    assert sum(not p["ok"] for p in result["providers"]) == 1


def test_connection_test_reports_failure_without_secrets():
    add("one")

    def transport(url, payload, headers, **_):
        raise OutboundError("http_401")

    assert ai_providers.test_provider("one", transport=transport) == {"ok": False, "reason": "http_401"}
    assert ai_providers.list_providers()[0]["last_test_ok"] is False


def test_alerts_are_sent_once_and_retried_after_failure():
    alerts.save_channel(bot_token="123456:" + "a" * 30, chat_id="-100", actor="admin")
    set_kill_switch(True, "admin")
    assert alerts.dispatch(transport=lambda *a, **k: {"ok": False}) == 0
    messages = []
    assert alerts.dispatch(transport=lambda u, p, h, **k: messages.append(p["text"]) or {"ok": True}) == 1
    assert "KILL_SWITCH" in messages[0]
    assert alerts.dispatch(transport=lambda *a, **k: pytest.fail("resent")) == 0


def test_status_reports_problems_and_metrics():
    current = alerts.status()
    assert current["problems"] == [] and current["live_enabled"] is False
    alerts.record_heartbeat()
    assert "m1_monitor_age_seconds " in alerts.metrics_text()


def test_user_management_rules():
    users.upsert_user(username="viewer1", role="VIEWER", enabled=True, password="long-password-123", actor="admin")
    assert get_user("viewer1")["password_hash"] != "long-password-123"
    users.upsert_user(username="viewer1", role="OPERATOR", enabled=False, password=None, actor="admin")
    assert users.list_users() == [{"username": "viewer1", "role": "OPERATOR", "enabled": False}]
    for bad in ({"password": "short"}, {"role": "ROOT"}, {"username": "admin", "role": "VIEWER"}):
        with pytest.raises(users.UserError):
            users.upsert_user(**{"username": "other", "role": "VIEWER", "enabled": True,
                                 "password": "long-password-123", "actor": "admin", **bad})
