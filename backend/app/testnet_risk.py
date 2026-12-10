"""Server-side risk decision for Spot Testnet orders.

Every input comes from the admin limits, the durable order ledger or a fresh
exchange quote. Anything missing or malformed refuses the order.

Exposure is M1's recorded position (from exchange fills, fees included) plus any
buy quantity that may still fill. "Daily loss" is today's realised loss plus the
current unrealised loss of open positions. Holdings made outside M1 are ignored.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from .operations import kill_switch_active
from .risk_gate import RiskDecision, RiskInput, evaluate_trade_risk
from .store import connection
from .testnet_positions import PositionDataError, positions, unsynchronised_orders
from .testnet_settings import apply_migrations

PERCENT_LIMITS = (
    "max_risk_per_trade_pct", "max_daily_loss_pct", "max_open_risk_pct",
    "max_asset_exposure_pct", "max_market_exposure_pct",
)
LIMIT_FIELDS = ("capital_limit", *PERCENT_LIMITS, "max_open_positions")
_ENDED = {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH"}
DUST_QUOTE = Decimal("1")
_HUNDRED = Decimal("100")


class RiskDataError(RuntimeError):
    """Required risk data is missing or invalid."""


def _positive(value: Any, error: str) -> Decimal:
    if isinstance(value, bool):
        raise RiskDataError(error)
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise RiskDataError(error) from None
    if not number.is_finite() or number <= 0:
        raise RiskDataError(error)
    return number


def _parse_limits(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != set(LIMIT_FIELDS):
        raise RiskDataError("risk_limits_invalid")
    limits: dict[str, Any] = {
        name: _positive(raw[name], "risk_limits_invalid")
        for name in ("capital_limit", *PERCENT_LIMITS)
    }
    if any(limits[name] > _HUNDRED for name in PERCENT_LIMITS):
        raise RiskDataError("risk_limits_invalid")
    positions = raw["max_open_positions"]
    if isinstance(positions, bool) or not isinstance(positions, int) or not 1 <= positions <= 100:
        raise RiskDataError("risk_limits_invalid")
    limits["max_open_positions"] = positions
    return limits


def _public(limits: dict[str, Any]) -> dict[str, Any]:
    return {k: v if k == "max_open_positions" else format(v, "f") for k, v in limits.items()}


def get_risk_limits() -> dict[str, Any] | None:
    apply_migrations()
    with connection() as c:
        row = c.execute("SELECT limits_json FROM testnet_risk_limits WHERE id=1").fetchone()
    return None if row is None else _public(_parse_limits(json.loads(row["limits_json"])))


def set_risk_limits(values: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """Store limits and require a fresh owner activation, like other settings."""
    stored = _public(_parse_limits(values))
    apply_migrations()
    now = datetime.now(timezone.utc).isoformat()
    with connection() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            """INSERT INTO testnet_risk_limits(id,limits_json,updated_by,updated_at) VALUES(1,?,?,?)
               ON CONFLICT(id) DO UPDATE SET limits_json=excluded.limits_json,
               updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
            (json.dumps(stored, sort_keys=True), actor, now),
        )
        c.execute(
            "UPDATE app_settings SET enabled=0,manual_approval=0,updated_by=?,updated_at=?,version=version+1 WHERE id=1",
            (actor, now),
        )
        c.execute(
            "INSERT INTO execution_audit(event,status,detail,created_at) VALUES(?,?,?,?)",
            ("TESTNET_RISK_LIMITS_UPDATED", "SUCCESS", json.dumps({"actor": actor, **stored}), now),
        )
    return stored


def _stop_of(order: dict) -> Decimal:
    error = "open_order_risk_data_incomplete"
    try:
        return _positive(json.loads(order["request_payload_json"])["signal"]["stop_loss"], error)
    except (TypeError, KeyError, ValueError):
        raise RiskDataError(error) from None


def _exposures(exclude_client_order_id: str) -> tuple[list[dict[str, Any]], Decimal]:
    """Held positions plus unfilled buy quantity, and today's realised loss."""
    if any(o["client_order_id"] != exclude_client_order_id for o in unsynchronised_orders()):
        raise RiskDataError("fills_not_synchronized")
    try:
        book = positions()
    except PositionDataError as exc:
        raise RiskDataError(str(exc)) from None
    result: list[dict[str, Any]] = []
    stops: dict[str, Decimal] = {}
    with connection() as c:
        buys = [dict(r) for r in c.execute(
            """SELECT client_order_id,symbol,status,quantity,executed_quantity,price,request_payload_json
               FROM execution_orders WHERE mode='TESTNET' AND market='SPOT' AND side='BUY'
               AND status<>'REJECTED' AND client_order_id<>?""",
            (exclude_client_order_id,),
        )]
    for row in buys:
        executed = Decimal(row["executed_quantity"] or "0")
        remaining = Decimal(0) if row["status"] in _ENDED else Decimal(row["quantity"]) - executed
        if remaining <= 0 and executed <= 0:
            continue
        stop = _stop_of(row)
        # The lowest stop among a symbol's buys gives the largest, safest risk.
        stops[row["symbol"]] = min(stop, stops.get(row["symbol"], stop))
        if remaining > 0:
            price = _positive(row["price"], "open_order_risk_data_incomplete")
            result.append({"symbol": row["symbol"], "quantity": remaining, "cost": remaining * price,
                           "stop": stop, "held": False})
    for symbol, position in book.items():
        quantity, cost = position["quantity"], position["cost"]
        if cost < DUST_QUOTE:
            continue
        if symbol not in stops:
            raise RiskDataError("open_order_risk_data_incomplete")
        result.append({"symbol": symbol, "quantity": quantity, "cost": cost,
                       "stop": stops[symbol], "held": True})
    realised_today = sum((p["realized_today"] for p in book.values()), Decimal(0))
    return result, max(-realised_today, Decimal(0))


