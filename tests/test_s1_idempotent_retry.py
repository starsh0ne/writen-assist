"""S1（A1'）专项测试：响应缓存、有界打回重试、单轮单次扣费与 409 在途保护。

同一 (key_hash, request_id) 在有效期内至多 2 次上游调用、至多 1 次配额扣费、
至多 1 次 token 累加；打回重试不重复扣费。全部使用本地假上游，不访问真实网络。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from server import app as app_module
from server import auth, store


def _recent_iso(days: int = 1) -> str:
    """S4 默认 3 天保留期内的 UTC 时间戳，避免启动清理删除迁移测试样本。"""
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


class _FakeResponse:
    def __init__(self, text: str = "", status_code: int = 200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("POST", "https://upstream.test/v1/chat/completions"),
                response=httpx.Response(self.status_code),
            )


class _ScriptedUpstream:
    """按序返回预置响应；支持首路门控以构造真实 in_flight 并发。"""

    def __init__(self, responses: list, gate_first: int = 0):
        self.responses = list(responses)
        self.gate_first = gate_first
        self.calls: list[dict] = []
        self.entered = threading.Event()
        self._lock = threading.Lock()
        self._gate: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    async def post(self, url, headers=None, json=None, timeout=None):
        with self._lock:
            idx = len(self.calls)
            self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
            item = self.responses[min(idx, len(self.responses) - 1)]
        if idx < self.gate_first:
            if self._gate is None:
                self._loop = asyncio.get_running_loop()
                self._gate = asyncio.Event()
            if idx == self.gate_first - 1:
                self.entered.set()
            await self._gate.wait()
        if isinstance(item, BaseException):
            raise item
        return item

    def open_gate(self) -> None:
        if self._gate is not None and self._loop is not None:
            self._loop.call_soon_threadsafe(self._gate.set)

    async def aclose(self):
        return None


def _patch_upstream(monkeypatch, upstream: _ScriptedUpstream) -> None:
    monkeypatch.setattr(app_module, "_UPSTREAM_CLIENT", upstream)
    monkeypatch.setattr(app_module, "build_upstream_client", lambda: upstream)


def _business() -> dict:
    return {
        "recognition": {"is_complete": True, "confidence": 0.99},
        "duplicate": {"is_duplicate": False, "similarity": 0.0},
        "answer": {"answer": "A. 2"},
    }


def _envelope(content: str, total_tokens: int = 10) -> str:
    return json.dumps(
        {
            "id": "chatcmpl-s1",
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {"total_tokens": total_tokens},
        },
        ensure_ascii=False,
    )


def _good_raw(tokens: int = 10) -> str:
    return _envelope(json.dumps(_business(), ensure_ascii=False), tokens)


def _broken_raw(tokens: int = 10) -> str:
    return _envelope(json.dumps(_business(), ensure_ascii=False)[:-1], tokens)


def _http_error(status_code: int = 500) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        f"HTTP {status_code}",
        request=httpx.Request("POST", "https://upstream.test/v1/chat/completions"),
        response=httpx.Response(status_code),
    )


def _db_rows(sql: str, params: tuple = ()) -> list[tuple]:
    con = sqlite3.connect(str(store.get_db_path()))
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://upstream.test/v1/")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    monkeypatch.setenv("SERVER_TIMEOUT", "5")
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("SERVER_TENANT_MAX_CONCURRENCY", "100")
    monkeypatch.setenv("SERVER_TENANT_RATE_PER_SEC", "1000")
    monkeypatch.setenv("SERVER_TENANT_BURST", "1000")
    monkeypatch.setenv("SERVER_GLOBAL_MAX_CONCURRENCY", "100")
    app_module._RATE_LIMITER.reset()
    with TestClient(app_module.app) as c:
        yield c


def _headers(plain: str, rid: str, *, retry: bool = False) -> dict[str, str]:
    headers = {"X-License-Key": plain, "X-Request-Id": rid}
    if retry:
        headers["X-Retry-Attempt"] = "1"
    return headers


def test_replay_ten_times_hits_cache_only_once(client, monkeypatch):
    """同 rid 重放 10 次（不带重试标记）：上游 1 次、used/tokens 不变、9 条 idempotent_hit。"""
    plain = auth.issue_key("s1-replay", 7, 100, token_quota=10000)
    digest = auth.hash_key(plain)
    raw = _good_raw(7)
    upstream = _ScriptedUpstream([_FakeResponse(raw)])
    _patch_upstream(monkeypatch, upstream)
    headers = _headers(plain, "s1-replay-rid")
    payload = {"model": "m", "messages": []}

    for _ in range(10):
        resp = client.post("/v1/analyze", headers=headers, json=payload)
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "raw": raw}

    assert len(upstream.calls) == 1
    stats = store.get_stats(digest)
    assert stats["used"] == 2
    assert stats["tokens_used"] == 7
    rows = _db_rows("SELECT status, image_count FROM usage_logs ORDER BY id")
    assert rows == [("success", 0)] + [("idempotent_hit", 0)] * 9
    assert _db_rows("SELECT status FROM usage_logs WHERE status='success'") == [("success",)]


def test_retry_attempt_once_charges_only_first_response(client, monkeypatch):
    """带 X-Retry-Attempt:1 打回重试：上游 2 次、只扣一次费、不累加 token、写 idempotent_retry。"""
    plain = auth.issue_key("s1-retry", 7, 100, token_quota=10000)
    digest = auth.hash_key(plain)
    raw1, raw2 = _broken_raw(11), _good_raw(99)
    upstream = _ScriptedUpstream([_FakeResponse(raw1), _FakeResponse(raw2)])
    _patch_upstream(monkeypatch, upstream)
    payload = {"model": "m", "messages": []}

    first = client.post("/v1/analyze", headers=_headers(plain, "s1-retry-rid"), json=payload)
    assert first.status_code == 200
    assert first.json()["raw"] == raw1
    assert store.get_stats(digest)["used"] == 2
    assert store.get_stats(digest)["tokens_used"] == 11

    retry = client.post(
        "/v1/analyze", headers=_headers(plain, "s1-retry-rid", retry=True), json=payload
    )
    assert retry.status_code == 200
    assert retry.json()["raw"] == raw2
    assert len(upstream.calls) == 2
    stats = store.get_stats(digest)
    assert stats["used"] == 2  # 打回重试不重复扣费
    assert stats["tokens_used"] == 11  # 打回重试不累加 token
    assert _db_rows("SELECT status, image_count FROM usage_logs ORDER BY id") == [
        ("success", 0),
        ("idempotent_retry", 0),
    ]
    ledger = _db_rows(
        "SELECT response_raw, attempts, status FROM request_ledger "
        "WHERE key_hash = ? AND request_id = ?",
        (digest, "s1-retry-rid"),
    )
    assert ledger == [(raw2, 2, "done")]


def test_third_retry_attempt_returns_cache_without_upstream(client, monkeypatch):
    """第 3 次带 X-Retry-Attempt:1：不再打上游，返回缓存 raw。"""
    plain = auth.issue_key("s1-third-retry", 7, 100, token_quota=10000)
    digest = auth.hash_key(plain)
    raw1, raw2 = _broken_raw(5), _good_raw(88)
    upstream = _ScriptedUpstream([_FakeResponse(raw1), _FakeResponse(raw2)])
    _patch_upstream(monkeypatch, upstream)
    payload = {"model": "m", "messages": []}
    base = _headers(plain, "s1-third-rid")

    assert client.post("/v1/analyze", headers=base, json=payload).status_code == 200
    assert client.post(
        "/v1/analyze", headers={**base, "X-Retry-Attempt": "1"}, json=payload
    ).json()["raw"] == raw2
    third = client.post(
        "/v1/analyze", headers={**base, "X-Retry-Attempt": "1"}, json=payload
    )
    assert third.status_code == 200
    assert third.json()["raw"] == raw2
    assert len(upstream.calls) == 2
    stats = store.get_stats(digest)
    assert stats["used"] == 2
    assert stats["tokens_used"] == 5
    assert _db_rows("SELECT status FROM usage_logs WHERE status='idempotent_hit'") == [
        ("idempotent_hit",)
    ]


def test_in_flight_concurrent_same_rid_returns_409(client, monkeypatch):
    """首次在途并发同 rid：409 + Retry-After: 1，上游只调用 1 次。"""
    plain = auth.issue_key("s1-inflight", 7, 100, token_quota=10000)
    digest = auth.hash_key(plain)
    raw = _good_raw(13)
    upstream = _ScriptedUpstream([_FakeResponse(raw)], gate_first=1)
    _patch_upstream(monkeypatch, upstream)
    headers = _headers(plain, "s1-inflight-rid")
    payload = {"model": "m", "messages": []}

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, "/v1/analyze", headers=headers, json=payload)
        assert upstream.entered.wait(timeout=5), "首路未进入上游"
        second = client.post("/v1/analyze", headers=headers, json=payload)
        assert second.status_code == 409
        assert second.json() == {"detail": "request_in_flight"}
        assert second.headers["Retry-After"] == "1"
        upstream.open_gate()
        assert first.result(timeout=5).status_code == 200

    assert len(upstream.calls) == 1
    assert store.get_stats(digest)["used"] == 2
    assert store.get_stats(digest)["tokens_used"] == 13
    assert _db_rows("SELECT status FROM usage_logs") == [("success",)]


def test_first_failure_releases_claim_allowing_reclaim(client, monkeypatch):
    """首次失败释放占位后同 rid 可重新占位并完成扣费。"""
    plain = auth.issue_key("s1-release", 7, 100, token_quota=10000)
    digest = auth.hash_key(plain)
    raw = _good_raw(9)
    upstream = _ScriptedUpstream([_http_error(500), _FakeResponse(raw)])
    _patch_upstream(monkeypatch, upstream)
    headers = _headers(plain, "s1-release-rid")
    payload = {"model": "m", "messages": []}

    failed = client.post("/v1/analyze", headers=headers, json=payload)
    assert failed.status_code == 502
    assert _db_rows("SELECT 1 FROM request_ledger WHERE key_hash = ?", (digest,)) == []
    assert store.get_stats(digest)["used"] == 0
    assert store.get_stats(digest)["tokens_used"] == 0

    ok = client.post("/v1/analyze", headers=headers, json=payload)
    assert ok.status_code == 200
    assert ok.json()["raw"] == raw
    assert len(upstream.calls) == 2
    assert store.get_stats(digest)["used"] == 2
    assert store.get_stats(digest)["tokens_used"] == 9
    assert _db_rows(
        "SELECT attempts, status FROM request_ledger WHERE key_hash = ?", (digest,)
    ) == [(1, "done")]


def test_cross_tenant_same_rid_independent_charging_with_retry(client, monkeypatch):
    """跨租户同 rid 各自独立占位、独立扣费，打回重试只影响本租户。"""
    plain_a = auth.issue_key("s1-tenant-a", 7, 100, token_quota=10000)
    plain_b = auth.issue_key("s1-tenant-b", 7, 100, token_quota=10000)
    digest_a, digest_b = auth.hash_key(plain_a), auth.hash_key(plain_b)
    raw_a1, raw_a2, raw_b = _broken_raw(5), _good_raw(30), _good_raw(20)
    upstream = _ScriptedUpstream(
        [_FakeResponse(raw_a1), _FakeResponse(raw_b), _FakeResponse(raw_a2)]
    )
    _patch_upstream(monkeypatch, upstream)
    payload = {"model": "m", "messages": []}
    rid = "s1-shared-rid"

    assert client.post("/v1/analyze", headers=_headers(plain_a, rid), json=payload).status_code == 200
    assert client.post("/v1/analyze", headers=_headers(plain_b, rid), json=payload).status_code == 200
    retry_a = client.post(
        "/v1/analyze", headers=_headers(plain_a, rid, retry=True), json=payload
    )
    assert retry_a.status_code == 200
    assert retry_a.json()["raw"] == raw_a2
    assert len(upstream.calls) == 3

    stats_a, stats_b = store.get_stats(digest_a), store.get_stats(digest_b)
    assert (stats_a["used"], stats_a["tokens_used"]) == (2, 5)
    assert (stats_b["used"], stats_b["tokens_used"]) == (2, 20)
    assert _db_rows("SELECT status FROM usage_logs ORDER BY id") == [
        ("success",), ("success",), ("idempotent_retry",)
    ]


def test_response_raw_over_64kb_not_cached(client, monkeypatch):
    """response_raw 超 64 KB 不缓存，重放退化为 409，不重复打上游。"""
    plain = auth.issue_key("s1-oversize", 7, 100, token_quota=10000)
    digest = auth.hash_key(plain)
    raw = _envelope("x" * (70 * 1024), 3)
    assert len(raw.encode("utf-8")) > 64 * 1024
    upstream = _ScriptedUpstream([_FakeResponse(raw)])
    _patch_upstream(monkeypatch, upstream)
    headers = _headers(plain, "s1-oversize-rid")
    payload = {"model": "m", "messages": []}

    first = client.post("/v1/analyze", headers=headers, json=payload)
    assert first.status_code == 200
    assert first.json()["raw"] == raw
    assert _db_rows(
        "SELECT response_raw, attempts, status FROM request_ledger WHERE key_hash = ?",
        (digest,),
    ) == [(None, 1, "in_flight")]

    replay = client.post("/v1/analyze", headers=headers, json=payload)
    assert replay.status_code == 409
    assert replay.json() == {"detail": "request_in_flight"}
    assert replay.headers["Retry-After"] == "1"
    assert len(upstream.calls) == 1
    assert store.get_stats(digest)["used"] == 2
    assert store.get_stats(digest)["tokens_used"] == 3


def test_retry_failure_falls_back_to_done_preserving_first_cache(client, monkeypatch):
    """打回重试上游失败时回退 status='done'，保留首次缓存且 attempts 上限不放宽。"""
    plain = auth.issue_key("s1-retry-fail", 7, 100, token_quota=10000)
    digest = auth.hash_key(plain)
    raw1 = _broken_raw(5)
    upstream = _ScriptedUpstream([_FakeResponse(raw1), _http_error(502)])
    _patch_upstream(monkeypatch, upstream)
    payload = {"model": "m", "messages": []}
    base = _headers(plain, "s1-retry-fail-rid")

    assert client.post("/v1/analyze", headers=base, json=payload).json()["raw"] == raw1
    failed_retry = client.post(
        "/v1/analyze", headers={**base, "X-Retry-Attempt": "1"}, json=payload
    )
    assert failed_retry.status_code == 502
    assert _db_rows(
        "SELECT response_raw, attempts, status FROM request_ledger WHERE key_hash = ?",
        (digest,),
    ) == [(raw1, 2, "done")]

    cached = client.post("/v1/analyze", headers=base, json=payload)
    assert cached.status_code == 200
    assert cached.json()["raw"] == raw1
    # 第 3 次带重试标记也不再打上游，返回首次缓存
    cached_retry = client.post(
        "/v1/analyze", headers={**base, "X-Retry-Attempt": "1"}, json=payload
    )
    assert cached_retry.status_code == 200
    assert cached_retry.json()["raw"] == raw1
    assert len(upstream.calls) == 2
    stats = store.get_stats(digest)
    assert stats["used"] == 2
    assert stats["tokens_used"] == 5
    assert _db_rows("SELECT status FROM usage_logs WHERE status='success'") == [("success",)]


def test_429_contract_unchanged_on_cached_replay(client, monkeypatch):
    """幂等缓存重放同样受 429 约束：文案、Retry-After、零扣费、零审计均不变。"""
    plain = auth.issue_key("s1-429", 7, 100, token_quota=10000)
    digest = auth.hash_key(plain)
    monkeypatch.setenv("SERVER_TENANT_RATE_PER_SEC", "0.01")
    monkeypatch.setenv("SERVER_TENANT_BURST", "2")
    raw = _good_raw(4)
    upstream = _ScriptedUpstream([_FakeResponse(raw)])
    _patch_upstream(monkeypatch, upstream)
    payload = {"model": "m", "messages": []}
    rid = "s1-429-rid"

    assert client.post(
        "/v1/analyze", headers=_headers(plain, rid), json=payload
    ).status_code == 200
    assert client.post(
        "/v1/analyze", headers=_headers(plain, "s1-429-other"), json=payload
    ).status_code == 200
    limited = client.post("/v1/analyze", headers=_headers(plain, rid), json=payload)
    assert limited.status_code == 429
    assert limited.json() == {
        "detail": "rate_limited",
        "reason": "tenant_rate",
        "message": "服务繁忙，请稍后再试",
    }
    assert int(limited.headers["Retry-After"]) >= 1
    assert len(upstream.calls) == 2
    assert store.get_stats(digest)["used"] == 4
    assert store.get_stats(digest)["tokens_used"] == 8
    assert _db_rows("SELECT status FROM usage_logs") == [("success",), ("success",)]


def test_request_ledger_column_migration_is_idempotent(tmp_path, monkeypatch):
    """已有 request_ledger 幂等补列并做一致性备份，不重建表、不动 license_keys。"""
    db_path = tmp_path / "s1-legacy.db"
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE license_keys ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, key_hash TEXT NOT NULL UNIQUE, "
            "label TEXT NOT NULL DEFAULT '', issued_at TEXT NOT NULL, "
            "expires_at TEXT NOT NULL, quota INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0, "
            "revoked INTEGER NOT NULL DEFAULT 0, token_quota INTEGER NOT NULL DEFAULT 0, "
            "tokens_used INTEGER NOT NULL DEFAULT 0)"
        )
        con.execute(
            "CREATE TABLE usage_logs ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, key_hash TEXT NOT NULL, "
            "ts TEXT NOT NULL, image_count INTEGER NOT NULL DEFAULT 0, "
            "latency_ms INTEGER, status TEXT NOT NULL, error_type TEXT)"
        )
        con.execute(
            "CREATE TABLE request_ledger ("
            "request_id TEXT NOT NULL, key_hash TEXT NOT NULL, created_at TEXT NOT NULL, "
            "PRIMARY KEY (key_hash, request_id))"
        )
        con.execute(
            "INSERT INTO license_keys(key_hash, label, issued_at, expires_at, quota, used) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("a" * 64, "legacy", "2026-01-01", "2099-01-01", 10, 3),
        )
        con.execute(
            "INSERT INTO request_ledger(request_id, key_hash, created_at) VALUES (?, ?, ?)",
            ("old-rid", "a" * 64, _recent_iso()),
        )
        con.commit()
    finally:
        con.close()

    monkeypatch.setenv("SERVER_DB_PATH", str(db_path))
    store.init_db()
    store.init_db()

    backups = list(tmp_path.glob("s1-legacy.db.bak-ledger-*.db"))
    assert len(backups) == 1
    con = sqlite3.connect(str(db_path))
    try:
        cols = {row[1] for row in con.execute("PRAGMA table_info(request_ledger)")}
        assert {"response_raw", "attempts", "status"} <= cols
        assert con.execute(
            "SELECT key_hash, label, quota, used, token_quota, tokens_used "
            "FROM license_keys WHERE key_hash = ?",
            ("a" * 64,),
        ).fetchone() == ("a" * 64, "legacy", 10, 3, 0, 0)
        assert con.execute(
            "SELECT response_raw, attempts, status FROM request_ledger WHERE request_id = 'old-rid'"
        ).fetchone() == (None, 0, "in_flight")
    finally:
        con.close()

    assert store.claim_request("a" * 64, "new-rid") is True
    assert _db_rows(
        "SELECT attempts, status FROM request_ledger WHERE request_id = 'new-rid'"
    ) == [(1, "in_flight")]
