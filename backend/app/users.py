"""Stored accounts and roles. The environment bootstrap admin stays separate."""
from __future__ import annotations

import re

from .auth import ROLE_SCOPES, password_hash
from .operations import get_user, operational_connection, save_user

MIN_PASSWORD = 12


class UserError(ValueError):
    pass


def list_users() -> list[dict]:
    with operational_connection() as c:
        rows = c.execute("SELECT username,role,enabled FROM auth_users ORDER BY username").fetchall()
    return [{"username": r["username"], "role": r["role"], "enabled": bool(r["enabled"])} for r in rows]


def upsert_user(*, username: str, role: str, enabled: bool, password: str | None, actor: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,40}", username) or role not in ROLE_SCOPES:
        raise UserError("invalid_user")
    # Prevents locking yourself out or silently changing your own authority.
    if username == actor and (role != "ADMIN" or not enabled):
        raise UserError("cannot_demote_or_disable_yourself")
    if password is not None:
        if not MIN_PASSWORD <= len(password) <= 128:
            raise UserError("password_must_be_12_to_128_characters")
        hashed = password_hash.hash(password)
    else:
        existing = get_user(username)
        if existing is None:
            raise UserError("password_required")
        hashed = existing["password_hash"]
    save_user(username, hashed, role, enabled=enabled)  # also revokes sessions
    with operational_connection() as c:
        c.execute("INSERT INTO execution_audit(event,status,detail,created_at) "
                  "VALUES('USER_SAVED',?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                  (role, f"actor:{actor};user:{username};enabled:{enabled}"))
    return {"username": username, "role": role, "enabled": enabled}
