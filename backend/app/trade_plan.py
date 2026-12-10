"""Exit plans: up to seven take-profits, stop loss, break-even and trailing stop.

The engine is pure. It derives the quantity to sell from what is still held, so a
partial or failed exit is simply completed on the next price. The stop only ever
moves up. These are software stops: nothing protects a position while M1 or its
monitor is not running.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from .store import connection
from .testnet_settings import apply_migrations

HUNDRED = Decimal(100)
MAX_TARGETS = 7


class PlanError(ValueError):
    pass


@dataclass(frozen=True)
class Plan:
    entry: Decimal
    initial_quantity: Decimal
    stop: Decimal
    targets: tuple[tuple[Decimal, Decimal], ...]  # (price, percent of initial)
    breakeven_after: int | None
    trailing_percent: Decimal | None
    trailing_after: int
    highest: Decimal
    reached: int = 0
    stopped: bool = False


def _positive(value: Any, error: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise PlanError(error) from None
    if isinstance(value, bool) or not number.is_finite() or number <= 0:
        raise PlanError(error)
    return number


def build_plan(*, entry, quantity, stop_loss, targets, breakeven_after=None,
               trailing_percent=None, trailing_after=0) -> Plan:
    entry = _positive(entry, "invalid_entry")
    quantity = _positive(quantity, "no_position_to_protect")
    stop = _positive(stop_loss, "invalid_stop_loss")
    if stop >= entry:
        raise PlanError("stop_loss_must_be_below_entry")
    if not 1 <= len(targets) <= MAX_TARGETS:
        raise PlanError("one_to_seven_targets_required")
    parsed = tuple((_positive(t["price"], "invalid_target"), _positive(t["percent"], "invalid_target"))
                   for t in targets)
    previous = entry
    for price, _ in parsed:
        if price <= previous:
            raise PlanError("targets_must_rise_above_entry")
        previous = price
    if sum(percent for _, percent in parsed) > HUNDRED:
        raise PlanError("target_percentages_above_100")
    if breakeven_after is not None and not 1 <= breakeven_after <= len(parsed):
        raise PlanError("invalid_breakeven_target")
    trailing = None
    if trailing_percent is not None:
        trailing = _positive(trailing_percent, "invalid_trailing_percent")
        if trailing >= 50:
            raise PlanError("invalid_trailing_percent")
    if not 0 <= trailing_after <= len(parsed):
        raise PlanError("invalid_trailing_target")
    return Plan(entry, quantity, stop, parsed, breakeven_after, trailing, trailing_after, entry)


def evaluate(plan: Plan, price: Decimal, held: Decimal) -> tuple[Plan, Decimal, str | None]:
    """Return the new state, the quantity to sell now and why."""
    price = _positive(price, "invalid_price")
    highest = max(plan.highest, price)
    if plan.stopped or price <= plan.stop:
        reason = "stop_loss" if plan.stop < plan.entry else "protective_stop"
        return replace(plan, highest=highest, stopped=True), held, reason
    reached = max(plan.reached, sum(1 for target, _ in plan.targets if price >= target))
    stop = plan.stop
    if plan.breakeven_after is not None and reached >= plan.breakeven_after:
        stop = max(stop, plan.entry)
    if plan.trailing_percent is not None and reached >= plan.trailing_after:
        stop = max(stop, highest * (HUNDRED - plan.trailing_percent) / HUNDRED)
    state = replace(plan, highest=highest, reached=reached, stop=stop)
    share = sum((percent for _, percent in plan.targets[:reached]), Decimal(0))
    wanted = plan.initial_quantity * share / HUNDRED
    sold = plan.initial_quantity - held
    quantity = max(min(held, wanted - sold), Decimal(0))
    return state, quantity, f"take_profit_{reached}" if quantity else None


def _load(row: Any) -> Plan:
    return Plan(
        Decimal(row["entry"]), Decimal(row["initial_quantity"]), Decimal(row["stop"]),
        tuple((Decimal(p), Decimal(s)) for p, s in json.loads(row["targets_json"])),
        row["breakeven_after"],
        Decimal(row["trailing_percent"]) if row["trailing_percent"] else None,
        row["trailing_after"], Decimal(row["highest"]), row["reached"], bool(row["stopped"]),
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def save_new_plan(plan: Plan, *, mode: str, owner: str, symbol: str) -> int:
    apply_migrations()
    try:
        with connection() as c:
            cursor = c.execute(
                """INSERT INTO trade_plans(mode,owner,symbol,entry,initial_quantity,stop,targets_json,
                   breakeven_after,trailing_percent,trailing_after,highest,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (mode, owner, symbol, str(plan.entry), str(plan.initial_quantity), str(plan.stop),
                 json.dumps([[str(p), str(s)] for p, s in plan.targets]), plan.breakeven_after,
                 None if plan.trailing_percent is None else str(plan.trailing_percent),
                 plan.trailing_after, str(plan.highest), _now(), _now()),
            )
            return cursor.lastrowid
    except Exception as exc:
        if "UNIQUE" in str(exc):
            raise PlanError("symbol_has_active_trade_plan") from None
        raise


def active_plans(*, mode: str, owner: str | None = None, symbol: str | None = None) -> list[tuple[dict, Plan]]:
    apply_migrations()
    query, values = "SELECT * FROM trade_plans WHERE status='ACTIVE' AND mode=?", [mode]
    for column, value in (("owner", owner), ("symbol", symbol)):
        if value is not None:
            query += f" AND {column}=?"
            values.append(value)
    with connection() as c:
        return [(dict(row), _load(row)) for row in c.execute(query + " ORDER BY id", values).fetchall()]


def list_plans(owner: str) -> list[dict]:
    apply_migrations()
    with connection() as c:
        rows = c.execute(
            "SELECT * FROM trade_plans WHERE mode='TESTNET' OR owner=? ORDER BY id DESC LIMIT 100",
            (owner,)).fetchall()
    return [{**{k: row[k] for k in row.keys() if k != "targets_json"},
             "targets": [{"price": p, "percent": s} for p, s in json.loads(row["targets_json"])]}
            for row in rows]


def save_state(plan_id: int, plan: Plan) -> None:
    with connection() as c:
        c.execute("UPDATE trade_plans SET stop=?,highest=?,reached=?,stopped=?,updated_at=? WHERE id=?",
                  (str(plan.stop), str(plan.highest), plan.reached, int(plan.stopped), _now(), plan_id))


def next_exit_id(plan_id: int) -> str:
    """A new client order ID, persisted before it is ever used."""
    with connection() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("UPDATE trade_plans SET exit_sequence=exit_sequence+1 WHERE id=?", (plan_id,))
        sequence = c.execute("SELECT exit_sequence FROM trade_plans WHERE id=?", (plan_id,)).fetchone()[0]
    return f"plan-{plan_id}-{sequence}"


def finish_plan(plan_id: int, status: str) -> bool:
    apply_migrations()
    with connection() as c:
        return c.execute("UPDATE trade_plans SET status=?,updated_at=? WHERE id=? AND status='ACTIVE'",
                         (status, _now(), plan_id)).rowcount == 1
