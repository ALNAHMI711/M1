from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import app.main as main
import app.testnet_settings as testnet_settings

USER = SimpleNamespace(username="admin")


def test_recover_without_stored_credentials_leaves_orders_untouched(monkeypatch):
    def missing():
        raise RuntimeError("testnet_credentials_not_configured")

    def must_not_run(*args, **kwargs):
        raise AssertionError("recovery must not run without credentials")

    monkeypatch.setattr(testnet_settings, "load_credentials_for_testnet", missing)
    monkeypatch.setattr(main, "recover_spot_orders", must_not_run)
    with pytest.raises(HTTPException) as error:
        main.binance_spot_recover(user=USER)
    assert error.value.status_code == 503


def test_recover_uses_stored_testnet_credentials(monkeypatch):
    seen = {}

    def fake_recover(client, *, include_quarantined=False):
        seen["config"] = client.config
        return {"checked": 0, "updated": 0, "unknown": 0}

    monkeypatch.setenv("BINANCE_API_KEY", "env-key")
    monkeypatch.setattr(
        testnet_settings, "load_credentials_for_testnet", lambda: ("stored-key", "stored-secret")
    )
    monkeypatch.setattr(main, "recover_spot_orders", fake_recover)
    main.binance_spot_recover(user=USER)
    assert seen["config"].api_key == "stored-key"
    assert seen["config"].base_url == "https://testnet.binance.vision"
