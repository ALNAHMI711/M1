import hashlib
import hmac
import os
from decimal import Decimal
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Security, Query
from fastapi.responses import Response
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, Field, ConfigDict, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.middleware.cors import CORSMiddleware

from .auth import Token, authenticate, create_access_token, current_user, revoke
from .binance_spot import BinanceAPIError, BinanceSpotClient, BinanceSpotConfig
from .recovery import recover_spot_orders
from .store import (
    record_signal, recent_execution_audit, record_execution_audit,
)
from .telegram import parse_telegram_signal
from .operations import check_database, kill_switch_active, set_kill_switch
from .http_safety import HTTPSafetyMiddleware
from .paper import PaperOrder, PaperError, paper_account, paper_ledger_csv
from .spot_filters import SpotFilterError
from . import execution_gateway, plan_runner
from .testnet_settings import credentials_status
from .platform_admin import router as platform_admin_router
from .trade_plan import PlanError, finish_plan, list_plans
from .testnet_positions import PositionDataError, positions, sync_fills, unsynchronised_orders
from .testnet_risk import recent_risk_ledger

app = FastAPI(title="ALNAHMI M1 Trading Control Plane", version="0.8.0")
app.add_middleware(HTTPSafetyMiddleware)
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=os.getenv("M1_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver,backend").split(","),
)
cors_origins = [origin.strip() for origin in os.getenv("M1_CORS_ORIGINS", "").split(",") if origin.strip()]
if cors_origins:
    app.add_middleware(
        CORSMiddleware, allow_origins=cors_origins,
        allow_methods=["GET", "POST", "PUT"], allow_headers=["Authorization", "Content-Type"],
    )

WEBHOOK_SECRET = os.getenv("TRADINGVIEW_WEBHOOK_SECRET", "")
MIN_SCORE = 85.0
MIN_RR = 2.0


class Signal(BaseModel):
    symbol: str = Field(pattern=r"^[A-Z0-9._-]{3,20}$")
    side: Literal["LONG", "SHORT"]
    entry: float = Field(gt=0, allow_inf_nan=False)
    stop_loss: float = Field(gt=0, allow_inf_nan=False)
    take_profit: float = Field(gt=0, allow_inf_nan=False)
    score: float = Field(ge=0, le=100, allow_inf_nan=False)
    rr: float = Field(gt=0, allow_inf_nan=False)
    source: Literal["TRADINGVIEW", "TELEGRAM", "STRATEGY", "MANUAL"]
    mode: Literal["DEVELOPMENT", "BACKTEST", "DRY_RUN", "PAPER", "TESTNET", "LIVE"] = "PAPER"
    signal_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")


class BinanceSpotOrderTest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    signal: Signal
    order_type: Literal["MARKET", "LIMIT"] = "MARKET"
    quantity: str = Field(min_length=1, max_length=32, pattern=r"^(?:[1-9]\d*(?:\.\d+)?|0\.\d*[1-9]\d*)$")
    price: str | None = Field(default=None, min_length=1, max_length=32, pattern=r"^(?:[1-9]\d*(?:\.\d+)?|0\.\d*[1-9]\d*)$")
    time_in_force: Literal["GTC", "IOC", "FOK"] | None = None
    client_order_id: str | None = Field(default=None, min_length=1, max_length=36, pattern=r"^[A-Za-z0-9._:-]+$")

    @model_validator(mode="after")
    def validate_order_shape(self):
        if self.order_type == "LIMIT" and (self.price is None or self.time_in_force is None):
            raise ValueError("limit_requires_price_and_time_in_force")
        if self.order_type == "MARKET" and (self.price is not None or self.time_in_force is not None):
            raise ValueError("market_disallows_price_and_time_in_force")
        if self.order_type == "LIMIT" and Decimal(self.price) != Decimal(str(self.signal.entry)):
            raise ValueError("limit_price_must_match_signal_entry")
        return self


def calculated_rr(signal: Signal) -> float | None:
    if signal.side == "LONG":
        risk = signal.entry - signal.stop_loss
        reward = signal.take_profit - signal.entry
    else:
        risk = signal.stop_loss - signal.entry
        reward = signal.entry - signal.take_profit
    if risk <= 0 or reward <= 0:
        return None
    return reward / risk


