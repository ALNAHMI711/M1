from decimal import Decimal as D

import pytest

from app import execution_gateway, plan_runner
from app.paper import PaperError, PaperOrder
from app.testnet_positions import positions
from app.trade_plan import PlanError, active_plans, build_plan, evaluate, list_plans
from test_testnet_positions import Exchange, exchange, filled_order  # noqa: F401


def seven_targets():
    return [{"price": str(100 + 10 * i), "percent": "14" if i < 7 else "16"} for i in range(1, 8)]


def plan(**changes):
    settings = {"entry": "100", "quantity": "10", "stop_loss": "90",
                "targets": [{"price": "110", "percent": "50"}, {"price": "120", "percent": "50"}]}
    return build_plan(**{**settings, **changes})


def test_stop_loss_sells_everything_and_stays_triggered():
    state, quantity, reason = evaluate(plan(), D("89"), D("10"))
    assert (quantity, reason, state.stopped) == (10, "stop_loss", True)
    assert evaluate(state, D("105"), D("4"))[1] == 4


def test_seven_targets_sell_in_steps_up_to_the_whole_position():
    state, held = plan(targets=seven_targets()), D("10")
    sold = []
    for price in range(110, 180, 10):
        state, quantity, reason = evaluate(state, D(price), held)
        held -= quantity
        sold.append(quantity)
    assert state.reached == 7 and held == 0 and sold == [D("1.4")] * 6 + [D("1.6")]


def test_gap_through_targets_and_partial_fills_are_completed_later():
    state, quantity, reason = evaluate(plan(), D("125"), D("10"))
    assert (quantity, reason) == (10, "take_profit_2")
    # Only 3 were filled: the rest is still wanted at the next price.
    assert evaluate(state, D("121"), D("7"))[1] == 7


def test_breakeven_and_trailing_stop_only_move_up():
    state = plan(breakeven_after=1, trailing_percent="5", trailing_after=1)
    state, quantity, _ = evaluate(state, D("110"), D("10"))
    assert quantity == 5 and state.stop == D("104.5")
    state, _, _ = evaluate(state, D("115"), D("5"))
    assert state.stop == D("109.25")
    state, quantity, reason = evaluate(state, D("109"), D("5"))
    assert (quantity, reason) == (5, "protective_stop")


def test_breakeven_without_trailing():
    state, _, _ = evaluate(plan(breakeven_after=1), D("111"), D("10"))
    assert state.stop == 100


@pytest.mark.parametrize("changes,reason", [
    ({"stop_loss": "100"}, "stop_loss_must_be_below_entry"),
    ({"targets": []}, "one_to_seven_targets_required"),
    ({"targets": [{"price": str(101 + i), "percent": "1"} for i in range(8)]}, "one_to_seven_targets_required"),
    ({"targets": [{"price": "120", "percent": "10"}, {"price": "110", "percent": "10"}]}, "targets_must_rise"),
    ({"targets": [{"price": "110", "percent": "101"}]}, "above_100"),
    ({"trailing_percent": "60"}, "invalid_trailing_percent"),
    ({"breakeven_after": 3}, "invalid_breakeven_target"),
])
def test_invalid_plans_are_refused(changes, reason):
    with pytest.raises(PlanError, match=reason):
        plan(**changes)


def paper_buy(client_order_id="paper-buy-1"):
    return execution_gateway.submit_paper("alice", PaperOrder(
        client_order_id=client_order_id, symbol="BTCUSDT", side="BUY", quantity=D("1"),
        price=D("100"), stop_loss=D("90"), take_profit=D("125")))


def test_paper_plan_takes_partial_profit_then_stops_at_breakeven():
    paper_buy()
    plan_runner.create_plan(mode="PAPER", owner="alice", symbol="BTCUSDT", stop_loss="90",
                            targets=[{"price": "110", "percent": "50"}, {"price": "125", "percent": "50"}],
                            breakeven_after=1)
    with pytest.raises(PaperError, match="symbol_has_active_trade_plan"):
        paper_buy("paper-buy-2")
    first = plan_runner.tick_paper("alice", "BTCUSDT", D("111"))
    assert D(first["sold"]) == D("0.5")
    assert D(plan_runner.tick_paper("alice", "BTCUSDT", D("111"))["sold"]) == 0
    second = plan_runner.tick_paper("alice", "BTCUSDT", D("99"))
    assert second["status"] == "CLOSED" and D(second["sold"]) == D("0.5")
    assert plan_runner.paper_position("alice", "BTCUSDT") is None
    assert list_plans("alice")[0]["status"] == "CLOSED"


class Market(Exchange):
    bid = "100"

    def book_ticker(self, *, symbol):
        return {"symbol": symbol, "bidPrice": self.bid, "askPrice": self.bid}

    def exchange_info(self, symbol):
        return {"symbols": [{"filters": [
            {"filterType": "LOT_SIZE", "stepSize": "0.01", "minQty": "0.01"},
            {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
            {"filterType": "NOTIONAL", "minNotional": "1"},
        ]}]}


@pytest.fixture()
def market(exchange):  # noqa: F811
    venue = Market()
    filled_order(venue, "buy-0001", "BUY", "0.2", "100", 1)
    plan_runner.sync_fills(venue)
    plan_runner.create_plan(mode="TESTNET", owner="admin", symbol="BTCUSDT", stop_loss="90",
                            targets=[{"price": "110", "percent": "50"}, {"price": "120", "percent": "50"}])
    return venue


def test_testnet_plan_exits_through_the_gateway_with_a_marketable_limit(market):
    assert plan_runner.run_testnet_plans(market)[0]["sold"] == "0"
    market.bid = "111"
    assert plan_runner.run_testnet_plans(market)[0]["sold"] == "0.10"
    assert market.sent == [("SELL", "0.10", "110.77")]
    assert plan_runner.run_testnet_plans(market)[0]["sold"] == "0"
    market.bid = "89"
    assert plan_runner.run_testnet_plans(market)[0]["sold"] == "0.10"
    assert positions()["BTCUSDT"]["quantity"] == 0
    assert plan_runner.run_testnet_plans(market)[0]["status"] == "CLOSED"
    assert active_plans(mode="TESTNET") == []


def test_stop_still_executes_while_kill_switch_is_on(market):
    from app.operations import set_kill_switch
    market.bid = "89"
    set_kill_switch(True, "test")
    assert plan_runner.run_testnet_plans(market)[0]["sold"] == "0.20"


def test_blocked_stop_is_recorded_and_retried(market, monkeypatch):
    from app.store import recent_execution_audit
    market.bid = "89"
    monkeypatch.setenv("M1_TESTNET_ORDER_SUBMISSION_ENABLED", "false")
    assert plan_runner.run_testnet_plans(market)[0]["status"] == "ERROR"
    assert market.sent == [] and any(e["event"] == "TRADE_PLAN_ERROR" for e in recent_execution_audit())
    monkeypatch.setenv("M1_TESTNET_ORDER_SUBMISSION_ENABLED", "true")
    market.bid = "105"  # the stop stays triggered after a bounce
    assert plan_runner.run_testnet_plans(market)[0]["sold"] == "0.20"


def test_pending_exit_prevents_a_second_sell(market):
    market.bid, market.fill_ratio = "89", D("0.5")
    plan_runner.run_testnet_plans(market)
    assert plan_runner.run_testnet_plans(market)[0]["reason"] == "exit_order_pending"
    assert len(market.sent) == 1
