"""FR-01 / FR-02 专项测试：上游单例生命周期、代理与超时语义、WAL/DDL 收敛、async 化。"""

from __future__ import annotations

import ast
import asyncio
import inspect
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from server import app as app_module
from server import auth, store


class FakeResponse:
    """最小化 httpx.Response 替身。"""

    def __init__(self, text: str = "", status_code: int = 200, error: Exception | None = None):
        self.text = text
        self.status_code = status_code
        self._error = error

    def raise_for_status(self) -> None:
        if self._error is not None:
            raise self._error
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "HTTP 500",
                request=httpx.Request("POST", "https://upstream.test/chat/completions"),
                response=httpx.Response(500),
            )


class FakeAsyncClient:
    """记录 post 参数的单例替身；可配成抛指定异常。"""

    def __init__(self, response: FakeResponse | None = None, error: Exception | None = None):
        self.response = response or FakeResponse(text='{"usage":{"total_tokens":10}}')
        self.error = error
        self.calls: list[dict] = []
        self.closed = False

    async def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append(
            {"url": url, "headers": headers, "json": json, "timeout": timeout}
        )
        if self.error is not None:
            raise self.error
        return self.response

    async def aclose(self):
        self.closed = True


def _client_env(tmp_path, monkeypatch, **extra: str) -> None:
    """统一临时 DB 与环境变量，避免触碰真实 data/server.db。"""
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://upstream.test/v1/")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    monkeypatch.setenv("SERVER_TIMEOUT", "5")
    monkeypatch.delenv("SERVER_UPSTREAM_PROXY", raising=False)
    monkeypatch.delenv("SERVER_UPSTREAM_MAX_CONNECTIONS", raising=False)
    # FR-03 限流有专项测试；V1.2 回归使用宽松阈值。
    monkeypatch.setenv("SERVER_TENANT_MAX_CONCURRENCY", "100")
    monkeypatch.setenv("SERVER_TENANT_RATE_PER_SEC", "1000")
    monkeypatch.setenv("SERVER_TENANT_BURST", "1000")
    monkeypatch.setenv("SERVER_GLOBAL_MAX_CONCURRENCY", "100")
    app_module._RATE_LIMITER.reset()
    for key, value in extra.items():
        monkeypatch.setenv(key, value)


def _proxy_targets(client: httpx.AsyncClient) -> list[str]:
    """按 httpx 实际传输层属性收集显式代理目标（兼容不同 httpx 版本的存放位置）。"""
    transports = [getattr(client, "_transport", None)]
    transports.extend(t for t in getattr(client, "_mounts", {}).values() if t is not None)
    targets: list[str] = []
    for transport in transports:
        if transport is None:
            continue
        pool = getattr(transport, "_pool", None)
        for attr in ("_proxy", "_proxy_url"):
            value = getattr(transport, attr, None)
            if value is None and pool is not None:
                value = getattr(pool, attr, None)
            if value is not None:
                targets.append(str(value))
    return targets


def test_analyze_reuses_upstream_client_singleton(tmp_path, monkeypatch):
    """startup 后存在单例；连续两次 analyze 复用同一对象，且 analyze 源码不构造客户端。"""
    _client_env(tmp_path, monkeypatch)
    assert "httpx.AsyncClient(" not in inspect.getsource(app_module.analyze)

    with TestClient(app_module.app) as c:
        startup_client = app_module._UPSTREAM_CLIENT
        assert isinstance(startup_client, httpx.AsyncClient)

        fake = FakeAsyncClient()
        monkeypatch.setattr(app_module, "_UPSTREAM_CLIENT", fake)
        plain = auth.issue_key("singleton", 7, 10)
        for rid in ("s-1", "s-2"):
            assert app_module._UPSTREAM_CLIENT is fake
            resp = c.post(
                "/v1/analyze",
                headers={"X-License-Key": plain, "X-Request-Id": rid},
                json={"messages": []},
            )
            assert resp.status_code == 200
            assert app_module._UPSTREAM_CLIENT is fake
        assert len(fake.calls) == 2
        assert fake.calls[0]["timeout"] == httpx.Timeout(5.0)


