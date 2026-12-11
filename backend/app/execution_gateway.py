"""The only entry point that may create an order.

PAPER   simulated fills in the local ledger; never touches an exchange.
TESTNET Binance Spot Testnet, after admin activation, exchange checks and the
        risk engine.
LIVE    no code path exists. Any other mode is refused.

HTTP routes and workers call this module; nothing else may call the paper or
Testnet submission functions (enforced by tests/test_gateway_boundary.py).
"""
from __future__ import annotations

import os
from decimal import Decimal
from typing import Any, Callable

from .binance_spot import BinanceAPIError, BinanceSpotConfig
from .order_idempotency import order_request_fingerprint
from .paper import PaperError, PaperOrder, submit_paper_order
from .spot_filters import SpotFilterError
from .store import (
    get_execution_order,
    order_acceptance,
    pending_execution_orders,
    record_execution_audit,
    reject_unsent_spot_testnet_order,
    reserve_spot_testnet_order_intent,
)
from .testnet_positions import PositionDataError, sellable_quantity, sync_fills
from .testnet_settings import get_settings, load_credentials_for_testnet
from .trade_plan import active_plans
from .testnet_submission import SpotTestnetSubmissionError, submit_reserved_spot_testnet_order


class GatewayError(Exception):
    def __init__(self, status_code: int, detail: Any):
        super().__init__(str(detail))
        self.status_code, self.detail = status_code, detail


def submit_paper(username: str, order: PaperOrder) -> dict:
    # An exit plan is sized on the position it protects, so it must not grow.
    if order.side == "BUY" and active_plans(mode="PAPER", owner=username, symbol=order.symbol):
        raise PaperError("symbol_has_active_trade_plan", 409)
    return submit_paper_order(username, order)


def has_open_testnet_buy(symbol: str) -> bool:
    return any(
        o["symbol"] == symbol and o["side"] == "BUY"
        for o in pending_execution_orders(mode="TESTNET", market="SPOT", include_unknown=True)
    )


def _duplicate_order_response(order: dict) -> dict:
    return {
        "accepted": order_acceptance(order["status"]), "submitted": False,
        "mode": "TESTNET", "market": "SPOT", "status": order["status"],
        "reason": "duplicate_intent_not_resubmitted", "live_enabled": False,
    }


def close_testnet_position(
    *, client_order_id: str, symbol: str, quantity: str, price: str,
    actor: str, reason: str, client_factory: Callable, time_in_force: str = "GTC",
) -> dict:
    """Reduce-only LIMIT sell of a recorded Testnet position (full or partial)."""
    _require_testnet_enabled()
    payload = {
        "client_order_id": client_order_id, "signal_id": f"exit:{client_order_id}",
        "symbol": symbol, "side": "SELL", "mode": "TESTNET", "market": "SPOT",
        "order_type": "LIMIT", "quantity": quantity, "price": price,
        "time_in_force": time_in_force, "reduce_only": True,
    }
    fingerprint = order_request_fingerprint(payload)
    existing = get_execution_order(client_order_id)
    if existing is not None:
        if existing["request_fingerprint"] != fingerprint:
            raise GatewayError(409, "client_order_id_conflict")
        return _duplicate_order_response(existing)
    client = _testnet_client(client_factory)
    sync_fills(client)
    try:
        available = sellable_quantity(symbol)
    except PositionDataError as exc:
        raise GatewayError(409, str(exc)) from exc
    if Decimal(quantity) > available:
        raise GatewayError(422, "testnet_exit_exceeds_position")
    created, order = reserve_spot_testnet_order_intent(
        client_order_id=client_order_id, signal_id=payload["signal_id"], symbol=symbol,
        side="SELL", quantity=quantity, price=price,
        request_fingerprint=fingerprint, request_payload=payload,
    )
    if not created:
        return _duplicate_order_response(order)
    record_execution_audit(
        client_order_id=client_order_id, signal_id=payload["signal_id"],
        event="GATEWAY_AUTHORIZATION", status="GRANTED", detail=f"actor:{actor};exit:{reason}"[:200],
    )
    try:
        result = submit_reserved_spot_testnet_order(client, client_order_id)
    except SpotTestnetSubmissionError as exc:
        reject_unsent_spot_testnet_order(client_order_id, reason=str(exc))
        raise GatewayError(409, str(exc)) from exc
    sync_fills(client)
    return {"accepted": order_acceptance(result["status"]), **result, "mode": "TESTNET",
            "market": "SPOT", "side": "SELL", "live_enabled": False}


