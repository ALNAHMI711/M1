"""The kill switch stops new risk (BUY) and never stops reducing it (SELL), in PAPER and Testnet."""
import pytest

from app.binance_spot import BinanceAPIError, BinanceSpotClient, BinanceSpotConfig
from app.operations import set_kill_switch
from app.paper import PaperError, PaperOrder, paper_account, submit_paper_order
from test_testnet_positions import close, exchange, filled_order  # noqa: F401  (fixtures and helpers)


def paper(side, identifier, price):
    return PaperOrder(client_order_id=identifier, symbol="BTCUSDT", side=side, quantity="1", price=price,
                      score=90, **({"stop_loss": "90", "take_profit": "125"} if side == "BUY" else {}))


def test_paper_buy_is_blocked_and_sell_is_allowed():
    assert submit_paper_order("alice", paper("BUY", "ks-paper-buy-1", "100"))["accepted"]
    set_kill_switch(True, "test")
    with pytest.raises(PaperError, match="kill_switch") as blocked:
        submit_paper_order("alice", paper("BUY", "ks-paper-buy-2", "100"))
    assert blocked.value.status_code == 423
    assert submit_paper_order("alice", paper("SELL", "ks-paper-sell-1", "110"))["accepted"]
    assert paper_account("alice")["positions"] == []


def test_paper_sell_without_a_position_is_still_refused_under_kill_switch():
    set_kill_switch(True, "test")
    with pytest.raises(PaperError):
        submit_paper_order("alice", paper("SELL", "ks-paper-sell-2", "110"))


def test_testnet_buy_is_blocked_before_any_network_call(monkeypatch):
    monkeypatch.setenv("M1_TESTNET_ORDER_SUBMISSION_ENABLED", "true")
    set_kill_switch(True, "test")
    client = BinanceSpotClient(BinanceSpotConfig("k", "s", base_url="https://testnet.binance.vision"),
                               opener=lambda *a, **k: pytest.fail("network reached"))
    with pytest.raises(BinanceAPIError, match="kill_switch"):
        client.submit_testnet_order(symbol="BTCUSDT", side="BUY", order_type="LIMIT", quantity="0.001",
                                    price="100", time_in_force="GTC", client_order_id="ks-testnet-buy-001")


def test_testnet_exit_is_allowed_and_cannot_exceed_the_position(exchange):  # noqa: F811
    from app import execution_gateway
    filled_order(exchange, "ks-buy-0001", "BUY", "0.2", "100", 1)
    set_kill_switch(True, "test")
    assert close(exchange, "ks-close-0001", "0.1")["submitted"] is True
    assert len(exchange.sent) == 1
    with pytest.raises(execution_gateway.GatewayError):
        close(exchange, "ks-close-0002", "5")
    assert len(exchange.sent) == 1


def test_testnet_exit_still_needs_admin_activation(exchange, monkeypatch):  # noqa: F811
    from app import execution_gateway
    filled_order(exchange, "ks-buy-0002", "BUY", "0.2", "100", 1)
    set_kill_switch(True, "test")
    monkeypatch.setenv("M1_TESTNET_ORDER_SUBMISSION_ENABLED", "false")
    with pytest.raises(execution_gateway.GatewayError):
        close(exchange, "ks-close-0003", "0.1")
    assert exchange.sent == []
