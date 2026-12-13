import pytest

from app import store
from app.order_idempotency import order_request_fingerprint


def reserve(client_order_id, signal_id="signal-life-1"):
    payload = {
        "client_order_id": client_order_id, "signal_id": signal_id,
        "symbol": "BTCUSDT", "side": "BUY", "mode": "TESTNET",
        "market": "SPOT", "quantity": "0.1", "price": "100",
        "order_type": "LIMIT", "time_in_force": "GTC", "signal": {"signal_id": signal_id},
    }
    return store.reserve_spot_testnet_order_intent(
        client_order_id=client_order_id, signal_id=signal_id, symbol="BTCUSDT",
        side="BUY", quantity="0.1", price="100",
        request_fingerprint=order_request_fingerprint(payload), request_payload=payload,
    )


@pytest.fixture(autouse=True)
def database(monkeypatch, tmp_path):
    monkeypatch.setenv("M1_DB_PATH", str(tmp_path / "m1.sqlite3"))


def test_same_signal_cannot_create_a_second_order():
    reserve("first")
    with pytest.raises(ValueError, match="signal_already_has_order"):
        reserve("second")
    assert store.get_execution_order("second") is None


def test_retry_of_same_intent_is_not_a_new_order():
    assert reserve("first")[0] is True
    assert reserve("first")[0] is False


def test_unsent_order_is_rejected_and_signal_is_released():
    reserve("first")
    assert store.reject_unsent_spot_testnet_order("first", reason="preflight") is True
    assert store.get_execution_order("first")["status"] == "REJECTED"
    assert reserve("second")[0] is True


def test_order_that_may_have_been_sent_is_never_marked_unsent():
    order = reserve("first")[1]
    assert store.claim_spot_testnet_order_submission(
        "first", request_fingerprint=order["request_fingerprint"]
    )
    assert store.reject_unsent_spot_testnet_order("first", reason="late") is False
    assert store.get_execution_order("first")["status"] == "SENDING"


@pytest.mark.parametrize("status,expected", [
    ("NEW", True), ("FILLED", True), ("REJECTED", False),
    ("UNKNOWN", None), ("SENDING", None), ("SUBMITTING", None),
])
def test_acceptance_is_never_claimed_for_uncertain_states(status, expected):
    assert store.order_acceptance(status) is expected


def test_released_allocation_can_be_used_again():
    from decimal import Decimal
    from app.testnet_settings import release_daily_notional, reserve_daily_notional

    args = {"notional": Decimal("10"), "daily_limit": Decimal("10")}
    assert reserve_daily_notional(client_order_id="a", **args)
    assert not reserve_daily_notional(client_order_id="b", **args)
    release_daily_notional(client_order_id="a")
    assert reserve_daily_notional(client_order_id="b", **args)


@pytest.mark.parametrize("final_status", ["FILLED", "CANCELED", "EXPIRED"])
def test_signal_stays_used_after_the_order_finishes(final_status):
    reserve("first")
    with store.connection() as conn:
        conn.execute("UPDATE execution_orders SET status=? WHERE client_order_id='first'", (final_status,))
    with pytest.raises(ValueError, match="signal_already_has_order"):
        reserve("second")
    assert store.get_execution_order("second") is None
    assert reserve("second", signal_id="signal-life-2")[0] is True  # a new signal is a new decision


def test_only_a_rejected_order_releases_its_signal():
    reserve("first")
    with store.connection() as conn:
        conn.execute("UPDATE execution_orders SET status='REJECTED' WHERE client_order_id='first'")
    assert reserve("second")[0] is True
    with pytest.raises(ValueError, match="signal_already_has_order"):
        reserve("third")
