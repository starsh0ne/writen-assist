"""密钥生命周期：额度用尽 30 天自动删除、历史回填、物理删除与续费。"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from server import app as app_module
from server import auth, config, store

os.environ.setdefault("SERVER_NO_BROWSER", "1")

ADMIN_TOKEN = "lifecycle-admin-token"
ADMIN_HEADERS = {"X-Admin-Token": ADMIN_TOKEN}


def _iso_days_ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _join_cleanup_threads() -> None:
    for thread in threading.enumerate():
        if thread.name == "store-cleanup" and thread is not threading.current_thread():
            thread.join(timeout=5)


def _db_execute(db_path, sql: str, params: tuple = ()) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        with con:
            con.execute(sql, params)
    finally:
        con.close()


def _db_query(db_path, sql: str, params: tuple = ()):
    con = sqlite3.connect(str(db_path))
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("SERVER_LOG_RETENTION_DAYS", "3")
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    monkeypatch.setenv("SERVER_ADMIN_TOKEN", ADMIN_TOKEN)
    _join_cleanup_threads()
    store.init_db()
    _join_cleanup_threads()
    return tmp_path / "server.db"


@pytest.fixture
def client(db_path):
    with TestClient(app_module.app, base_url="http://127.0.0.1:29371") as c:
        yield c


def _issue(client, *, quota: int = 10, token_quota: int = 0, label: str = "life"):
    resp = client.post(
        "/admin/keys",
        headers=ADMIN_HEADERS,
        json={"label": label, "days": 7, "quota": quota, "token_quota": token_quota},
    )
    assert resp.status_code == 200
    body = resp.json()
    return body["license_key"], auth.hash_key(body["license_key"]), body["key_prefix"]


# ---------------------------------------------------------------------------
# 1. 配置默认值与环境变量回落
# ---------------------------------------------------------------------------


def test_exhausted_retention_config(monkeypatch):
    monkeypatch.delenv("SERVER_EXHAUSTED_KEY_RETENTION_DAYS", raising=False)
    assert config.DEFAULT_EXHAUSTED_KEY_RETENTION_DAYS == 30
    assert config.get_exhausted_key_retention_days() == 30
    monkeypatch.setenv("SERVER_EXHAUSTED_KEY_RETENTION_DAYS", "7")
    assert config.get_exhausted_key_retention_days() == 7
    for bad in ("", "invalid", "0", "-3"):
        monkeypatch.setenv("SERVER_EXHAUSTED_KEY_RETENTION_DAYS", bad)
        assert config.get_exhausted_key_retention_days() == 30


# ---------------------------------------------------------------------------
# 2. 次数用尽 / Token 用尽均原子写入 exhausted_at，任一用尽即计时
# ---------------------------------------------------------------------------


def test_quota_exhaustion_writes_exhausted_at(db_path):
    plain = auth.issue_key("quota-life", 7, 3, 0)
    digest = auth.hash_key(plain)
    assert store.find_by_hash(digest)["exhausted_at"] is None

    assert store.consume_quota(digest) is True
    assert store.consume_quota(digest) is True
    assert store.find_by_hash(digest)["exhausted_at"] is None
    assert store.consume_quota(digest) is True
    stamp = store.find_by_hash(digest)["exhausted_at"]
    assert stamp and stamp.startswith("20")
    # 已用尽后不可再扣费，时间戳保持不变
    assert store.consume_quota(digest) is False
    assert store.find_by_hash(digest)["exhausted_at"] == stamp
    assert auth.verify_key(plain) == (False, {}, auth.REASON_QUOTA_EXHAUSTED)


def test_token_exhaustion_writes_exhausted_at(db_path):
    plain = auth.issue_key("token-life", 7, 100, 500)
    digest = auth.hash_key(plain)
    assert store.add_tokens(digest, 499) is True
    assert store.find_by_hash(digest)["exhausted_at"] is None
    assert store.add_tokens(digest, 1) is True
    stamp = store.find_by_hash(digest)["exhausted_at"]
    assert stamp and stamp.startswith("20")
    # 次数仍有余量但 Token 已用尽，不影响倒计时；再次累加也不改写时间戳
    assert store.find_by_hash(digest)["used"] == 0
    assert store.add_tokens(digest, 10) is True
    assert store.find_by_hash(digest)["exhausted_at"] == stamp
    assert auth.verify_key(plain) == (False, {}, auth.REASON_TOKEN_QUOTA_EXHAUSTED)


# ---------------------------------------------------------------------------
# 3. 29 天不删 / 31 天删、LIMIT 1000 分批、后台清理、未用尽永不被删
# ---------------------------------------------------------------------------


def test_cleanup_exhausted_keys_29_vs_31_days_and_batch(db_path, monkeypatch):
    d29 = auth.issue_key("d29", 7, 1, 0)
    d31 = auth.issue_key("d31", 7, 1, 0)
    active = auth.issue_key("active", 7, 100, 0)
    h29, h31, h_active = (auth.hash_key(k) for k in (d29, d31, active))
    store.consume_quota(h29)
    store.consume_quota(h31)
    store.consume_quota(h_active)
    _db_execute(db_path, "UPDATE license_keys SET exhausted_at=? WHERE key_hash=?", (_iso_days_ago(29), h29))
    _db_execute(db_path, "UPDATE license_keys SET exhausted_at=? WHERE key_hash=?", (_iso_days_ago(31), h31))
    # S4 数据不受本清理影响
    store.log_usage(h31, status="success", ts=_iso_days_ago(40))
    store.claim_request(h31, "keep-ledger")

    assert store.cleanup_exhausted_keys() == 1
    assert store.find_by_hash(h31) is None
    assert store.find_by_hash(h29)["exhausted_at"] is not None
    assert store.find_by_hash(h_active)["exhausted_at"] is None
    assert auth.verify_identity(d29)[0] is True
    assert auth.verify_identity(active)[0] is True
    assert auth.verify_key(active)[0] is True
    assert len(_db_query(db_path, "SELECT 1 FROM usage_logs")) == 1
    assert len(_db_query(db_path, "SELECT 1 FROM request_ledger")) == 1

    # LIMIT 1000 分批删除超 30 天行，未满 30 天与未用尽行保留
    con = sqlite3.connect(str(db_path))
    try:
        con.executemany(
            "INSERT INTO license_keys(key_hash, label, issued_at, expires_at, quota, used, "
            "revoked, token_quota, tokens_used, exhausted_at) VALUES (?, ?, ?, ?, 1, 1, 0, 0, 0, ?)",
            [
                (f"{i:064x}", f"old-{i}", _iso_days_ago(60), "2099-01-01T00:00:00+00:00", _iso_days_ago(31))
                for i in range(1005)
            ],
        )
        con.commit()
    finally:
        con.close()
    traced: list[str] = []
    original_connect = store._connect

    def _traced_connect():
        conn = original_connect()
        conn.set_trace_callback(traced.append)
        return conn

    monkeypatch.setattr(store, "_connect", _traced_connect)
    removed = store.cleanup_exhausted_keys()
    assert removed == 1005
    batch_deletes = [sql for sql in traced if sql.startswith("DELETE FROM license_keys")]
    assert len(batch_deletes) == 2
    assert all("LIMIT 1000" in sql for sql in batch_deletes)
    assert store.find_by_hash(h29) is not None
    assert store.find_by_hash(h_active) is not None


def test_background_cleanup_triggers_exhausted_cleanup(db_path, monkeypatch):
    plain = auth.issue_key("bg-clean", 7, 1, 0)
    digest = auth.hash_key(plain)
    store.consume_quota(digest)
    _db_execute(db_path, "UPDATE license_keys SET exhausted_at=? WHERE key_hash=?", (_iso_days_ago(31), digest))
    store.log_usage(digest, status="success", ts=_iso_days_ago(40))

    calls: list[str] = []
    orig_expired = store.cleanup_expired_records
    orig_exhausted = store.cleanup_exhausted_keys

    def _expired(*args, **kwargs):
        calls.append("expired")
        return orig_expired(*args, **kwargs)

    def _exhausted(*args, **kwargs):
        calls.append("exhausted")
        return orig_exhausted(*args, **kwargs)

    monkeypatch.setattr(store, "cleanup_expired_records", _expired)
    monkeypatch.setattr(store, "cleanup_exhausted_keys", _exhausted)
    thread = store.trigger_cleanup_async(3, delay_seconds=0)
    assert thread is not None
    thread.join(timeout=5)
    assert calls == ["expired", "exhausted"]
    assert store.find_by_hash(digest) is None
    assert len(_db_query(db_path, "SELECT 1 FROM usage_logs")) == 0  # S4 同批清日志


def test_exhausted_cleanup_unaffected_by_log_retention_disabled(tmp_path, monkeypatch):
    """SERVER_LOG_RETENTION_DAYS=0 仅关闭日志清理，三种调度仍删除 31 天用尽密钥。"""
    db_path = tmp_path / "server.db"
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("SERVER_LOG_RETENTION_DAYS", "0")
    monkeypatch.setenv("SERVER_CLEANUP_EVERY_N_WRITES", "2")
    monkeypatch.setenv("SERVER_CLEANUP_INTERVAL_MINUTES", "30")
    monkeypatch.setenv("SERVER_DB_PATH", str(db_path))
    _join_cleanup_threads()
    store.init_db()
    _join_cleanup_threads()

    def _reset_state():
        with store._CLEANUP_LOCK:
            store._cleanup_state["writes"] = 0
            store._cleanup_state["last_cleanup"] = time.monotonic()
            store._cleanup_state["running"] = False

    def _seed(tag: str) -> str:
        digest = tag.ljust(64, "0")
        con = sqlite3.connect(str(db_path))
        try:
            with con:
                con.execute(
                    "INSERT INTO license_keys(key_hash, label, issued_at, expires_at, quota, "
                    "used, revoked, token_quota, tokens_used, exhausted_at) "
                    "VALUES (?, ?, '2026-01-01T00:00:00+00:00', '2099-01-01T00:00:00+00:00', "
                    "1, 1, 0, 0, 0, ?)",
                    (digest, tag, _iso_days_ago(31)),
                )
                con.execute(
                    "INSERT INTO usage_logs(key_hash, ts, status) VALUES (?, ?, 'success')",
                    (digest, _iso_days_ago(4)),
                )
                con.execute(
                    "INSERT INTO request_ledger(request_id, key_hash, created_at) VALUES (?, ?, ?)",
                    (f"req-{tag}", digest, _iso_days_ago(4)),
                )
        finally:
            con.close()
        return digest

    def _assert_logs_kept(count: int) -> None:
        assert len(_db_query(db_path, "SELECT 1 FROM usage_logs")) == count
        assert len(_db_query(db_path, "SELECT 1 FROM request_ledger")) == count

    # ① init_db() 启动即刻调度
    h_startup = _seed("a" * 8)
    _reset_state()
    store.init_db()
    _join_cleanup_threads()
    assert store.find_by_hash(h_startup) is None
    _assert_logs_kept(1)

    # ② trigger_cleanup_async() 显式调度
    h_async = _seed("b" * 8)
    _reset_state()
    thread = store.trigger_cleanup_async()
    assert thread is not None
    thread.join(timeout=5)
    assert store.find_by_hash(h_async) is None
    _assert_logs_kept(2)

    # ③ note_write() 写入计数触发
    h_write = _seed("c" * 8)
    _reset_state()
    store.note_write()
    store.note_write()
    _join_cleanup_threads()
    assert store.find_by_hash(h_write) is None
    _assert_logs_kept(3)


# ---------------------------------------------------------------------------
# 4. 历史已用尽密钥按最后 success 时间回填（构造旧库补列场景）
# ---------------------------------------------------------------------------


def _create_legacy_exhausted_db(db_path) -> dict[str, str]:
    now = datetime.now(timezone.utc)
    days_ago = lambda days: (now - timedelta(days=days)).isoformat()
    expected = {"5d": days_ago(5), "35d": days_ago(35), "31d": days_ago(31)}
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE license_keys ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, key_hash TEXT NOT NULL UNIQUE, "
            "label TEXT NOT NULL DEFAULT '', issued_at TEXT NOT NULL, "
            "expires_at TEXT NOT NULL, quota INTEGER NOT NULL, "
            "used INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0, "
            "token_quota INTEGER NOT NULL DEFAULT 0, tokens_used INTEGER NOT NULL DEFAULT 0)"
        )
        con.execute(
            "CREATE TABLE usage_logs ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, key_hash TEXT NOT NULL, ts TEXT NOT NULL, "
            "image_count INTEGER NOT NULL DEFAULT 0, latency_ms INTEGER, "
            "status TEXT NOT NULL, error_type TEXT)"
        )
        rows = [
            ("a" * 64, "last-success-recent", days_ago(60), 10, 10, 0, 0, 0),
            ("b" * 64, "last-success-old", days_ago(60), 10, 10, 0, 0, 0),
            ("c" * 64, "no-success", expected["31d"], 10, 10, 0, 0, 0),
            ("d" * 64, "not-exhausted", days_ago(60), 10, 3, 0, 0, 0),
        ]
        con.executemany(
            "INSERT INTO license_keys(key_hash, label, issued_at, expires_at, quota, used, "
            "revoked, token_quota, tokens_used) VALUES (?, ?, ?, '2099-01-01T00:00:00+00:00', ?, ?, ?, ?, ?)",
            rows,
        )
        logs = [
            ("a" * 64, days_ago(40), "success"),
            ("a" * 64, expected["5d"], "success"),
            ("a" * 64, days_ago(1), "fail"),
            ("b" * 64, days_ago(45), "success"),
            ("b" * 64, expected["35d"], "success"),
            ("b" * 64, days_ago(1), "fail"),
            ("c" * 64, days_ago(1), "fail"),
        ]
        con.executemany(
            "INSERT INTO usage_logs(key_hash, ts, status) VALUES (?, ?, ?)", logs
        )
        con.commit()
    finally:
        con.close()
    return expected


def test_backfill_exhausted_at_from_legacy_db(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    expected = _create_legacy_exhausted_db(db_path)
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("SERVER_DB_PATH", str(db_path))
    monkeypatch.setenv("SERVER_ADMIN_TOKEN", ADMIN_TOKEN)
    # 隔离后台调度以便直接观察回填值；随后恢复调度验证首次清理
    orig_trigger = store.trigger_cleanup_async
    monkeypatch.setattr(store, "trigger_cleanup_async", lambda *a, **k: None)

    store.init_db()
    backups = list(tmp_path.glob("legacy.db.bak-ledger-*.db"))
    assert len(backups) == 1
    # 备份是迁移前一致性快照：无 exhausted_at 列
    bcon = sqlite3.connect(str(backups[0]))
    try:
        assert "exhausted_at" not in {r[1] for r in bcon.execute("PRAGMA table_info(license_keys)")}
    finally:
        bcon.close()

    got = dict(
        _db_query(db_path, "SELECT label, exhausted_at FROM license_keys")
    )
    assert got["last-success-recent"] == expected["5d"]
    assert got["last-success-old"] == expected["35d"]
    assert got["no-success"] == expected["31d"]
    assert got["not-exhausted"] is None

    # 幂等 init_db：不重复备份，回填结果不被改动
    store.init_db()
    assert len(list(tmp_path.glob("legacy.db.bak-ledger-*.db"))) == 1
    assert dict(_db_query(db_path, "SELECT label, exhausted_at FROM license_keys")) == got

    # 回填后按 30 天规则首次清理：超 30 天的删除，不足 30 天与未用尽保留
    monkeypatch.setattr(store, "trigger_cleanup_async", orig_trigger)
    thread = store.trigger_cleanup_async()
    assert thread is not None
    thread.join(timeout=5)
    assert {r[0] for r in _db_query(db_path, "SELECT label FROM license_keys")} == {
        "last-success-recent",
        "not-exhausted",
    }


def test_backup_failure_aborts_migration_without_touching_db(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    _create_legacy_exhausted_db(db_path)
    monkeypatch.setenv("SERVER_DB_PATH", str(db_path))

    def _fail_backup(_conn):
        raise OSError("backup denied")

    monkeypatch.setattr(store, "_backup_db_before_ledger_migration", _fail_backup)
    with pytest.raises(OSError, match="backup denied"):
        store.init_db()
    # 原库结构未变，无备份残留
    assert "exhausted_at" not in {r[1] for r in _db_query(db_path, "PRAGMA table_info(license_keys)")}
    assert list(tmp_path.glob("legacy.db.bak-ledger-*.db")) == []


# ---------------------------------------------------------------------------
# 5. 续费：清空 exhausted_at / 保留 / token_quota=0 不限 / 上限 / 三重防护
# ---------------------------------------------------------------------------


def test_renew_clears_exhausted_at_and_restores_key(client, db_path):
    plain, digest, prefix = _issue(client, quota=3, token_quota=5)
    store.consume_quota(digest)
    store.consume_quota(digest)
    store.consume_quota(digest)
    assert store.find_by_hash(digest)["exhausted_at"] is not None
    assert auth.verify_key(plain) == (False, {}, auth.REASON_QUOTA_EXHAUSTED)

    resp = client.post(
        "/admin/keys/renew",
        headers=ADMIN_HEADERS,
        json={"key_prefix": prefix, "add_quota": 2, "add_token_quota": 0},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "quota": 5, "token_quota": 5}
    assert store.find_by_hash(digest)["exhausted_at"] is None
    assert auth.verify_key(plain)[0] is True
    # 用尽倒计时已清空，即使很久以后也不会被清理
    assert store.cleanup_exhausted_keys() == 0
    assert store.find_by_hash(digest) is not None
    listed = client.get("/admin/keys", headers=ADMIN_HEADERS).json()["keys"]
    item = [k for k in listed if k["key_prefix"] == prefix][0]
    assert item["exhausted_at"] is None
    assert item["status"] == "active"


def test_renew_keeps_exhausted_at_when_still_exhausted(client, db_path):
    plain, digest, prefix = _issue(client, quota=10, token_quota=100)
    assert store.add_tokens(digest, 100) is True
    stamp = store.find_by_hash(digest)["exhausted_at"]
    assert stamp is not None

    # 仅加次数额度，Token 仍用尽 -> exhausted_at 保留
    resp = client.post(
        "/admin/keys/renew",
        headers=ADMIN_HEADERS,
        json={"key_prefix": prefix, "add_quota": 5, "add_token_quota": 0},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "quota": 15, "token_quota": 100}
    assert store.find_by_hash(digest)["exhausted_at"] == stamp
    assert auth.verify_key(plain) == (False, {}, auth.REASON_TOKEN_QUOTA_EXHAUSTED)

    _db_execute(db_path, "UPDATE license_keys SET exhausted_at=? WHERE key_hash=?", (_iso_days_ago(31), digest))
    assert store.cleanup_exhausted_keys() == 1
    assert store.find_by_hash(digest) is None


def test_renew_keeps_unlimited_token_quota(client):
    plain, digest, prefix = _issue(client, quota=2, token_quota=0)
    store.consume_quota(digest)
    store.consume_quota(digest)
    stamp = store.find_by_hash(digest)["exhausted_at"]
    assert stamp is not None

    resp = client.post(
        "/admin/keys/renew",
        headers=ADMIN_HEADERS,
        json={"key_prefix": prefix, "add_quota": 1, "add_token_quota": 500},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "quota": 3, "token_quota": 0}
    assert store.find_by_hash(digest)["exhausted_at"] is None
    assert auth.verify_key(plain)[0] is True


def test_renew_bounds_and_invalid_params(client):
    _, _, prefix = _issue(client, quota=10**7 - 1, token_quota=10**12 - 1)
    invalid = [
        {"key_prefix": prefix, "add_quota": 0},
        {"key_prefix": prefix, "add_quota": -1},
        {"key_prefix": prefix, "add_quota": 10**7 + 1},
        {"key_prefix": prefix, "add_quota": 1, "add_token_quota": -1},
        {"key_prefix": prefix, "add_quota": 1, "add_token_quota": 10**12 + 1},
        {"key_prefix": prefix, "add_quota": 2},  # 超总额上限 10^7
        {"key_prefix": prefix, "add_quota": 1, "add_token_quota": 2},  # 超 10^12
        {"key_prefix": "ABCDEF12", "add_quota": 1},
        {"key_prefix": "abcd_123", "add_quota": 1},
    ]
    for payload in invalid:
        assert client.post("/admin/keys/renew", headers=ADMIN_HEADERS, json=payload).status_code == 400

    ok = client.post(
        "/admin/keys/renew",
        headers=ADMIN_HEADERS,
        json={"key_prefix": prefix, "add_quota": 1, "add_token_quota": 1},
    )
    assert ok.status_code == 200
    assert ok.json() == {"ok": True, "quota": 10**7, "token_quota": 10**12}
    assert (
        client.post(
            "/admin/keys/renew",
            headers=ADMIN_HEADERS,
            json={"key_prefix": "00000000", "add_quota": 1},
        ).status_code
        == 404
    )


def test_renew_triple_guard_admin_token_host_and_cf_ray(client, db_path):
    _, _, prefix = _issue(client)
    payload = {"key_prefix": prefix, "add_quota": 1}
    for headers in ({}, {"X-Admin-Token": "wrong"}):
        resp = client.post("/admin/keys/renew", headers=headers, json=payload)
        assert resp.status_code == 401
        assert resp.json() == {"detail": "invalid_admin_token"}

    for host in ("evil.com", "LOCALHOST", "127.0.0.2", "[::1]:99999"):
        resp = client.post("/admin/keys/renew", headers={**ADMIN_HEADERS, "Host": host}, json=payload)
        assert resp.status_code == 404
        assert resp.json() == {"detail": "not_found"}
        assert resp.headers["cache-control"] == "no-store"

    edge = client.post(
        "/admin/keys/renew",
        headers={**ADMIN_HEADERS, "Cf-Ray": "8f1a2b3c4d5e6f70-SIN"},
        json=payload,
    )
    assert edge.status_code == 404
    assert edge.json() == {"detail": "not_found"}
    assert store.find_by_prefix(prefix)["quota"] == 10  # 全程未发生续费


# ---------------------------------------------------------------------------
# 6. 精确删除、%/_ 不误删、删除后 401 invalid_key、历史 revoked 兼容
# ---------------------------------------------------------------------------


def test_delete_by_prefix_exact_no_wildcard_and_invalidates(client, db_path):
    hashes = [
        "abcd1234" + "0" * 56,
        "abcd5678" + "1" * 56,
        "abce1234" + "2" * 56,
    ]
    for i, digest in enumerate(hashes):
        store.create_key(digest, f"life-{i}", "2099-01-01T00:00:00+00:00", 10)
        _db_execute(db_path, "INSERT INTO usage_logs(key_hash, ts, status) VALUES (?, ?, 'success')", (digest, _iso_days_ago(1)))

    assert store.delete_by_prefix("abcd%") is False
    assert store.delete_by_prefix("abcd_234") is False
    assert store.delete_by_prefix("%") is False
    assert store.delete_by_prefix("") is False
    assert all(store.find_by_hash(h) is not None for h in hashes)

    assert store.delete_by_prefix("abcd1234") is True
    assert store.find_by_hash(hashes[0]) is None
    assert store.find_by_hash(hashes[1]) is not None
    assert store.find_by_hash(hashes[2]) is not None
    assert len(_db_query(db_path, "SELECT 1 FROM usage_logs")) == 3  # 不删日志/ledger

    # HTTP 删除真实密钥：立即 invalid_key，列表不再含该前缀，不产生新 revoked
    plain, digest, prefix = _issue(client)
    assert client.post("/admin/keys/delete", headers=ADMIN_HEADERS, json={"key_prefix": prefix}).status_code == 200
    assert auth.verify_key(plain) == (False, {}, auth.REASON_INVALID_KEY)
    assert auth.verify_identity(plain) == (False, {}, auth.REASON_INVALID_KEY)
    listed = client.get("/admin/keys", headers=ADMIN_HEADERS).json()["keys"]
    assert all(k["key_prefix"] != prefix for k in listed)
    assert all(k["revoked"] is False for k in listed)
    assert (
        client.post("/admin/keys/delete", headers=ADMIN_HEADERS, json={"key_prefix": prefix}).status_code
        == 404
    )


def test_legacy_revoked_compatibility(client, db_path):
    plain = auth.issue_key("legacy-revoked", 7, 10)
    digest = auth.hash_key(plain)
    _db_execute(db_path, "UPDATE license_keys SET revoked=1 WHERE key_hash=?", (digest,))
    assert auth.verify_key(plain) == (False, {}, auth.REASON_REVOKED)
    assert auth.verify_identity(plain) == (False, {}, auth.REASON_REVOKED)
    listed = client.get("/admin/keys", headers=ADMIN_HEADERS).json()["keys"]
    item = [k for k in listed if k["key_prefix"] == digest[:8]][0]
    assert item["revoked"] is True
    assert item["status"] == "revoked"
    assert app_module._key_status(store.find_by_hash(digest)) == "revoked"
    assert "revoked: \"已撤销\"" in client.get("/admin").text


# ---------------------------------------------------------------------------
# 7. 管理页 UI 契约
# ---------------------------------------------------------------------------


def test_admin_html_lifecycle_ui(client):
    html = client.get("/admin").text
    assert "/admin/keys/delete" in html
    assert "/admin/keys/renew" in html
    assert "/admin/keys/revoke" not in html
    assert "用尽时间" in html
    assert "30 天自动删除" in html
    assert "续费后恢复可用" in html
    assert "删除后该密钥立即失效且不可恢复" in html
    assert "增加次数额度" in html
    assert "增加 Token 额度" in html
    assert "textContent" in html
    assert "innerHTML" not in html
    assert 'revoked: "已撤销"' in html
