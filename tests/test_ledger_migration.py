"""FR-03 老库 request_ledger 主键迁移：一致性备份、全量归并、额度零变化、幂等。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from server import store


def _recent_iso(days: int = 1) -> str:
    """S4 默认 3 天保留期内的 UTC 时间戳，避免启动清理删除迁移测试样本。"""
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _create_legacy_db(db_path) -> dict:
    """构造旧结构 request_ledger（仅 request_id 主键）的完整老库。"""
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE license_keys (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                key_hash    TEXT NOT NULL UNIQUE,
                label       TEXT NOT NULL DEFAULT '',
                issued_at   TEXT NOT NULL,
                expires_at  TEXT NOT NULL,
                quota       INTEGER NOT NULL,
                used        INTEGER NOT NULL DEFAULT 0,
                revoked     INTEGER NOT NULL DEFAULT 0,
                token_quota INTEGER NOT NULL DEFAULT 0,
                tokens_used INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        con.execute(
            """
            CREATE TABLE usage_logs (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                key_hash     TEXT NOT NULL,
                ts           TEXT NOT NULL,
                image_count  INTEGER NOT NULL DEFAULT 0,
                latency_ms   INTEGER,
                status       TEXT NOT NULL,
                error_type   TEXT
            )
            """
        )
        con.execute(
            """
            CREATE TABLE request_ledger (
                request_id TEXT PRIMARY KEY,
                key_hash   TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        key_rows = [
            (
                "a" * 64,
                "legacy-a",
                "2026-01-01T00:00:00+00:00",
                "2099-01-01T00:00:00+00:00",
                30,
                4,
                0,
                500,
                120,
            ),
            (
                "b" * 64,
                "legacy-b",
                "2026-02-01T00:00:00+00:00",
                "2098-01-01T00:00:00+00:00",
                50,
                9,
                1,
                0,
                77,
            ),
        ]
        con.executemany(
            "INSERT INTO license_keys"
            "(key_hash, label, issued_at, expires_at, quota, used, revoked, "
            "token_quota, tokens_used) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            key_rows,
        )
        con.execute(
            "INSERT INTO usage_logs (key_hash, ts, status) VALUES (?, ?, ?)",
            ("a" * 64, _recent_iso(1), "success"),
        )
        ledger_rows = [
            ("req-1", "a" * 64, _recent_iso(1)),
            ("req-2", "a" * 64, _recent_iso(1)),
            ("req-3", "b" * 64, _recent_iso(2)),
        ]
        con.executemany(
            "INSERT INTO request_ledger (request_id, key_hash, created_at) "
            "VALUES (?, ?, ?)",
            ledger_rows,
        )
        con.commit()
        return {
            "license_keys": key_rows,
            "ledger": ledger_rows,
        }
    finally:
        con.close()


def test_legacy_ledger_pk_migrates_safely(tmp_path, monkeypatch):
    """旧库升级为 (key_hash, request_id)：备份、全量归并、额度字段零变化、幂等。"""
    db_path = tmp_path / "legacy.db"
    before = _create_legacy_db(db_path)
    monkeypatch.setenv("SERVER_DB_PATH", str(db_path))

    store.init_db()

    backups = list(tmp_path.glob("legacy.db.bak-ledger-*.db"))
    assert len(backups) == 1
    backup = backups[0]
    assert backup.parent == db_path.parent

    # 备份为迁移前的一致性快照，可据此回滚。
    bcon = sqlite3.connect(str(backup))
    try:
        backup_pk = [
            row[1]
            for row in bcon.execute("PRAGMA table_info(request_ledger)").fetchall()
            if row[5] > 0
        ]
        assert backup_pk == ["request_id"]
        assert bcon.execute("SELECT COUNT(*) FROM request_ledger").fetchone()[0] == 3
        assert bcon.execute("SELECT COUNT(*) FROM license_keys").fetchone()[0] == 2
    finally:
        bcon.close()

    con = sqlite3.connect(str(db_path))
    try:
        pk_cols = [
            row[1]
            for row in con.execute("PRAGMA table_info(request_ledger)").fetchall()
            if row[5] > 0
        ]
        assert set(pk_cols) == {"key_hash", "request_id"}
        ddl = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='request_ledger'"
        ).fetchone()[0]
        assert "PRIMARY KEY (key_hash, request_id)" in ddl

        # D-02=A：旧 ledger 行全量归并保留，不丢任何记录。
        rows = con.execute(
            "SELECT request_id, key_hash, created_at FROM request_ledger "
            "ORDER BY request_id"
        ).fetchall()
        assert rows == sorted(before["ledger"], key=lambda r: r[0])

        # license_keys 全部字段（含 quota/used/token_quota/tokens_used/revoked/expires_at）零变化。
        keys = con.execute(
            "SELECT key_hash, label, issued_at, expires_at, quota, used, revoked, "
            "token_quota, tokens_used FROM license_keys ORDER BY key_hash"
        ).fetchall()
        assert keys == sorted(before["license_keys"], key=lambda r: r[0])
        assert con.execute("SELECT COUNT(*) FROM usage_logs").fetchone()[0] == 1
        assert (
            con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' "
                "AND name='idx_request_ledger_created_at'"
            ).fetchone()
            is not None
        )
    finally:
        con.close()

    # 再次 init_db 幂等：不重复备份、不报错、数据不变。
    store.init_db()
    assert len(list(tmp_path.glob("legacy.db.bak-ledger-*.db"))) == 1
    con = sqlite3.connect(str(db_path))
    try:
        assert con.execute("SELECT COUNT(*) FROM request_ledger").fetchone()[0] == 3
        assert con.execute("SELECT COUNT(*) FROM license_keys").fetchone()[0] == 2
    finally:
        con.close()

    # 迁移后按复合主键判重：同租户命中，跨租户可独立占位。
    assert store.claim_request("a" * 64, "req-1") is False
    assert store.claim_request("b" * 64, "req-1") is True
    assert store.request_recorded("a" * 64, "req-1") is True
    assert store.request_recorded("b" * 64, "req-2") is False


def test_fresh_db_no_backup(tmp_path, monkeypatch):
    """新库直接创建复合主键，不产生迁移备份。"""
    db_path = tmp_path / "fresh.db"
    monkeypatch.setenv("SERVER_DB_PATH", str(db_path))
    store.init_db()
    store.init_db()
    assert list(tmp_path.glob("fresh.db.bak-ledger-*.db")) == []
    con = sqlite3.connect(str(db_path))
    try:
        ddl = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='request_ledger'"
        ).fetchone()[0]
        assert "PRIMARY KEY (key_hash, request_id)" in ddl
    finally:
        con.close()