def _quote(client: Any, symbol: str) -> tuple[Decimal, Decimal]:
    try:
        book = client.book_ticker(symbol=symbol)
        if book["symbol"] != symbol:
            raise RiskDataError("market_quote_invalid")
        bid = _positive(book["bidPrice"], "market_quote_invalid")
        ask = _positive(book["askPrice"], "market_quote_invalid")
    except RiskDataError:
        raise
    except Exception:
        raise RiskDataError("market_quote_unavailable") from None
    if ask < bid:
        raise RiskDataError("market_quote_invalid")
    return bid, ask


def evaluate_testnet_order(
    client: Any, *, client_order_id: str, symbol: str, quantity: Any, price: Any,
    stop_loss: Any, take_profit: Any, score: float, max_notional: Any,
) -> RiskDecision:
    """Decide one BUY limit order. Call only after its intent is persisted.

    Counting every other persisted intent means two concurrent orders each see
    the other, so together they cannot slip past a limit.
    """
    try:
        raw = get_risk_limits()
        if raw is None:
            raise RiskDataError("risk_limits_not_configured")
        limits = _parse_limits(raw)
        error = "order_risk_data_invalid"
        qty, entry = _positive(quantity, error), _positive(price, error)
        stop, target = _positive(stop_loss, error), _positive(take_profit, error)
        cap = _positive(max_notional, error)
        if not stop < entry < target:
            raise RiskDataError(error)
        held, realised_loss = _exposures(client_order_id)
        quotes = {s: _quote(client, s) for s in sorted({symbol, *(h["symbol"] for h in held)})}
    except (RiskDataError, ValueError) as exc:
        return RiskDecision(False, (str(exc),))

    capital = limits["capital_limit"]
    pct = lambda amount: amount / capital * _HUNDRED
    bid, ask = quotes[symbol]
    notional = qty * entry
    trade_risk = qty * (entry - stop)
    open_risk = trade_risk + sum(max(h["cost"] - h["quantity"] * h["stop"], Decimal(0)) for h in held)
    unrealised_loss = sum(
        max(h["cost"] - h["quantity"] * quotes[h["symbol"]][0], Decimal(0)) for h in held if h["held"])
    loss = realised_loss + unrealised_loss
    asset = notional + sum(h["cost"] for h in held if h["symbol"] == symbol)
    market = notional + sum(h["cost"] for h in held)
    open_symbols = {h["symbol"] for h in held} | {symbol}
    base = evaluate_trade_risk(RiskInput(
        # Signals carry a float score; rounding down never lifts it over the bar.
        score=int(score) if isinstance(score, float) and 0 <= score <= 100 else score,
        reward_risk=(target - entry) / (entry - stop),
        spread_bps=(ask - bid) / ((ask + bid) / 2) * 10000,
        # A limit order cannot fill above its price: that is the worst slippage.
        estimated_slippage_bps=max(entry - ask, Decimal(0)) / ask * 10000,
        daily_loss_pct=pct(loss),
        max_daily_loss_pct=limits["max_daily_loss_pct"],
        open_risk_pct=pct(open_risk),
        max_open_risk_pct=limits["max_open_risk_pct"],
        notional=notional,
        max_notional=cap,
        kill_switch=kill_switch_active(),
    ))
    reasons = list(base.reasons)
    if pct(trade_risk) > limits["max_risk_per_trade_pct"]:
        reasons.append("position_size_above_risk_budget")
    if len(open_symbols) > limits["max_open_positions"]:
        reasons.append("open_positions_limit")
    if pct(asset) > limits["max_asset_exposure_pct"]:
        reasons.append("asset_exposure_limit")
    if pct(market) > limits["max_market_exposure_pct"]:
        reasons.append("market_exposure_limit")
    today = datetime.now(timezone.utc).date().isoformat()
    with connection() as c:
        # Once today's loss limit is hit it stays hit, even if prices recover.
        if pct(loss) >= limits["max_daily_loss_pct"]:
            c.execute("INSERT OR IGNORE INTO testnet_daily_loss_latch VALUES (?,?,?)",
                      (today, format(pct(loss), "f"), datetime.now(timezone.utc).isoformat()))
        elif c.execute("SELECT 1 FROM testnet_daily_loss_latch WHERE day=?", (today,)).fetchone():
            reasons.append("daily_loss_latched")
        metrics = {
            "symbol": symbol, "notional": notional, "trade_risk_pct": pct(trade_risk),
            "open_risk_pct": pct(open_risk), "realised_loss": realised_loss,
            "unrealised_loss": unrealised_loss, "asset_exposure_pct": pct(asset),
            "market_exposure_pct": pct(market), "bid": bid, "ask": ask,
        }
        c.execute(
            "INSERT INTO testnet_risk_ledger(client_order_id,allowed,reasons,metrics_json,created_at) VALUES(?,?,?,?,?)",
            (client_order_id, int(not reasons), ",".join(reasons),
             json.dumps({k: str(v) for k, v in metrics.items()}), datetime.now(timezone.utc).isoformat()),
        )
    return RiskDecision(not reasons, tuple(reasons))


def recent_risk_ledger(limit: int = 50) -> list[dict[str, Any]]:
    apply_migrations()
    with connection() as c:
        rows = c.execute("SELECT * FROM testnet_risk_ledger ORDER BY id DESC LIMIT ?",
                         (max(1, min(limit, 500)),)).fetchall()
    return [{**dict(r), "allowed": bool(r["allowed"]), "metrics": json.loads(r["metrics_json"]),
             "metrics_json": None} for r in rows]
