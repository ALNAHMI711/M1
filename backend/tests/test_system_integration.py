"""System-level checks through the real HTTP application (no exchange access)."""
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.auth import create_access_token
from app.main import app
from app.paper import PaperOrder



def buy(identifier):
    return PaperOrder(client_order_id=identifier, symbol="BTCUSDT", side="BUY", quantity="1",
                      price="100", stop_loss="90", take_profit="125", score=90)


SECRET = "test-secret-for-integration-0123456789"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("M1_AUTH_SECRET", SECRET)
    with TestClient(app) as c:
        yield c


def headers(role, name=None):
    return {"Authorization": f"Bearer {create_access_token(name or role.lower(), role)}"}


ADMIN_ONLY = [
    ("GET", "/v1/admin/users"), ("GET", "/v1/admin/ai/providers"),
    ("GET", "/v1/admin/alerts/telegram"), ("PUT", "/v1/control/kill-switch"),
]
PROTECTED = ADMIN_ONLY + [
    ("GET", "/v1/monitoring/status"), ("GET", "/v1/monitoring/metrics"),
    ("GET", "/v1/binance/spot/positions"), ("GET", "/v1/binance/spot/risk-ledger"),
    ("GET", "/v1/trade-plans"), ("GET", "/v1/paper/account"),
    ("GET", "/v1/admin/settings/testnet"), ("GET", "/v1/control/audit"),
]


def call(client, method, path, hdrs=None):
    return client.request(method, path, headers=hdrs or {}, json={} if method == "PUT" else None)


@pytest.mark.parametrize("method,path", PROTECTED)
def test_every_protected_route_rejects_anonymous_callers(client, method, path):
    assert call(client, method, path).status_code == 401


@pytest.mark.parametrize("method,path", ADMIN_ONLY)
def test_admin_routes_reject_every_lower_role(client, method, path):
    for role in ("VIEWER", "OPERATOR", "TRADING_ADMIN"):
        assert call(client, method, path, headers(role)).status_code == 403, (role, path)


def test_live_is_reported_closed_everywhere(client):
    assert client.get("/health").json()["live_enabled"] is False
    assert client.get("/ready").json()["live_enabled"] is False
    assert client.get("/v1/monitoring/status", headers=headers("VIEWER")).json()["live_enabled"] is False
    assert client.get("/v1/control/kill-switch", headers=headers("VIEWER")).json()["live_enabled"] is False


def test_kill_switch_blocks_paper_orders_and_is_audited(client):
    body = buy("integration-ks-1").model_dump(mode="json")
    assert client.put("/v1/control/kill-switch", headers=headers("ADMIN"), json={"enabled": True}).status_code == 200
    blocked = client.post("/v1/paper/orders", headers=headers("OPERATOR"), json=body)
    assert blocked.status_code >= 400
    assert client.put("/v1/control/kill-switch", headers=headers("ADMIN"), json={"enabled": False}).status_code == 200
    assert client.post("/v1/paper/orders", headers=headers("OPERATOR"), json=body).status_code == 200
    events = client.get("/v1/control/audit?limit=50", headers=headers("VIEWER")).json()["items"]
    assert any(e["event"] == "KILL_SWITCH" for e in events)


def test_provider_and_telegram_secrets_never_leave_the_server(client, monkeypatch):
    monkeypatch.setattr("app.outbound.socket.getaddrinfo",
                        lambda h, p, type=0: [(2, 1, 6, "", ("93.184.216.34", p))])
    admin = headers("ADMIN")
    key, token = "sk-integration-secret-value", "123456:" + "T" * 30
    saved = client.put("/v1/admin/ai/providers/main", headers=admin, json={
        "kind": "openai_compatible", "base_url": "https://api.example.com/v1", "model": "m", "api_key": key})
    assert saved.status_code == 200
    client.put("/v1/admin/alerts/telegram", headers=admin, json={"bot_token": token, "chat_id": "-1001"})
    texts = [client.get(p, headers=admin).text for p in (
        "/v1/admin/ai/providers", "/v1/admin/alerts/telegram", "/v1/control/audit?limit=100",
        "/v1/monitoring/status")] + [saved.text]
    assert all(key not in t and token not in t for t in texts)
    import app.store as store
    with store.connection() as c:
        raw = b"".join(bytes(v) if isinstance(v, (bytes, bytearray)) else str(v).encode()
                       for r in c.execute("SELECT * FROM ai_providers UNION ALL SELECT id,chat_id,token_ciphertext,token_nonce,cursor,updated_by,updated_at,NULL,NULL,NULL FROM alert_channel") for v in r)
    assert key.encode() not in raw and token.encode() not in raw


def test_user_management_changes_end_sessions_and_login_works(client):
    admin = headers("ADMIN", "root-admin")
    assert client.put("/v1/admin/users/trader1", headers=admin, json={
        "role": "OPERATOR", "password": "correct-horse-battery"}).status_code == 200
    login = client.post("/v1/auth/token", data={"username": "trader1", "password": "correct-horse-battery"})
    assert login.status_code == 200
    token = {"Authorization": "Bearer " + login.json()["access_token"]}
    assert client.get("/v1/auth/me", headers=token).json()["role"] == "OPERATOR"
    assert client.get("/v1/admin/users", headers=token).status_code == 403
    client.put("/v1/admin/users/trader1", headers=admin, json={"role": "OPERATOR", "enabled": False})
    assert client.get("/v1/auth/me", headers=token).status_code == 401
    assert client.post("/v1/auth/token", data={"username": "trader1", "password": "correct-horse-battery"}).status_code == 401
    assert client.put("/v1/admin/users/root-admin", headers=admin, json={"role": "VIEWER"}).status_code == 422


def test_ai_analysis_is_advisory_and_needs_a_provider(client):
    response = client.post("/v1/ai/analyze", headers=headers("OPERATOR"),
                           json={"symbol": "BTCUSDT", "timeframe": "1h", "context": "x"})
    assert response.status_code == 422 and response.json()["detail"] == "no_enabled_provider"
    assert client.post("/v1/ai/analyze", headers=headers("VIEWER"),
                       json={"symbol": "BTCUSDT", "timeframe": "1h", "context": "x"}).status_code == 403


def test_backup_restore_preserves_state_and_rejects_tampering(client, tmp_path, monkeypatch):
    from app import backup
    key = tmp_path / "backup.key"
    import base64, os
    key.write_text(base64.b64encode(os.urandom(32)).decode()); key.chmod(0o600)
    monkeypatch.setenv("M1_BACKUP_KEY_FILE", str(key))
    monkeypatch.setenv("M1_BACKUP_DIR", str(tmp_path / "backups"))
    client.put("/v1/control/kill-switch", headers=headers("ADMIN"), json={"enabled": True})
    path = backup.create_backup()
    client.put("/v1/control/kill-switch", headers=headers("ADMIN"), json={"enabled": False})
    backup.restore_backup(path, force=True)
    assert client.get("/v1/control/kill-switch", headers=headers("VIEWER")).json()["enabled"] is True
    data = bytearray(path.read_bytes()); data[-5] ^= 1; path.write_bytes(bytes(data))
    with pytest.raises(Exception):
        backup.restore_backup(path, force=True)


def test_security_headers_and_oversized_bodies(client):
    r = client.get("/health")
    assert r.headers.get("x-content-type-options") == "nosniff"
    big = client.post("/v1/auth/token", content=b"x" * 200_000,
                      headers={"content-type": "application/x-www-form-urlencoded"})
    assert big.status_code in (400, 413, 422)