def risk_check(signal: Signal) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if kill_switch_active():
        reasons.append("kill_switch")
    if signal.score < MIN_SCORE:
        reasons.append("score_below_85")
    actual_rr = calculated_rr(signal)
    if actual_rr is None:
        reasons.append("invalid_risk_reward_levels")
    elif actual_rr < MIN_RR:
        reasons.append("rr_below_2")
    elif abs(actual_rr - signal.rr) > 0.05:
        reasons.append("rr_mismatch")
    if signal.side == "LONG" and not (signal.stop_loss < signal.entry < signal.take_profit):
        reasons.append("invalid_long_levels")
    if signal.side == "SHORT" and not (signal.take_profit < signal.entry < signal.stop_loss):
        reasons.append("invalid_short_levels")
    if signal.mode == "LIVE":
        reasons.append("live_execution_not_implemented")
    return not reasons, reasons


def valid_signature(raw: bytes, signature: str | None) -> bool:
    if not WEBHOOK_SECRET or not signature:
        return False
    expected = hmac.new(WEBHOOK_SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


@app.post("/v1/auth/token", response_model=Token)
def login(form: OAuth2PasswordRequestForm = Depends()):
    role = authenticate(form.username, form.password)
    if role is None:
        raise HTTPException(
            status_code=401,
            detail="invalid credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        return Token(access_token=create_access_token(form.username, role))
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="authentication_not_configured") from exc


@app.post("/v1/auth/logout")
def logout(request: Request, user=Depends(current_user)):
    authorization = request.headers.get("Authorization", "")
    token = authorization.partition(" ")[2].strip()
    if token:
        revoke(token)
    return {"ok": True}


@app.get("/v1/auth/me")
def me(user=Depends(current_user)):
    return {"username": user.username, "role": user.role, "scopes": user.scopes}


@app.get("/v1/control/status")
def control_status(user=Security(current_user, scopes=["control:read"])):
    return {"status": "ready", "mode": "paper-first", "live_enabled": False, "user": user.username}


@app.get("/v1/control/audit")
def control_audit(limit: int = 100, user=Security(current_user, scopes=["control:read"])):
    return {"items": recent_execution_audit(limit), "user": user.username}


@app.get("/health")
def health():
    return {"status": "ok", "mode": "paper-first", "live_enabled": False}


@app.get("/ready")
def ready():
    if not check_database():
        raise HTTPException(status_code=503, detail="persistent_store_unavailable")
    from .auth import _secret
    try:
        _secret()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="authentication_not_configured") from exc
    return {"status": "ready", "mode": "paper-first", "live_enabled": False}


class KillSwitchSetting(BaseModel):
    enabled: bool


@app.get("/v1/control/kill-switch")
def read_kill_switch(user=Security(current_user, scopes=["control:read"])):
    return {"enabled": kill_switch_active(), "live_enabled": False}


@app.put("/v1/control/kill-switch")
def update_kill_switch(setting: KillSwitchSetting, user=Security(current_user, scopes=["admin"])):
    set_kill_switch(setting.enabled, user.username)
    return {"enabled": setting.enabled, "live_enabled": False, "liquidation": False}


@app.post("/v1/signals/validate")
def validate_signal(signal: Signal):
    accepted, reasons = risk_check(signal)
    return {"accepted": accepted, "reasons": reasons}


@app.get("/v1/paper/account")
def get_paper_account(user=Security(current_user, scopes=["paper:read"])):
    try:
        return paper_account(user.username)
    except PaperError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.reason) from exc


@app.post("/v1/paper/orders")
def paper_order(order: PaperOrder, user=Security(current_user, scopes=["paper:write"])):
    try:
        return execution_gateway.submit_paper(user.username, order)
    except PaperError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"accepted": False, "reason": exc.reason}) from exc


class PlanTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    price: Decimal = Field(gt=0, allow_inf_nan=False)
    percent: Decimal = Field(gt=0, le=100, allow_inf_nan=False)


class TradePlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["PAPER", "TESTNET"]
    symbol: str = Field(pattern=r"^[A-Z0-9]{2,16}USDT$")
    stop_loss: Decimal = Field(gt=0, allow_inf_nan=False)
    targets: list[PlanTarget] = Field(min_length=1, max_length=7)
    breakeven_after: int | None = Field(default=None, ge=1, le=7)
    trailing_percent: Decimal | None = Field(default=None, gt=0, lt=50, allow_inf_nan=False)
    trailing_after: int = Field(default=0, ge=0, le=7)