def test_build_upstream_client_proxy_and_limits(tmp_path, monkeypatch):
    """默认 trust_env=False 直连；显式 SERVER_UPSTREAM_PROXY 与连接池上限生效。"""
    _client_env(tmp_path, monkeypatch)
    monkeypatch.setenv("HTTP_PROXY", "http://env-proxy.invalid:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy.invalid:8080")

    direct = app_module.build_upstream_client()
    try:
        assert _proxy_targets(direct) == []
        pool = direct._transport._pool
        assert pool._max_connections == 100
        assert pool._max_keepalive_connections == 20
        assert pool._keepalive_expiry == 30.0
        assert direct.timeout == httpx.Timeout(5.0)  # 未固化全局固定超时
    finally:
        asyncio.run(direct.aclose())

    monkeypatch.setenv("SERVER_UPSTREAM_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("SERVER_UPSTREAM_MAX_CONNECTIONS", "42")
    proxied = app_module.build_upstream_client()
    try:
        targets = _proxy_targets(proxied)
        assert targets and any(
            "127.0.0.1" in str(target) and "9999" in str(target) for target in targets
        )
        assert proxied._transport._pool._max_connections == 42
    finally:
        asyncio.run(proxied.aclose())


def test_server_timeout_returns_504_upstream_timeout(tmp_path, monkeypatch):
    """SERVER_TIMEOUT 小值 + 上游 TimeoutException → 504 upstream_timeout。"""
    _client_env(tmp_path, monkeypatch, SERVER_TIMEOUT="0.05")
    with TestClient(app_module.app) as c:
        fake = FakeAsyncClient(error=httpx.TimeoutException("upstream timeout"))
        monkeypatch.setattr(app_module, "_UPSTREAM_CLIENT", fake)
        plain = auth.issue_key("timeout-small", 7, 2)

        resp = c.post(
            "/v1/analyze",
            headers={"X-License-Key": plain, "X-Request-Id": "timeout-small-1"},
            json={"messages": []},
        )
        assert resp.status_code == 504
        assert resp.json() == {"detail": "upstream_timeout"}
        assert fake.calls[0]["timeout"] == httpx.Timeout(0.05)
        assert store.get_stats(auth.hash_key(plain))["used"] == 0


def test_transaction_has_no_ddl_and_async_path_has_no_sync_store(tmp_path, monkeypatch):
    """DDL 仅留在 init_db；async 路径所有 store/verify 调用都经 asyncio.to_thread。"""
    tx_src = inspect.getsource(store._transaction)
    for forbidden in ("CREATE TABLE", "CREATE INDEX", "_ensure_license_key_columns"):
        assert forbidden not in tx_src

    tree = ast.parse(inspect.getsource(app_module))
    async_names = {"analyze", "_charge_tokens", "_consume_quota_units", "_refund_and_log"}
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node

    checks = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef) or node.name not in async_names:
            continue
        for ref in ast.walk(node):
            if not isinstance(ref, ast.Attribute) or not isinstance(ref.value, ast.Name):
                continue
            is_store = ref.value.id == "store"
            is_verify = ref.value.id == "auth" and ref.attr.startswith("verify_")
            if not (is_store or is_verify):
                continue
            checks += 1
            parent = parents.get(ref)
            assert isinstance(parent, ast.Call)
            assert isinstance(parent.func, ast.Attribute)
            assert isinstance(parent.func.value, ast.Name)
            assert parent.func.value.id == "asyncio" and parent.func.attr == "to_thread"
            assert parent.args and parent.args[0] is ref
    assert checks >= 10


