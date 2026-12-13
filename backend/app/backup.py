"""Encrypted, consistent backups of the SQLite store, and safe restore.

    python -m app.backup create|list|check|run
    python -m app.backup restore <file> [--force]

The backup key (M1_BACKUP_KEY_FILE) is separate from the Testnet credential key
and neither is stored inside a backup. Keep copies of both off the server.
"""
from __future__ import annotations

import argparse
import os
import secrets
import signal
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .store import database_path
from .testnet_settings import load_master_key

MAGIC = b"M1BKP1"
PATTERN = "m1-*.m1bk"


class BackupError(RuntimeError):
    pass


def _key() -> bytes:
    path = os.getenv("M1_BACKUP_KEY_FILE", "")
    if not path:
        raise BackupError("backup_key_file_not_configured")
    try:
        return load_master_key(path)
    except RuntimeError as exc:
        raise BackupError(str(exc).replace("testnet_encryption_key", "backup_key")) from None


def backup_directory() -> Path:
    return Path(os.getenv("M1_BACKUP_DIR", "/backups"))


def list_backups(directory: Path | None = None) -> list[Path]:
    return sorted((directory or backup_directory()).glob(PATTERN))


def _check_integrity(path: Path) -> None:
    try:
        with closing(sqlite3.connect(path)) as conn:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupError("database_integrity_check_failed")
    except sqlite3.DatabaseError:
        raise BackupError("database_integrity_check_failed") from None


def _write_private(path: Path, data: bytes) -> None:
    """Atomically create a 0600 file."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".partial-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def create_backup(*, keep: int | None = None) -> Path:
    key = _key()
    source = Path(database_path())
    if not source.is_file():
        raise BackupError("database_not_found")
    directory = backup_directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    keep = int(os.getenv("M1_BACKUP_KEEP", "14")) if keep is None else keep
    if keep < 1:
        raise BackupError("backup_retention_invalid")
    with tempfile.TemporaryDirectory(dir=directory, prefix=".work-") as work:
        snapshot = Path(work) / "snapshot.sqlite3"
        # The online backup API gives a consistent copy while the app writes.
        with closing(sqlite3.connect(source, timeout=30)) as live, closing(sqlite3.connect(snapshot)) as copy:
            live.backup(copy)
        _check_integrity(snapshot)
        nonce = secrets.token_bytes(12)
        sealed = MAGIC + nonce + AESGCM(key).encrypt(nonce, snapshot.read_bytes(), MAGIC)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target = directory / f"m1-{stamp}.m1bk"
    _write_private(target, sealed)
    for old in list_backups(directory)[:-keep]:
        old.unlink()
    return target


def _quarantine_restored_state(path: Path) -> None:
    """A backup is older than reality: require a human before any new order.

    Orders sent after the snapshot are missing from it and revoked sessions would
    come back, so stop trading, deactivate Testnet and end every session.
    """
    with closing(sqlite3.connect(path)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        with conn:
            conn.execute("CREATE TABLE IF NOT EXISTS operational_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute(
                "INSERT INTO operational_settings VALUES ('kill_switch','true') "
                "ON CONFLICT(key) DO UPDATE SET value='true'"
            )
            if "auth_sessions" in tables:
                conn.execute("UPDATE auth_sessions SET revoked=1")
            if "app_settings" in tables:
                conn.execute("UPDATE app_settings SET enabled=0, manual_approval=0")


def restore_backup(backup: Path, *, force: bool = False) -> Path:
    """Restore while the backend is stopped."""
    key = _key()
    data = Path(backup).read_bytes()
    header = len(MAGIC) + 12
    if not data.startswith(MAGIC) or len(data) <= header:
        raise BackupError("backup_format_invalid")
    try:
        plain = AESGCM(key).decrypt(data[len(MAGIC):header], data[header:], MAGIC)
    except InvalidTag:
        raise BackupError("backup_key_wrong_or_file_damaged") from None
    target = Path(database_path())
    if target.exists() and not force:
        raise BackupError("database_exists_use_force")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged = target.with_name(target.name + ".restoring")
    _write_private(staged, plain)
    try:
        _check_integrity(staged)
        _quarantine_restored_state(staged)
        if target.exists():
            os.replace(target, target.with_name(f"{target.name}.before-restore-{int(time.time())}"))
        # A WAL left by the replaced database must never be applied to this one.
        for suffix in ("-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)
    return target


def latest_age_seconds() -> float | None:
    backups = list_backups()
    return time.time() - backups[-1].stat().st_mtime if backups else None


def run_forever(interval: int, stop: threading.Event) -> None:
    while not stop.is_set():
        delay = interval
        try:
            print(f"backup_created {create_backup().name}", flush=True)
        except (BackupError, OSError, sqlite3.Error) as exc:
            print(f"backup_failed {exc}", file=sys.stderr, flush=True)
            delay = min(interval, 60)
        stop.wait(delay)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.backup")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    commands.add_parser("list")
    commands.add_parser("run")
    check = commands.add_parser("check")
    check.add_argument("--max-age", type=int, default=90000)
    restore = commands.add_parser("restore")
    restore.add_argument("file", type=Path)
    restore.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            print(create_backup())
        elif args.command == "list":
            print(*list_backups(), sep="\n")
        elif args.command == "check":
            age = latest_age_seconds()
            if age is None or age > args.max_age:
                raise BackupError("backup_missing_or_stale")
        elif args.command == "restore":
            print(restore_backup(args.file, force=args.force))
            print("Kill switch is ON and Testnet is deactivated. Reconcile orders before enabling.")
        else:
            interval = int(os.getenv("M1_BACKUP_INTERVAL_SECONDS", "86400"))
            if interval < 60:
                raise BackupError("backup_interval_too_short")
            stop = threading.Event()
            for number in (signal.SIGTERM, signal.SIGINT):
                signal.signal(number, lambda *_: stop.set())
            run_forever(interval, stop)
    except (BackupError, OSError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