def testnet_client(client_factory: Callable) -> Any:
    """A client bound to the Testnet host with the stored credentials."""
    return _testnet_client(client_factory)


def _require_testnet_enabled() -> dict:
    if os.getenv("M1_TESTNET_ORDER_SUBMISSION_ENABLED", "false").lower() != "true":
        raise GatewayError(503, "testnet_order_submission_disabled")
    settings = get_settings()
    if not settings["enabled"] or not settings["manual_approval"] or not settings["credentials_test_passed"]:
        raise GatewayError(503, "testnet_admin_settings_disabled")
    return settings


def stored_testnet_config() -> BinanceSpotConfig:
    """The only source of Binance credentials: the encrypted admin-page store."""
    try:
        api_key, api_secret = load_credentials_for_testnet()
    except RuntimeError:
        raise GatewayError(503, "testnet_credentials_not_configured") from None
    if not api_key or not api_secret:
        raise GatewayError(503, "testnet_credentials_not_configured")
    return BinanceSpotConfig(api_key=api_key, api_secret=api_secret, base_url="https://testnet.binance.vision")


def _testnet_client(client_factory: Callable) -> Any:
    return client_factory(stored_testnet_config())


def submit_testnet_order(
    request: Any, *, actor: str, risk_check: Callable, client_factory: Callable,
) -> dict:
    """Authorise and send one idempotently reserved Spot Testnet order."""
    if os.getenv("M1_TESTNET_ORDER_SUBMISSION_ENABLED", "false").lower() != "true":
        raise GatewayError(status_code=503, detail="testnet_order_submission_disabled")
    # Encrypted admin settings are authoritative; owner review is required
    # before activation. Environment flags alone can never enable order placement.
    from .testnet_settings import get_settings, load_credentials_for_testnet
    admin_settings = get_settings()
    if not admin_settings["enabled"] or not admin_settings["manual_approval"] or not admin_settings["credentials_test_passed"]:
        raise GatewayError(status_code=503, detail="testnet_admin_settings_disabled")
    if request.signal.mode != "TESTNET":
        raise GatewayError(status_code=400, detail="testnet_mode_required")
    if request.signal.side != "LONG" or request.order_type != "LIMIT":
        raise GatewayError(status_code=422, detail="only_limit_buy_testnet_orders_are_enabled")
    if not request.client_order_id:
        raise GatewayError(status_code=422, detail="client_order_id_required")
    payload = {
        "client_order_id": request.client_order_id,
        "signal_id": request.signal.signal_id,
        "symbol": request.signal.symbol,
        "side": "BUY",
        "mode": "TESTNET",
        "market": "SPOT",
        "order_type": request.order_type,
        "quantity": request.quantity,
        "price": request.price,
        "time_in_force": request.time_in_force,
        "signal": request.signal.model_dump(mode="json"),
    }
    fingerprint = order_request_fingerprint(payload)
    existing = get_execution_order(request.client_order_id)
    if existing is not None:
        if existing["request_fingerprint"] != fingerprint:
            raise GatewayError(status_code=409, detail="client_order_id_conflict")
        return _duplicate_order_response(existing)
    if active_plans(mode="TESTNET", symbol=request.signal.symbol):
        raise GatewayError(409, "symbol_has_active_trade_plan")
    accepted, reasons = risk_check(request.signal)
    if not accepted:
        raise GatewayError(status_code=422, detail={"accepted": False, "reasons": reasons})
    allowlist = set(admin_settings["allowed_symbols"])
    try:
        maximum_notional = Decimal(admin_settings["max_order_notional"])
        daily_limit = Decimal(admin_settings["max_daily_notional"])
        order_notional = Decimal(request.quantity) * Decimal(str(request.price))
    except Exception as exc:
        raise GatewayError(status_code=503, detail="testnet_order_limits_invalid") from exc
    if request.signal.symbol not in allowlist:
        raise GatewayError(status_code=422, detail="testnet_symbol_not_allowlisted")
    if not maximum_notional.is_finite() or maximum_notional <= 0 or order_notional > maximum_notional:
        raise GatewayError(status_code=422, detail="testnet_order_notional_limit")
    side = "BUY"
    try:
        stored_api_key, stored_api_secret = load_credentials_for_testnet()
    except RuntimeError:
        raise GatewayError(status_code=503, detail="testnet_credentials_not_configured") from None
    config = BinanceSpotConfig(api_key=stored_api_key, api_secret=stored_api_secret, base_url="https://testnet.binance.vision")
    if not config.api_key or not config.api_secret:
        raise GatewayError(status_code=503, detail="testnet_credentials_not_configured")
    client = client_factory(config)
    try:
        report = client.order_submission_preflight(
            symbol=request.signal.symbol, side=side, order_type=request.order_type,
            quantity=request.quantity, price=request.price,
            time_in_force=request.time_in_force,
        )
    except SpotFilterError as exc:
        raise GatewayError(status_code=422, detail=str(exc)) from exc
    except BinanceAPIError as exc:
        raise GatewayError(status_code=502, detail="testnet_metadata_unavailable") from exc
    if report.get("deferred_checks") or report.get("account_and_asset_filters_verified") is not True:
        raise GatewayError(status_code=409, detail="testnet_exchange_validation_incomplete")
    from .testnet_settings import release_daily_notional, reserve_daily_notional
    try:
        daily_reserved = reserve_daily_notional(
            client_order_id=request.client_order_id, notional=order_notional, daily_limit=daily_limit,
        )
    except ValueError:
        raise GatewayError(status_code=503, detail="testnet_order_limits_invalid") from None
    if not daily_reserved:
        raise GatewayError(status_code=422, detail="testnet_daily_notional_limit")

    try:
        created, order = reserve_spot_testnet_order_intent(
            client_order_id=request.client_order_id,
            signal_id=request.signal.signal_id,
            symbol=request.signal.symbol,
            side=side,
            quantity=request.quantity,
            price=request.price,
            request_fingerprint=fingerprint,
            request_payload=payload,
        )
    except ValueError as exc:
        if str(exc) == "signal_already_has_order":
            release_daily_notional(client_order_id=request.client_order_id)
            raise GatewayError(status_code=409, detail="signal_already_has_order") from exc
        raise GatewayError(status_code=409, detail="client_order_id_conflict") from exc
    if not created:
        return _duplicate_order_response(order)
    record_execution_audit(
        client_order_id=request.client_order_id, signal_id=request.signal.signal_id,
        event="GATEWAY_AUTHORIZATION", status="GRANTED", detail=f"actor:{actor}",
    )
    try:
        result = submit_reserved_spot_testnet_order(client, request.client_order_id)
    except SpotTestnetSubmissionError as exc:
        if reject_unsent_spot_testnet_order(request.client_order_id, reason=str(exc)):
            release_daily_notional(client_order_id=request.client_order_id)
        raise GatewayError(status_code=409, detail=str(exc)) from exc
    return {
        "accepted": order_acceptance(result["status"]), **result, "mode": "TESTNET", "market": "SPOT",
        "live_enabled": False, "production_readiness": False,
        "user": actor,
    }