def _recent_iso(days: int = 1) -> str:
    """S4 默认 3 天保留期内的 UTC 时间戳，避免启动清理删除迁移测试样本。"""
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def test_init_db_wal_and_analyze_no_ddl(tmp_path, monkeypatch):
    """老库数据零丢失、WAL 开启；analyze 路径不再执行任何 DDL 或列迁移检查。"""
    db_path = tmp_path / "legacy.db"
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE license_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key_hash TEXT NOT NULL UNIQUE, label TEXT NOT NULL DEFAULT '',
                issued_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                quota INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0,
                revoked INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        con.execute(
            """
            CREATE TABLE usage_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, key_hash TEXT NOT NULL,
                ts TEXT NOT NULL, image_count INTEGER NOT NULL DEFAULT 0,
                latency_ms INTEGER, status TEXT NOT NULL, error_type TEXT
            )
            """
        )
        con.execute(
            """
            CREATE TABLE request_ledger (
                request_id TEXT PRIMARY KEY, key_hash TEXT NOT NULL, created_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            "INSERT INTO license_keys (key_hash, label, issued_at, expires_at, quota, used, revoked)"
            " VALUES (?, ?, ?, ?, ?, ?, 1)",
            ("legacy-hash", "legacy", "2026-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00", 9, 3),
        )
        con.execute(
            "INSERT INTO usage_logs (key_hash, ts, status) VALUES (?, ?, ?)",
            ("legacy-hash", _recent_iso(), "success"),
        )
        con.execute(
            "INSERT INTO request_ledger (request_id, key_hash, created_at) VALUES (?, ?, ?)",
            ("legacy-req", "legacy-hash", _recent_iso()),
        )
        con.commit()
    finally:
        con.close()

    _client_env(tmp_path, monkeypatch)
    monkeypatch.setenv("SERVER_DB_PATH", str(db_path))

    sql_log: list[str] = []
    original_connect = store._connect

    def _traced_connect():
        conn = original_connect()
        conn.set_trace_callback(sql_log.append)
        return conn

    monkeypatch.setattr(store, "_connect", _traced_connect)

    with TestClient(app_module.app) as c:
        con = sqlite3.connect(str(db_path))
        try:
            assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
            row = con.execute(
                "SELECT key_hash, label, expires_at, quota, used, revoked, "
                "token_quota, tokens_used FROM license_keys WHERE key_hash = ?",
                ("legacy-hash",),
            ).fetchone()
            assert row == (
                "legacy-hash", "legacy", "2099-01-01T00:00:00+00:00", 9, 3, 1, 0, 0
            )
            assert con.execute("SELECT COUNT(*) FROM usage_logs").fetchone()[0] == 1
            assert con.execute("SELECT COUNT(*) FROM request_ledger").fetchone()[0] == 1
        finally:
            con.close()

        # busy_timeout 为连接级 PRAGMA，由 store._connect() 每次设置。
        conn = store._connect()
        try:
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        finally:
            conn.close()

        store.init_db()  # 幂等
        sql_log.clear()
        fake = FakeAsyncClient()
        monkeypatch.setattr(app_module, "_UPSTREAM_CLIENT", fake)
        plain = auth.issue_key("wal-check", 7, 10)
        resp = c.post(
            "/v1/analyze",
            headers={"X-License-Key": plain, "X-Request-Id": "wal-1"},
            json={"messages": []},
        )
        assert resp.status_code == 200
        assert sql_log  # 确认 SQL 追踪确实生效
        assert not any(
            "CREATE TABLE" in sql or "CREATE INDEX" in sql or "PRAGMA table_info" in sql
            for sql in sql_log
        )


def test_lifespan_replaces_on_event_and_keeps_order(tmp_path, monkeypatch):
    """P2-3：lifespan 完全替代三个 @app.on_event，启动/关闭时序等价且无弃用告警。"""
    assert app_module.app.router.on_startup == []
    assert app_module.app.router.on_shutdown == []
    # FastAPI 0.168 将 lifespan 包进 _merge_lifespan_context，递归检查闭包引用
    def _closure_funcs(fn, depth=0):
        found = {fn}
        if depth >= 4:
            return found
        for cell in getattr(fn, "__closure__", None) or ():
            value = cell.cell_contents
            if callable(value):
                found |= _closure_funcs(value, depth + 1)
        return found

    assert app_module.lifespan in _closure_funcs(app_module.app.router.lifespan_context)

    events: list[str] = []
    fake = FakeAsyncClient()

    monkeypatch.setenv("SERVER_NO_BROWSER", "0")
    monkeypatch.setenv("SERVER_ADMIN_TOKEN", "")
    monkeypatch.setattr(app_module.store, "init_db", lambda: events.append("init_db"))
    monkeypatch.setattr(app_module._RATE_LIMITER, "reset", lambda: events.append("reset"))
    monkeypatch.setattr(
        app_module, "build_upstream_client", lambda: (events.append("build"), fake)[1]
    )
    timers: list[tuple] = []

    class _FakeTimer:
        def __init__(self, delay, fn):
            timers.append((delay, fn))

        def start(self):
            events.append("timer_start")

    monkeypatch.setattr(app_module.threading, "Timer", _FakeTimer)
    opened: list[str] = []
    monkeypatch.setattr(app_module.webbrowser, "open", lambda url: opened.append(url))

    with TestClient(app_module.app):
        assert events == ["init_db", "reset", "build", "timer_start"]
        assert app_module._UPSTREAM_CLIENT is fake
        assert len(timers) == 1 and timers[0][0] == 1.0
        timers[0][1]()  # 触发延迟打开管理页
        assert opened == ["http://127.0.0.1:29371/admin"]

    assert fake.closed is True
    assert app_module._UPSTREAM_CLIENT is None


def test_lifespan_closes_client_on_exception(tmp_path, monkeypatch):
    """P2-3：lifespan 异常退出时 finally 仍置空并关闭上游客户端。"""
    _client_env(tmp_path, monkeypatch)
    fake = FakeAsyncClient()
    monkeypatch.setattr(app_module, "build_upstream_client", lambda: fake)

    async def _run():
        async with app_module.lifespan(app_module.app):
            assert app_module._UPSTREAM_CLIENT is fake
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(_run())
    assert fake.closed is True
    assert app_module._UPSTREAM_CLIENT is None
