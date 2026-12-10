"""Fee-correct positions and reduce-only exits against a fake exchange."""
from decimal import Decimal

import pytest

from app import execution_gateway, store
from app.order_idempotency import order_request_fingerprint
from app.testnet_positions import (
    PositionDataError, positions, sellable_quantity, sync_fills, unsynchronised_orders,
)
from app.testnet_settings import apply_migrations, save_credentials
from risk_fixtures import configure_risk_limits


class Exchange:
    execution_mode = "TESTNET"

    def __init__(self):
        self.trades, self.sent, self.fill_ratio = {}, [], Decimal(1)

    def __call__(self, config):  # used as the gateway's client factory
        assert config.base_url == "https://testnet.binance.vision"
        return self

    def my_trades(self, *, symbol, order_id):
        return self.trades.get(order_id, [])

    def book_ticker(self, *, symbol):
        return {"symbol": symbol, "bidPrice": "99.9", "askPrice": "100"}

    def order_submission_preflight(self, **kwargs):
        return {"deferred_checks": [], "account_and_asset_filters_verified": True}

    def submit_testnet_order(self, *, symbol, side, quantity, price, client_order_id, **_):
        self.sent.append((side, quantity, price))
        order_id = len(self.sent) + 100
        filled = Decimal(quantity) * self.fill_ratio
        self.add_trade(order_id, symbol, side, str(filled), price)
        status = "FILLED" if filled == Decimal(quantity) else "PARTIALLY_FILLED"
        return {"status": status, "orderId": order_id, "executedQty": str(filled),
                "symbol": symbol, "clientOrderId": client_order_id, "price": price}

    def add_trade(self, order_id, symbol, side, qty, price, commission="0", asset="USDT"):
        self.trades.setdefault(order_id, []).append({
            "symbol": symbol, "orderId": order_id, "id": order_id * 10 + len(self.trades.get(order_id, [])),
            "isBuyer": side == "BUY", "price": price, "qty": qty, "commission": commission,
            "commissionAsset": asset, "time": 1_700_000_000_000 + order_id,
        })


def filled_order(exchange, client_order_id, side, qty, price, order_id, commission="0", asset="USDT"):
    payload = {
        "client_order_id": client_order_id, "signal_id": client_order_id, "symbol": "BTCUSDT",
        "side": side, "mode": "TESTNET", "market": "SPOT", "quantity": qty, "price": price,
        "order_type": "LIMIT", "time_in_force": "GTC", "signal": {"stop_loss": 90},
    }
    _, order = store.reserve_spot_testnet_order_intent(
        client_order_id=client_order_id, signal_id=client_order_id, symbol="BTCUSDT", side=side,
        quantity=qty, price=price, request_fingerprint=order_request_fingerprint(payload),
        request_payload=payload)
    store.apply_order_state(client_order_id, status="FILLED", market="SPOT", order_id=str(order_id),
                            executed_quantity=qty, snapshot=order)
    exchange.add_trade(order_id, "BTCUSDT", side, qty, price, commission, asset)


@pytest.fixture()
def exchange(monkeypatch):
    monkeypatch.setenv("M1_TESTNET_ORDER_SUBMISSION_ENABLED", "true")
    apply_migrations()
    save_credentials(api_key="synthetic-key", api_secret="synthetic-secret", actor="test")
    configure_risk_limits()
    with store.connection() as c:
        c.execute("UPDATE app_settings SET enabled=1,manual_approval=1,credentials_test_passed=1,"
                  "allowed_symbols_json='[\"BTCUSDT\"]',max_order_notional='20',max_daily_notional='100'")
    return Exchange()


def close(exchange, client_order_id, quantity, price="110"):
    return execution_gateway.close_testnet_position(
        client_order_id=client_order_id, symbol="BTCUSDT", quantity=quantity, price=price,
        actor="admin", reason="manual", client_factory=exchange)


