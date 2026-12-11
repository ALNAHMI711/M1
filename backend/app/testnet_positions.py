"""Spot Testnet positions and PnL, built only from exchange-reported fills.

Average-cost accounting in USDT. Every commission is stored with its USDT value
at synchronisation time. If a fill cannot be fetched or valued, the position is
reported as unsynchronised and the risk engine refuses new buys.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from .store import connection
from .testnet_settings import apply_migrations

QUOTE = "USDT"
ZERO = Decimal(0)
DUST_QUOTE = Decimal("1")
TERMINAL = ("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED")


class PositionDataError(RuntimeError):
    pass


def base_asset(symbol: str) -> str:
    if not symbol.endswith(QUOTE) or len(symbol) <= len(QUOTE):
        raise PositionDataError("unsupported_quote_asset")
    return symbol[: -len(QUOTE)]


def _number(value: Any, *, positive: bool = False) -> Decimal:
    try:
        number = Decimal(value) if isinstance(value, str) else None
    except InvalidOperation:
        number = None
    if number is None or not number.is_finite() or number < 0 or (positive and number == 0):
        raise PositionDataError("invalid_fill_data")
    return number


def _orders() -> list[dict]:
    apply_migrations()
    with connection() as c:
        return [dict(r) for r in c.execute(
            """SELECT client_order_id,symbol,side,status,order_id,quantity,executed_quantity,price,
                      request_payload_json
               FROM execution_orders WHERE mode='TESTNET' AND market='SPOT'""")]


def _recorded() -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    with connection() as c:
        for row in c.execute("SELECT client_order_id,quantity FROM testnet_fills"):
            totals[row["client_order_id"]] = totals.get(row["client_order_id"], ZERO) + Decimal(row["quantity"])
    return totals


def unsynchronised_orders() -> list[dict]:
    orders, recorded = _orders(), _recorded()
    return [o for o in orders if Decimal(o["executed_quantity"] or "0") != recorded.get(o["client_order_id"], ZERO)]


def _commission_value(client: Any, symbol: str, amount: Decimal, asset: str, price: Decimal) -> Decimal:
    if amount == 0 or asset == QUOTE:
        return amount
    if asset == base_asset(symbol):
        return amount * price
    book = client.book_ticker(symbol=asset + QUOTE)
    return amount * _number(book["bidPrice"], positive=True)


def sync_fills(client: Any) -> dict[str, int]:
    """Fetch missing trades for executed orders. Read-only on the exchange."""
    stored = failed = 0
    for order in unsynchronised_orders():
        try:
            if not order["order_id"]:
                raise PositionDataError("order_id_missing")
            trades = client.my_trades(symbol=order["symbol"], order_id=int(order["order_id"]))
            rows = []
            for trade in trades:
                if (
                    trade["symbol"] != order["symbol"] or str(trade["orderId"]) != order["order_id"]
                    or trade["isBuyer"] is not (order["side"] == "BUY")
                    or type(trade["id"]) is not int or type(trade["time"]) is not int
                ):
                    raise PositionDataError("trade_does_not_match_order")
                price = _number(trade["price"], positive=True)
                quantity = _number(trade["qty"], positive=True)
                commission = _number(trade["commission"])
                asset = trade["commissionAsset"]
                value = _commission_value(client, order["symbol"], commission, asset, price)
                rows.append((order["symbol"], trade["id"], order["client_order_id"], order["side"],
                             format(quantity, "f"), format(price, "f"), format(commission, "f"), asset,
                             format(value, "f"), trade["time"]))
            if sum((Decimal(r[4]) for r in rows), ZERO) > Decimal(order["quantity"]):
                raise PositionDataError("fills_exceed_order_quantity")
            with connection() as c:
                for row in rows:
                    stored += c.execute("INSERT OR IGNORE INTO testnet_fills VALUES (?,?,?,?,?,?,?,?,?,?)", row).rowcount
        except Exception:
            failed += 1
    return {"stored": stored, "failed": failed, "unsynchronised": len(unsynchronised_orders())}


def positions() -> dict[str, dict]:
    """Per symbol: quantity, cost basis, realised PnL (total and today) and fees."""
    apply_migrations()
    with connection() as c:
        fills = [dict(r) for r in c.execute("SELECT * FROM testnet_fills ORDER BY trade_time, trade_id")]
    today = datetime.now(timezone.utc).date()
    book: dict[str, dict] = {}
    for fill in fills:
        symbol = fill["symbol"]
        p = book.setdefault(symbol, {"quantity": ZERO, "cost": ZERO, "realized": ZERO,
                                     "realized_today": ZERO, "fees": ZERO})
        quantity, price = Decimal(fill["quantity"]), Decimal(fill["price"])
        commission, value = Decimal(fill["commission"]), Decimal(fill["commission_quote"])
        in_base = fill["commission_asset"] == base_asset(symbol)
        p["fees"] += value
        if fill["side"] == "BUY":
            p["quantity"] += quantity - (commission if in_base else ZERO)
            p["cost"] += quantity * price + (ZERO if in_base else value)
            continue
        leaving = quantity + (commission if in_base else ZERO)
        if leaving > p["quantity"]:
            raise PositionDataError("sold_more_than_recorded_position")
        removed = p["cost"] if leaving == p["quantity"] else p["cost"] * leaving / p["quantity"]
        gain = quantity * price - (ZERO if in_base else value) - removed
        p["quantity"] -= leaving
        p["cost"] -= removed
        p["realized"] += gain
        if datetime.fromtimestamp(fill["trade_time"] / 1000, timezone.utc).date() == today:
            p["realized_today"] += gain
    return book


def pending_sell_quantity(symbol: str, *, exclude: str | None = None) -> Decimal:
    """Quantity already committed to sell orders that may still execute."""
    return sum(
        (Decimal(o["quantity"]) - Decimal(o["executed_quantity"] or "0")
         for o in _orders()
         if o["symbol"] == symbol and o["side"] == "SELL" and o["status"] not in TERMINAL
         and o["client_order_id"] != exclude),
        ZERO,
    )


def sellable_quantity(symbol: str, *, exclude: str | None = None) -> Decimal:
    if any(o["symbol"] == symbol for o in unsynchronised_orders()):
        raise PositionDataError("fills_not_synchronized")
    held = positions().get(symbol, {}).get("quantity", ZERO)
    return max(held - pending_sell_quantity(symbol, exclude=exclude), ZERO)
