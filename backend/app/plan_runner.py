"""Apply exit plans to PAPER and Testnet positions, always through the gateway."""
from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
from typing import Any, Callable

from . import execution_gateway
from .paper import PaperError, PaperOrder, paper_account
from .store import record_execution_audit
from .testnet_positions import (
    DUST_QUOTE, PositionDataError, pending_sell_quantity, positions, sync_fills, unsynchronised_orders,
)
from .trade_plan import (
    PlanError, active_plans, build_plan, evaluate, finish_plan, next_exit_id, save_new_plan, save_state,
)

EIGHT_PLACES = Decimal("0.00000001")
EXIT_SLIPPAGE = Decimal("0.998")  # marketable limit, at most 20 bps under the bid


def paper_position(username: str, symbol: str) -> dict | None:
    return next((p for p in paper_account(username)["positions"] if p["symbol"] == symbol), None)


def create_plan(*, mode: str, owner: str, symbol: str, **settings: Any) -> int:
    """Protect the position that exists now, at its average cost."""
    if mode == "PAPER":
        position = paper_position(owner, symbol)
        if position is None:
            raise PlanError("no_position_to_protect")
        quantity = Decimal(position["quantity"])
        entry = Decimal(position["cost_basis"]) / quantity
    else:
        if any(o["symbol"] == symbol for o in unsynchronised_orders()):
            raise PlanError("fills_not_synchronized")
        if execution_gateway.has_open_testnet_buy(symbol):
            raise PlanError("open_buy_order_exists")
        position = positions().get(symbol)
        if position is None or position["cost"] < DUST_QUOTE:
            raise PlanError("no_position_to_protect")
        quantity = position["quantity"]
        entry = position["cost"] / quantity
    plan = build_plan(entry=entry, quantity=quantity, **settings)
    return save_new_plan(plan, mode=mode, owner=owner, symbol=symbol)


def tick_paper(username: str, symbol: str, price: Decimal) -> dict:
    """Advance the user's paper plan with a price they supply (an assumption)."""
    plans = active_plans(mode="PAPER", owner=username, symbol=symbol)
    if not plans:
        raise PlanError("no_active_plan")
    row, plan = plans[0]
    position = paper_position(username, symbol)
    if position is None:
        finish_plan(row["id"], "CLOSED")
        return {"plan_id": row["id"], "status": "CLOSED", "sold": "0"}
    held = Decimal(position["quantity"])
    state, quantity, reason = evaluate(plan, price, held)
    save_state(row["id"], state)
    quantity = quantity if quantity == held else quantity.quantize(EIGHT_PLACES, rounding=ROUND_DOWN)
    result = {"plan_id": row["id"], "status": "ACTIVE", "sold": "0", "reason": reason,
              "stop": str(state.stop), "targets_reached": state.reached}
    if quantity <= 0:
        return result
    execution_gateway.submit_paper(username, PaperOrder(
        client_order_id=next_exit_id(row["id"]), symbol=symbol, side="SELL",
        quantity=quantity, price=Decimal(price).quantize(EIGHT_PLACES, rounding=ROUND_DOWN)))
    result["sold"] = str(quantity)
    if quantity == held:
        finish_plan(row["id"], "CLOSED")
        result["status"] = "CLOSED"
    return result


def _symbol_rules(client: Any, symbol: str) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    filters = {f["filterType"]: f for f in client.exchange_info(symbol)["symbols"][0]["filters"]}
    notional = filters.get("NOTIONAL") or filters.get("MIN_NOTIONAL")
    return (Decimal(filters["LOT_SIZE"]["stepSize"]), Decimal(filters["LOT_SIZE"]["minQty"]),
            Decimal(filters["PRICE_FILTER"]["tickSize"]), Decimal(notional["minNotional"]))


def _floor(value: Decimal, step: Decimal) -> Decimal:
    return value if step <= 0 else (value // step) * step


def _tick_testnet(client: Any, row: dict, plan: Any, client_factory: Callable) -> dict:
    symbol, plan_id = row["symbol"], row["id"]
    result = {"plan_id": plan_id, "symbol": symbol, "status": "ACTIVE", "sold": "0"}
    if any(o["symbol"] == symbol for o in unsynchronised_orders()):
        return {**result, "reason": "fills_not_synchronized"}
    position = positions().get(symbol)
    held = position["quantity"] if position else Decimal(0)
    bid = Decimal(client.book_ticker(symbol=symbol)["bidPrice"])
    step, min_quantity, tick, min_notional = _symbol_rules(client, symbol)
    if _floor(held, step) < min_quantity or held * bid < min_notional:
        finish_plan(plan_id, "CLOSED")
        return {**result, "status": "CLOSED"}
    state, quantity, reason = evaluate(plan, bid, held)
    save_state(plan_id, state)
    result.update(reason=reason, stop=str(state.stop), targets_reached=state.reached)
    # An exit that may still execute must resolve before another is sent.
    if pending_sell_quantity(symbol) > 0:
        return {**result, "reason": "exit_order_pending"}
    quantity = _floor(quantity, step)
    price = _floor(bid * EXIT_SLIPPAGE, tick)
    if quantity <= 0:
        return result
    if quantity < min_quantity or quantity * price < min_notional:
        return {**result, "reason": "exit_below_exchange_minimum"}
    outcome = execution_gateway.close_testnet_position(
        client_order_id=next_exit_id(plan_id), symbol=symbol, quantity=format(quantity, "f"),
        price=format(price, "f"), actor="trade-plan", reason=reason or "plan",
        client_factory=client_factory, time_in_force="IOC")
    return {**result, "sold": format(quantity, "f"), "order_status": outcome["status"]}


def run_testnet_plans(client_factory: Callable) -> list[dict]:
    """One monitoring pass. Failures are recorded and never stop other plans."""
    plans = active_plans(mode="TESTNET")
    if not plans:
        return []
    client = execution_gateway.testnet_client(client_factory)
    sync_fills(client)
    results = []
    for row, plan in plans:
        try:
            results.append(_tick_testnet(client, row, plan, client_factory))
        except Exception as exc:
            detail = str(getattr(exc, "detail", "") or type(exc).__name__)[:200]
            record_execution_audit(event="TRADE_PLAN_ERROR", status="FAILED",
                                   detail=f"plan:{row['id']};{detail}")
            results.append({"plan_id": row["id"], "symbol": row["symbol"], "status": "ERROR", "reason": detail})
    return results
