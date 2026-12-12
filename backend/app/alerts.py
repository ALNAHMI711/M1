"""Operational status and Telegram alerts built from the durable audit log."""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any

from .operations import check_database, kill_switch_active, operational_connection
from .outbound import OutboundError, post_json
from .secret_box import seal, unseal
from .store import connection, pending_execution_orders
from .testnet_positions import unsynchronised_orders
from .testnet_settings import apply_migrations
from .trade_plan import active_plans

ALERT_SQL = (
    "(event IN ('KILL_SWITCH','TRADE_PLAN_ERROR') OR (event='ORDER_RECOVERY' AND status='UNKNOWN') "
    "OR (event='spot_submit_applied' AND detail='UNKNOWN'))"
)
MONITOR_STALE_SECONDS = 120


def record_heartbeat(now: float | None = None) -> None:
    with operational_connection() as c:
        c.execute("INSERT INTO operational_settings VALUES('monitor_heartbeat',?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(int(now or time.time())),))


def status() -> dict:
    apply_migrations()
    with operational_connection() as c:
        beat = c.execute("SELECT value FROM operational_settings WHERE key='monitor_heartbeat'").fetchone()
        failures = c.execute(
            f"SELECT id,event,status,detail,created_at FROM execution_audit WHERE {ALERT_SQL} ORDER BY id DESC LIMIT 20"
        ).fetchall()
    age = int(time.time()) - int(beat["value"]) if beat else None
    orders = pending_execution_orders(mode="TESTNET", market="SPOT", include_unknown=True)
    result = {
        "database_ok": check_database(), "kill_switch": kill_switch_active(), "live_enabled": False,
        "unknown_orders": sum(o["status"] == "UNKNOWN" for o in orders),
        "open_orders": len(orders),
        "unsynchronized_orders": len(unsynchronised_orders()),
        "active_testnet_plans": len(active_plans(mode="TESTNET")),
        "monitor_age_seconds": age,
        "recent_alerts": [dict(r) for r in failures],
    }
    problems = []
    if not result["database_ok"]:
        problems.append("database")
    if result["unknown_orders"]:
        problems.append("unknown_orders")
    if result["unsynchronized_orders"]:
        problems.append("unsynchronized_fills")
    if result["active_testnet_plans"] and (age is None or age > MONITOR_STALE_SECONDS):
        problems.append("monitor_not_running")
    result["problems"] = problems
    return result


def metrics_text() -> str:
    current = status()
    names = ("database_ok", "kill_switch", "unknown_orders", "open_orders",
             "unsynchronized_orders", "active_testnet_plans", "monitor_age_seconds")
    return "".join(f"m1_{n} {int(current[n])}\n" for n in names if current[n] is not None)


def channel_status() -> dict:
    apply_migrations()
    with connection() as c:
        row = c.execute("SELECT chat_id,updated_at FROM alert_channel WHERE id=1").fetchone()
    return {"configured": row is not None, "chat_id": row["chat_id"] if row else None}


def save_channel(*, bot_token: str, chat_id: str, actor: str) -> None:
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,100}", bot_token) or not re.fullmatch(r"-?\d{1,20}|@\w{3,40}", chat_id):
        raise ValueError("invalid_telegram_settings")
    apply_migrations()
    ciphertext, nonce = seal(bot_token, purpose="telegram")
    with connection() as c:
        latest = c.execute("SELECT COALESCE(MAX(id),0) FROM execution_audit").fetchone()[0]
        c.execute("INSERT OR REPLACE INTO alert_channel VALUES(1,?,?,?,?,?,?)",
                  (chat_id, ciphertext, nonce, latest, actor, datetime.now(timezone.utc).isoformat()))


def delete_channel() -> None:
    apply_migrations()
    with connection() as c:
        c.execute("DELETE FROM alert_channel")


def send(text: str, *, transport=post_json) -> bool:
    apply_migrations()
    with connection() as c:
        row = c.execute("SELECT * FROM alert_channel WHERE id=1").fetchone()
    if row is None:
        return False
    token = unseal(row["token_ciphertext"], row["token_nonce"], purpose="telegram")
    try:
        reply = transport(f"https://api.telegram.org/bot{token}/sendMessage",
                          {"chat_id": row["chat_id"], "text": text[:3500]}, {}, timeout=15)
    except OutboundError:
        return False
    return reply.get("ok") is True


def dispatch(*, transport=post_json) -> int:
    """Send new alert events once, in order. A failed send is retried next time."""
    apply_migrations()
    with connection() as c:
        channel = c.execute("SELECT cursor FROM alert_channel WHERE id=1").fetchone()
        if channel is None:
            return 0
        rows: list[Any] = c.execute(
            f"SELECT id,event,status,detail,created_at FROM execution_audit WHERE id>? AND {ALERT_SQL} ORDER BY id LIMIT 10",
            (channel["cursor"],)).fetchall()
    sent = 0
    for row in rows:
        if not send(f"M1 تنبيه: {row['event']} {row['status']}\n{row['detail']}\n{row['created_at']}", transport=transport):
            break
        with connection() as c:
            c.execute("UPDATE alert_channel SET cursor=? WHERE id=1", (row["id"],))
        sent += 1
    return sent