class PaperTick(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(pattern=r"^[A-Z0-9]{2,16}USDT$")
    price: Decimal = Field(gt=0, max_digits=20, decimal_places=8, allow_inf_nan=False)


def _require_scope_for(mode: str, user) -> None:
    if mode == "TESTNET" and "control:write" not in user.scopes:
        raise HTTPException(status_code=403, detail="insufficient_scope")


@app.post("/v1/trade-plans")
def create_trade_plan(request: TradePlanRequest, user=Security(current_user, scopes=["paper:write"])):
    _require_scope_for(request.mode, user)
    try:
        plan_id = plan_runner.create_plan(
            mode=request.mode, owner=user.username, symbol=request.symbol,
            stop_loss=request.stop_loss, targets=[t.model_dump() for t in request.targets],
            breakeven_after=request.breakeven_after, trailing_percent=request.trailing_percent,
            trailing_after=request.trailing_after)
    except (PlanError, PositionDataError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    record_execution_audit(event="TRADE_PLAN_CREATED", status=request.mode,
                           detail=f"plan:{plan_id};actor:{user.username}")
    return {"plan_id": plan_id, "status": "ACTIVE"}


@app.get("/v1/trade-plans")
def get_trade_plans(user=Security(current_user, scopes=["paper:read"])):
    return {"plans": list_plans(user.username)}


@app.post("/v1/trade-plans/{plan_id}/cancel")
def cancel_trade_plan(plan_id: int, user=Security(current_user, scopes=["paper:write"])):
    plan = next((p for p in list_plans(user.username) if p["id"] == plan_id), None)
    if plan is None:
        raise HTTPException(status_code=404, detail="plan_not_found")
    _require_scope_for(plan["mode"], user)
    if not finish_plan(plan_id, "CANCELLED"):
        raise HTTPException(status_code=409, detail="plan_not_active")
    record_execution_audit(event="TRADE_PLAN_CANCELLED", status=plan["mode"],
                           detail=f"plan:{plan_id};actor:{user.username}")
    return {"plan_id": plan_id, "status": "CANCELLED"}


@app.post("/v1/paper/trade-plans/tick")
def tick_paper_plan(tick: PaperTick, user=Security(current_user, scopes=["paper:write"])):
    try:
        return plan_runner.tick_paper(user.username, tick.symbol, tick.price)
    except PlanError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PaperError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"accepted": False, "reason": exc.reason}) from exc


@app.post("/v1/binance/spot/trade-plans/run")
def run_trade_plans(user=Security(current_user, scopes=["control:write"])):
    """One monitoring pass; the monitor service does this continuously."""
    try:
        return {"results": plan_runner.run_testnet_plans(BinanceSpotClient)}
    except execution_gateway.GatewayError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@app.get("/v1/paper/ledger.csv")
def export_paper_ledger(limit: int = Query(1000, ge=1, le=5000), user=Security(current_user, scopes=["paper:read"])):
    return Response(
        paper_ledger_csv(user.username, limit), media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="m1-paper-ledger.csv"'},
    )


@app.post("/v1/binance/spot/preflight")
def binance_spot_preflight(request: BinanceSpotOrderTest,
                          user=Security(current_user, scopes=["control:read"])):
    if request.signal.mode != "TESTNET":
        raise HTTPException(status_code=400, detail="preflight_requires_testnet_mode")
    if request.signal.side != "LONG" or request.order_type != "LIMIT":
        raise HTTPException(status_code=422, detail="only_limit_buy_testnet_orders_are_enabled")
    accepted, reasons = risk_check(request.signal)
    if not accepted:
        raise HTTPException(status_code=422, detail={"accepted": False, "reasons": reasons})
    try:
        client = BinanceSpotClient(BinanceSpotConfig("", ""))
        return client.order_preflight(
            symbol=request.signal.symbol, side="BUY" if request.signal.side == "LONG" else "SELL",
            order_type=request.order_type, quantity=request.quantity,
            price=request.price, time_in_force=request.time_in_force,
        )
    except SpotFilterError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except BinanceAPIError as exc:
        raise HTTPException(status_code=502, detail="testnet_metadata_unavailable") from exc