def test_realised_pnl_includes_fees_on_both_sides(exchange):
    filled_order(exchange, "buy-0001", "BUY", "1", "100", 1, commission="0.1")
    filled_order(exchange, "sell-0001", "SELL", "0.5", "120", 2, commission="0.06")
    sync_fills(exchange)
    p = positions()["BTCUSDT"]
    assert p["quantity"] == Decimal("0.5")
    assert p["cost"] == Decimal("50.05")
    assert p["realized"] == Decimal("9.89")  # 60 - 0.06 - 50.05
    assert p["fees"] == Decimal("0.16")


def test_commission_paid_in_base_reduces_the_position(exchange):
    filled_order(exchange, "buy-0001", "BUY", "1", "100", 1, commission="0.001", asset="BTC")
    sync_fills(exchange)
    p = positions()["BTCUSDT"]
    assert (p["quantity"], p["cost"], p["fees"]) == (Decimal("0.999"), Decimal("100"), Decimal("0.100"))


def test_sync_is_idempotent_and_rejects_foreign_trades(exchange):
    filled_order(exchange, "buy-0001", "BUY", "1", "100", 1)
    assert sync_fills(exchange)["stored"] == 1
    assert sync_fills(exchange)["stored"] == 0
    filled_order(exchange, "buy-0002", "BUY", "1", "100", 2)
    exchange.trades[2][0]["isBuyer"] = False
    assert sync_fills(exchange)["failed"] == 1
    with pytest.raises(PositionDataError, match="fills_not_synchronized"):
        sellable_quantity("BTCUSDT")


def test_partial_then_full_close(exchange):
    filled_order(exchange, "buy-0001", "BUY", "0.2", "100", 1)
    assert close(exchange, "close-0001", "0.1")["status"] == "FILLED"
    assert positions()["BTCUSDT"]["quantity"] == Decimal("0.1")
    assert close(exchange, "close-0002", "0.1")["status"] == "FILLED"
    p = positions()["BTCUSDT"]
    assert (p["quantity"], p["cost"], p["realized"]) == (0, 0, Decimal("2.0"))
    assert not unsynchronised_orders()


def test_cannot_oversell_even_with_open_exit_orders(exchange):
    filled_order(exchange, "buy-0001", "BUY", "0.2", "100", 1)
    exchange.fill_ratio = Decimal("0.5")
    assert close(exchange, "close-0001", "0.2")["status"] == "PARTIALLY_FILLED"
    with pytest.raises(execution_gateway.GatewayError) as error:
        close(exchange, "close-0002", "0.05")
    assert error.value.detail == "testnet_exit_exceeds_position"
    assert len(exchange.sent) == 1


def test_retry_of_a_close_does_not_sell_twice(exchange):
    filled_order(exchange, "buy-0001", "BUY", "0.2", "100", 1)
    close(exchange, "close-0001", "0.1")
    assert close(exchange, "close-0001", "0.1")["submitted"] is False
    assert len(exchange.sent) == 1


def test_kill_switch_blocks_exits(exchange):
    from app.operations import set_kill_switch
    filled_order(exchange, "buy-0001", "BUY", "0.2", "100", 1)
    set_kill_switch(True, "test")
    with pytest.raises(execution_gateway.GatewayError):
        close(exchange, "close-0001", "0.1")
    assert exchange.sent == []


def test_transport_itself_refuses_a_sell_above_the_position(exchange):
    from app.binance_spot import BinanceAPIError, BinanceSpotClient, BinanceSpotConfig
    client = BinanceSpotClient(BinanceSpotConfig("k", "s", base_url="https://testnet.binance.vision"),
                               opener=lambda *a, **k: pytest.fail("network reached"))
    with pytest.raises(BinanceAPIError, match="reserved_testnet_order_intent_required"):
        client.submit_testnet_order(symbol="BTCUSDT", side="SELL", order_type="LIMIT", quantity="1",
                                    price="100", time_in_force="GTC", client_order_id="forged-001")
