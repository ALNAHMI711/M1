"""Structural guard: no code may reach an order sink except through the gateway."""
import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"

# sink -> the only modules allowed to name it (besides the one defining it)
SINKS = {
    "submit_paper_order": {"paper", "execution_gateway"},
    "submit_reserved_spot_testnet_order": {"testnet_submission", "execution_gateway"},
    "reserve_spot_testnet_order_intent": {"store", "execution_gateway"},
    "_submit_testnet_exit": {"binance_spot"},
    "submit_testnet_order": {"binance_spot", "testnet_submission"},
    "_ORDER_SUBMISSION_CAPABILITY": {"binance_spot"},
}


def names_in(path: Path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Name):
            yield node.id
        elif isinstance(node, ast.Attribute):
            owner = node.value.id if isinstance(node.value, ast.Name) else None
            # execution_gateway.submit_testnet_order is the gateway itself.
            if owner != "execution_gateway":
                yield node.attr
        elif isinstance(node, ast.alias):
            yield node.name
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


def test_order_sinks_are_only_reachable_through_the_gateway():
    offenders = []
    for path in APP.rglob("*.py"):
        found = set(names_in(path))
        for sink, allowed in SINKS.items():
            if sink in found and path.stem not in allowed:
                offenders.append(f"{path.stem} -> {sink}")
    assert not offenders


def test_only_the_spot_client_can_post_orders():
    for path in APP.rglob("*.py"):
        if path.stem != "binance_spot":
            assert "/api/v3/order" not in path.read_text(encoding="utf-8"), path.name


def test_routes_do_not_send_orders_themselves():
    source = (APP / "main.py").read_text(encoding="utf-8")
    assert "client.submit_testnet_order" not in source


def test_ai_and_alert_modules_cannot_trade():
    for name in ("ai_providers", "alerts", "outbound", "platform_admin"):
        source = (APP / f"{name}.py").read_text(encoding="utf-8")
        for forbidden in ("execution_gateway", "binance_spot", "testnet_submission", "paper", "set_risk_limits"):
            assert f"import {forbidden}" not in source and f"from .{forbidden}" not in source, (name, forbidden)


def test_no_module_reads_exchange_credentials_from_the_environment():
    for path in APP.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "BINANCE_API_KEY" not in text and "BINANCE_API_SECRET" not in text, path.name
