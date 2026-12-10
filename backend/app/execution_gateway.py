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
from .paper import PaperOrder, submit_paper_order
from .spot_filters import SpotFilterError
from .store import (
    get_execution_order,
    order_acceptance,
    record_execution_audit,
    reject_unsent_spot_testnet_order,
    reserve_spot_testnet_order_intent,
)
from .testnet_submission import SpotTestnetSubmissionError, submit_reserved_spot_testnet_order


class GatewayError(Exception):
    def __init__(self, status_code: int, detail: Any):
        super().__init__(str(detail))
        self.status_code, self.detail = status_code, detail


def submit_paper(username: str, order: PaperOrder) -> dict:
    return submit_paper_order(username, order)


def _duplicate_order_response(order: dict) -> dict:
    return {
        "accepted": order_acceptance(order["status"]), "submitted": False,
        "mode": "TESTNET", "market": "SPOT", "status": order["status"],
        "reason": "duplicate_intent_not_resubmitted", "live_enabled": False,
    }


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
