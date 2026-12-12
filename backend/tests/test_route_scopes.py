"""Every scope a route demands must exist, or the route is unreachable for everyone."""
import ast
import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"


def declared_scopes():
    tree = ast.parse((APP / "auth.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "SCOPES":
            return {k.value for k in node.value.keys}
    raise AssertionError("SCOPES not found")


def test_all_route_scopes_exist():
    known = declared_scopes()
    used = set()
    for path in APP.glob("*.py"):
        for group in re.findall(r"scopes\s*=\s*\[([^\]]*)\]", path.read_text(encoding="utf-8")):
            used |= set(re.findall(r"\"([^\"]+)\"", group))
    assert used and used <= known, used - known


def test_dashboard_is_served_and_proxied():
    assert 'dir="rtl"' in (APP / "templates" / "dashboard.html").read_text(encoding="utf-8")
    caddy = (APP.parents[1] / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert "/admin /admin/*" in caddy