@app.post("/v1/binance/spot/order-test")
def binance_spot_order_test(
    request: BinanceSpotOrderTest,
    user=Security(current_user, scopes=["control:write"]),
):
    if request.signal.mode != "TESTNET":
        raise HTTPException(status_code=400, detail="binance_order_test_requires_testnet_mode")
    if request.signal.side != "LONG" or request.order_type != "LIMIT":
        raise HTTPException(status_code=422, detail="only_limit_buy_testnet_orders_are_enabled")
    accepted, reasons = risk_check(request.signal)
    if not accepted:
        raise HTTPException(status_code=422, detail={"accepted": False, "reasons": reasons})
    record_execution_audit(
        event="SPOT_ORDER_TEST", status="VALIDATING", detail="testnet_validation_only",
        signal_id=request.signal.signal_id, client_order_id=request.client_order_id,
    )
    if request.order_type == "LIMIT" and (request.price is None or request.time_in_force is None):
        raise HTTPException(status_code=422, detail="limit_order_requires_price_and_time_in_force")
    try:
        client = BinanceSpotClient(execution_gateway.stored_testnet_config())
        result = client.order_test(
            symbol=request.signal.symbol,
            side="BUY" if request.signal.side == "LONG" else "SELL",
            order_type=request.order_type,
            quantity=request.quantity,
            price=request.price,
            time_in_force=request.time_in_force,
            client_order_id=request.client_order_id,
        )
    except execution_gateway.GatewayError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except SpotFilterError as exc:
        record_execution_audit(event="SPOT_ORDER_TEST", status="REJECTED",
                               detail=str(exc), signal_id=request.signal.signal_id)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except BinanceAPIError as exc:
        record_execution_audit(event="SPOT_ORDER_TEST", status="FAILED", detail="testnet_request_failed", signal_id=request.signal.signal_id)
        raise HTTPException(status_code=502, detail="binance_testnet_request_failed") from exc
    record_execution_audit(event="SPOT_ORDER_TEST", status="VALIDATED", detail="no_order_placed", signal_id=request.signal.signal_id)
    return {"accepted": True, "mode": "TESTNET", "result": result, "user": user.username,
            "order_placement": False, "live_enabled": False,
            "production_readiness": False}


@app.post("/v1/binance/spot/order-submit")
def binance_spot_order_submit(
    request: BinanceSpotOrderTest,
    user=Security(current_user, scopes=["control:write"]),
):
    """Submit one Spot order to Testnet through the execution gateway."""
    try:
        return execution_gateway.submit_testnet_order(
            request, actor=user.username, risk_check=risk_check,
            client_factory=BinanceSpotClient,
        )
    except execution_gateway.GatewayError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


class TestnetCloseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_order_id: str = Field(min_length=8, max_length=36, pattern=r"^[A-Za-z0-9._:-]+$")
    symbol: Literal["BTCUSDT", "ETHUSDT"]
    quantity: str = Field(min_length=1, max_length=32, pattern=r"^(?:[1-9]\d*(?:\.\d+)?|0\.\d*[1-9]\d*)$")
    price: str = Field(min_length=1, max_length=32, pattern=r"^(?:[1-9]\d*(?:\.\d+)?|0\.\d*[1-9]\d*)$")
    time_in_force: Literal["GTC", "IOC", "FOK"] = "GTC"


@app.post("/v1/binance/spot/positions/close")
def binance_spot_close(request: TestnetCloseRequest, user=Security(current_user, scopes=["control:write"])):
    """Sell part or all of a recorded Testnet position."""
    try:
        return execution_gateway.close_testnet_position(
            **request.model_dump(), actor=user.username, reason="manual",
            client_factory=BinanceSpotClient,
        )
    except execution_gateway.GatewayError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@app.get("/v1/binance/spot/positions")
def binance_spot_positions(user=Security(current_user, scopes=["control:read"])):
    """Positions from recorded fills. Unrealised PnL needs a live quote."""
    try:
        book = positions()
    except PositionDataError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    pending = unsynchronised_orders()
    quotes = BinanceSpotClient(BinanceSpotConfig("", "", base_url="https://testnet.binance.vision"))
    result = []
    for symbol, position in sorted(book.items()):
        try:
            bid = Decimal(quotes.book_ticker(symbol=symbol)["bidPrice"])
            unrealised = str(position["quantity"] * bid - position["cost"])
        except Exception:
            unrealised = None
        result.append({"symbol": symbol, **{k: str(v) for k, v in position.items()},
                       "unrealized": unrealised})
    return {"mode": "TESTNET", "positions": result, "synchronized": not pending,
            "unsynchronized_orders": [o["client_order_id"] for o in pending]}


@app.get("/v1/binance/spot/risk-ledger")
def binance_spot_risk_ledger(limit: int = Query(50, ge=1, le=500), user=Security(current_user, scopes=["control:read"])):
    return {"entries": recent_risk_ledger(limit)}


