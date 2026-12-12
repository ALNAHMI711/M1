import pytest

from app import store
from app.order_idempotency import order_request_fingerprint
from app.testnet_risk import (
    RiskDataError, evaluate_testnet_order, get_risk_limits, set_risk_limits,
)
from risk_fixtures import WIDE_LIMITS, configure_risk_limits


@pytest.fixture(autouse=True)
def database(monkeypatch, tmp_path):
    monkeypatch.setenv("M1_DB_PATH", str(tmp_path / "m1.sqlite3"))


class Market:
    def __init__(self, bid="99.9", ask="100", error=None):
        self.bid, self.ask, self.error = bid, ask, error

    def book_ticker(self, *, symbol):
        if self.error:
            raise self.error
        return {"symbol": symbol, "bidPrice": self.bid, "askPrice": self.ask}


def decide(market=None, **changes):
    order = {
        "client_order_id": "new", "symbol": "BTCUSDT", "quantity": "0.1",
        "price": "100", "stop_loss": "90", "take_profit": "120",
        "score": 92, "max_notional": "20", **changes,
    }
    return evaluate_testnet_order(market or Market(), **order)


def add_order(client_order_id, symbol="BTCUSDT"):
    payload = {
        "client_order_id": client_order_id, "signal_id": client_order_id,
        "symbol": symbol, "side": "BUY", "mode": "TESTNET", "market": "SPOT",
        "quantity": "0.1", "price": "100", "order_type": "LIMIT",
        "time_in_force": "GTC", "signal": {"stop_loss": 90},
    }
    store.reserve_spot_testnet_order_intent(
        client_order_id=client_order_id, signal_id=client_order_id, symbol=symbol,
        side="BUY", quantity="0.1", price="100",
        request_fingerprint=order_request_fingerprint(payload), request_payload=payload,
    )


def fill_order(client_order_id, price="100", trade_id=1):
    from app.testnet_positions import sync_fills

    store.claim_spot_testnet_order_submission(
        client_order_id, request_fingerprint=store.get_execution_order(client_order_id)["request_fingerprint"])
    order = store.get_execution_order(client_order_id)
    store.apply_order_state(client_order_id, status="FILLED", market="SPOT", order_id=str(trade_id),
                            executed_quantity=order["quantity"], snapshot=order)

    class Trades:
        def my_trades(self, *, symbol, order_id):
            return [{"symbol": symbol, "orderId": order_id, "id": trade_id, "isBuyer": True,
                     "price": price, "qty": order["quantity"], "commission": "0",
                     "commissionAsset": "USDT", "time": 1}]

    assert sync_fills(Trades())["unsynchronised"] == 0


def test_executed_order_without_fills_blocks_new_buys():
    configure_risk_limits()
    add_order("held")
    order = store.get_execution_order("held")
    store.apply_order_state("held", status="PARTIALLY_FILLED", market="SPOT",
                            executed_quantity="0.05", snapshot=order)
    assert decide().reasons == ("fills_not_synchronized",)


def test_daily_loss_stays_latched_and_every_decision_is_recorded():
    from app.testnet_risk import recent_risk_ledger
    configure_risk_limits(max_daily_loss_pct="0.5")
    add_order("held")
    fill_order("held")
    assert "daily_loss_limit" in decide(Market(bid="40", ask="40.01"), price="40",
                                        stop_loss="36", take_profit="48").reasons
    # The price recovers, but today's limit was already reached.
    assert decide().reasons == ("daily_loss_latched",)
    entries = recent_risk_ledger()
    assert len(entries) == 2 and not any(e["allowed"] for e in entries)


def test_no_limits_means_no_trade():
    assert get_risk_limits() is None
    assert decide().reasons == ("risk_limits_not_configured",)


def test_order_inside_every_limit_is_allowed():
    configure_risk_limits()
    assert decide().allowed


@pytest.mark.parametrize("market,reason", [
    (Market(error=TimeoutError()), "market_quote_unavailable"),
    (Market(bid="0"), "market_quote_invalid"),
    (Market(bid="101", ask="100"), "market_quote_invalid"),
    (Market(bid="99", ask="100"), "spread_above_limit"),
    (Market(bid="99.4", ask="99.5"), "slippage_above_limit"),
])
def test_market_data_problems_refuse(market, reason):
    configure_risk_limits()
    assert reason in decide(market).reasons


@pytest.mark.parametrize("limit,value,reason", [
    ("max_risk_per_trade_pct", "0.05", "position_size_above_risk_budget"),
    ("max_open_risk_pct", "0.05", "open_risk_limit"),
    ("max_asset_exposure_pct", "0.5", "asset_exposure_limit"),
    ("max_market_exposure_pct", "0.5", "market_exposure_limit"),
])
def test_each_capital_limit_is_enforced(limit, value, reason):
    configure_risk_limits(**{limit: value})
    assert reason in decide().reasons


def test_existing_orders_count_towards_positions_and_exposure():
    configure_risk_limits(max_open_positions=1, max_market_exposure_pct="1.5")
    add_order("held", symbol="ETHUSDT")
    reasons = decide().reasons
    assert "open_positions_limit" in reasons and "market_exposure_limit" in reasons


def test_unrealised_loss_of_held_orders_stops_new_orders():
    configure_risk_limits(max_daily_loss_pct="0.5")
    add_order("held")
    fill_order("held")
    # 0.1 bought at 100, now bid 40: loss 6 of 1000 capital = 0.6%.
    assert "daily_loss_limit" in decide(Market(bid="40", ask="40.01"), price="40",
                                        stop_loss="36", take_profit="48").reasons


def test_new_intent_does_not_count_itself():
    configure_risk_limits(max_open_positions=1)
    add_order("new")
    assert decide().allowed


def test_low_score_and_kill_switch_refuse():
    from app.operations import set_kill_switch
    configure_risk_limits()
    set_kill_switch(True, "test")
    reasons = decide(score=84).reasons
    assert "kill_switch" in reasons and "score_below_threshold" in reasons


@pytest.mark.parametrize("change", [
    {"capital_limit": "0"}, {"max_daily_loss_pct": "101"},
    {"max_open_risk_pct": "NaN"}, {"max_open_positions": True},
])
def test_invalid_limits_are_not_stored(change):
    with pytest.raises(RiskDataError):
        set_risk_limits({**WIDE_LIMITS, **change}, actor="test")
    assert get_risk_limits() is None


def test_changing_limits_requires_new_activation():
    from app.testnet_settings import apply_migrations
    apply_migrations()
    with store.connection() as c:
        c.execute("UPDATE app_settings SET enabled=1,manual_approval=1 WHERE id=1")
    configure_risk_limits()
    with store.connection() as c:
        row = c.execute("SELECT enabled,manual_approval FROM app_settings").fetchone()
    assert tuple(row) == (0, 0)


@pytest.mark.parametrize("score,allowed", [(92.0, True), (85.0, True), (84.9, False), (float("nan"), False)])
def test_float_scores_from_signals(score, allowed):
    configure_risk_limits()
    assert decide(score=score).allowed is allowed
