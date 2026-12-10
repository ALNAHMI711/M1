import base64
import os
import shutil
import sqlite3

import pytest

from app import backup, store
from app.operations import kill_switch_active, save_session, save_user, session_active
from app.testnet_settings import (
    apply_migrations, get_settings, load_credentials_for_testnet, save_credentials,
)


def key_file(path):
    path.write_text(base64.b64encode(os.urandom(32)).decode(), encoding="ascii")
    path.chmod(0o600)
    return path


@pytest.fixture()
def environment(monkeypatch, tmp_path):
    monkeypatch.setenv("M1_DB_PATH", str(tmp_path / "server" / "m1.sqlite3"))
    monkeypatch.setenv("M1_BACKUP_DIR", str(tmp_path / "offsite"))
    monkeypatch.setenv("M1_BACKUP_KEY_FILE", str(key_file(tmp_path / "backup.key")))
    apply_migrations()
    save_user("admin", "stored-hash", "ADMIN")
    save_session("session-1", "admin", "ADMIN", 4_000_000_000)
    save_credentials(api_key="synthetic-key", api_secret="synthetic-secret", actor="admin")
    with store.connection() as conn:
        conn.execute("UPDATE app_settings SET enabled=1, manual_approval=1")
    return tmp_path


def test_restore_after_losing_the_server_recovers_encrypted_credentials(environment):
    made = backup.create_backup()
    assert made.stat().st_mode & 0o777 == 0o600
    assert b"SQLite format" not in made.read_bytes()
    shutil.rmtree(environment / "server")
    backup.restore_backup(made)
    assert load_credentials_for_testnet() == ("synthetic-key", "synthetic-secret")
    # A restored server never resumes trading or old sessions on its own.
    assert kill_switch_active()
    assert get_settings()["enabled"] is False
    assert not session_active("session-1", "admin", "ADMIN")


def test_credentials_stay_unreadable_without_the_credential_key(environment, monkeypatch):
    made = backup.create_backup()
    shutil.rmtree(environment / "server")
    backup.restore_backup(made)
    monkeypatch.setenv("M1_TESTNET_ENCRYPTION_KEY_FILE", str(key_file(environment / "other.key")))
    with pytest.raises(RuntimeError, match="credential_decryption_failed"):
        load_credentials_for_testnet()


def test_wrong_key_or_damaged_file_changes_nothing(environment, monkeypatch):
    made = backup.create_backup()
    damaged = environment / "damaged.m1bk"
    damaged.write_bytes(made.read_bytes()[:-1] + b"\x00")
    with pytest.raises(backup.BackupError, match="wrong_or_file_damaged"):
        backup.restore_backup(damaged, force=True)
    monkeypatch.setenv("M1_BACKUP_KEY_FILE", str(key_file(environment / "wrong.key")))
    with pytest.raises(backup.BackupError, match="wrong_or_file_damaged"):
        backup.restore_backup(made, force=True)
    assert not kill_switch_active()


def test_existing_database_needs_force_and_is_preserved(environment):
    made = backup.create_backup()
    with pytest.raises(backup.BackupError, match="use_force"):
        backup.restore_backup(made)
    target = backup.restore_backup(made, force=True)
    assert list(target.parent.glob("m1.sqlite3.before-restore-*"))


def test_snapshot_includes_uncheckpointed_wal_writes(environment):
    holder = sqlite3.connect(store.database_path())
    holder.execute("PRAGMA wal_autocheckpoint=0")
    holder.execute("CREATE TABLE marker(value TEXT)")
    holder.execute("INSERT INTO marker VALUES('latest')")
    holder.commit()
    made = backup.create_backup()
    holder.close()
    shutil.rmtree(environment / "server")
    target = backup.restore_backup(made)
    conn = sqlite3.connect(target)
    assert conn.execute("SELECT value FROM marker").fetchone()[0] == "latest"
    conn.close()


def test_retention_and_staleness(environment):
    for _ in range(4):
        backup.create_backup(keep=2)
    assert len(backup.list_backups()) == 2
    assert backup.main(["check"]) == 0
    assert backup.main(["check", "--max-age", "-1"]) == 1


def test_missing_key_is_a_clear_failure(environment, monkeypatch):
    monkeypatch.delenv("M1_BACKUP_KEY_FILE")
    with pytest.raises(backup.BackupError, match="not_configured"):
        backup.create_backup()
    assert backup.list_backups() == []