@app.post("/v1/binance/spot/recover")
def binance_spot_recover(include_quarantined: bool = False, user=Security(current_user, scopes=["control:write"])):
    """Reconcile pending Spot state; this endpoint never places an order."""
    # Reconcile with the same encrypted credentials used for submission. Fail
    # before touching local order state when they cannot be loaded.
    from .testnet_settings import load_credentials_for_testnet
    try:
        api_key, api_secret = load_credentials_for_testnet()
    except RuntimeError:
        raise HTTPException(status_code=503, detail="testnet_credentials_not_configured") from None
    if not api_key or not api_secret:
        raise HTTPException(status_code=503, detail="testnet_credentials_not_configured")
    try:
        client = BinanceSpotClient(BinanceSpotConfig(
            api_key=api_key, api_secret=api_secret, base_url="https://testnet.binance.vision",
        ))
        result = recover_spot_orders(client, include_quarantined=include_quarantined)
        result = {**result, "fills": sync_fills(client)}
    except BinanceAPIError as exc:
        raise HTTPException(status_code=502, detail="binance_recovery_failed") from exc
    return {"mode": "TESTNET", "order_placement": False, "result": result, "user": user.username}


@app.post("/v1/signals/telegram/parse")
def parse_telegram(text: str):
    try:
        parsed = parse_telegram_signal(text)
        signal = Signal(
            symbol=parsed.symbol,
            side=parsed.side,
            entry=parsed.entry,
            stop_loss=parsed.stop_loss,
            take_profit=parsed.take_profit,
            score=parsed.score,
            rr=parsed.rr,
            source="TELEGRAM",
            mode="PAPER",
            signal_id=f"telegram-preview-{hashlib.sha256(text.encode()).hexdigest()[:24]}",
        )
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="invalid telegram signal") from exc

    accepted, reasons = risk_check(signal)
    return {"accepted": accepted, "reasons": reasons, "signal": signal.model_dump()}


@app.post("/v1/webhooks/tradingview")
async def tradingview_webhook(
    request: Request, x_signature: str | None = Header(default=None)
):
    raw = await request.body()
    if not valid_signature(raw, x_signature):
        raise HTTPException(status_code=401, detail="invalid webhook signature")
    try:
        signal = Signal.model_validate_json(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid signal payload") from exc
    accepted, reasons = risk_check(signal)
    inserted = record_signal(
        signal.signal_id,
        signal.symbol,
        signal.side,
        signal.source,
        signal.mode,
        accepted,
        reasons,
    )
    if not inserted:
        raise HTTPException(status_code=409, detail="duplicate signal")
    return {"accepted": accepted, "reasons": reasons, "signal_id": signal.signal_id}


@app.get("/v1/control/readiness")
def control_readiness(user=Security(current_user, scopes=["control:read"])):
    """Expose operational readiness without revealing secret values."""
    from .store import database_path

    checks = {
        "authentication": True,
        "persistent_store_healthy": check_database(),
        "durable_sessions": True,
        "paper_simulation_available": True,
        "spot_static_preflight_available": True,
        "spot_account_and_asset_filters_verified": False,
        "tradingview_webhook_secret_configured": bool(WEBHOOK_SECRET),
        "testnet_credentials_stored_encrypted": credentials_status()["present"],
        "testnet_credentials_test_passed": credentials_status()["test_passed"],
        "live_execution_enabled": False,
        "usdm_live_execution_enabled": False,
        "coinm_live_execution_enabled": False,
        "cross_margin_live_execution_enabled": False,
        "isolated_margin_live_execution_enabled": False,
        "alpha_live_execution_enabled": False,
        "stocks_live_execution_enabled": False,
    }
    blockers = [
        "real_testnet_end_to_end_not_verified", "independent_security_review_required",
        "live_execution_not_enabled",
    ]
    if not checks["persistent_store_healthy"]:
        blockers.append("persistent_store_unavailable")
    return {
        "overall": "limited" if blockers else "paper_only",
        "mode": "paper-first",
        "live_enabled": False,
        "checks": checks,
        "blockers": blockers,
        "user": user.username,
        "kill_switch": kill_switch_active(),
    }


# Server-side administration API; no browser UI in this change.
from .testnet_admin import router as testnet_admin_router
app.include_router(testnet_admin_router)
app.include_router(platform_admin_router)
