"""服务端定向测试：不访问真实网络，上游 httpx 全部 monkeypatch。"""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from server import app as app_module
from server import auth, store


class FakeResponse:
    """最小化的 httpx.Response 替身。"""

    def __init__(self, text: str = "", status_code: int = 200, error: Exception | None = None):
        self.text = text
        self.status_code = status_code
        self._error = error

    def raise_for_status(self) -> None:
        if self._error is not None:
            raise self._error
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("POST", "https://upstream.test/v1/chat/completions"),
                response=httpx.Response(self.status_code),
            )


def _patch_async_client(monkeypatch, response: FakeResponse) -> dict:
    """替换 server.app 的模块级 _UPSTREAM_CLIENT 单例，记录调用参数。"""
    captured: dict = {"posts": 0}
    posts_lock = threading.Lock()

    class FakeAsyncClient:
        async def post(self, url, headers=None, json=None, timeout=None):
            with posts_lock:
                captured["posts"] += 1
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            captured["timeout"] = timeout
            return response

        async def aclose(self):
            return None

    fake = FakeAsyncClient()
    # 测试中可能有嵌套 TestClient startup（并发幂等用例），让其复用同一替身。
    monkeypatch.setattr(app_module, "_UPSTREAM_CLIENT", fake)
    monkeypatch.setattr(app_module, "build_upstream_client", lambda: fake)
    return captured


def _usage_rows() -> list[tuple[str, str | None]]:
    con = sqlite3.connect(str(store.get_db_path()))
    try:
        return con.execute("SELECT status, error_type FROM usage_logs").fetchall()
    finally:
        con.close()


@pytest.fixture
def client(tmp_path, monkeypatch):
    """每个用例独立临时 DB 与环境变量。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://upstream.test/v1/")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    monkeypatch.setenv("SERVER_TIMEOUT", "5")
    # FR-03 限流有专项测试；历史计费/幂等回归使用宽松阈值，避免与建议初值冲突。
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("SERVER_TENANT_MAX_CONCURRENCY", "100")
    monkeypatch.setenv("SERVER_TENANT_RATE_PER_SEC", "1000")
    monkeypatch.setenv("SERVER_TENANT_BURST", "1000")
    monkeypatch.setenv("SERVER_GLOBAL_MAX_CONCURRENCY", "100")
    app_module._RATE_LIMITER.reset()
    with TestClient(app_module.app) as c:
        yield c


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "version": "1.0"}


def test_issue_then_verify_success(client):
    plain = auth.issue_key("tester", 7, 100)
    resp = client.post("/v1/auth/verify", json={"license_key": plain})
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is True
    assert body["quota"] == 100
    assert body["used"] == 0
    assert body["remaining"] == 100
    assert body["expires_at"]

    digest = auth.hash_key(plain)
    assert store.find_by_hash(digest)["key_hash"] == digest
    # 明文绝不落库
    assert plain.encode("utf-8") not in store.get_db_path().read_bytes()


def test_verify_invalid_key(client):
    resp = client.post("/v1/auth/verify", json={"license_key": "sk-not-exist"})
    assert resp.status_code == 401
    assert resp.json() == {"valid": False, "reason": "invalid_key"}


def test_verify_expired_key(client):
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    store.create_key(auth.hash_key("sk-expired"), "expired", past, 10)
    resp = client.post("/v1/auth/verify", json={"license_key": "sk-expired"})
    assert resp.status_code == 401
    assert resp.json() == {"valid": False, "reason": "expired"}


def test_verify_quota_exhausted(client):
    plain = auth.issue_key("exhausted", 7, 1)
    assert store.consume_quota(auth.hash_key(plain)) is True
    resp = client.post("/v1/auth/verify", json={"license_key": plain})
    assert resp.status_code == 401
    assert resp.json() == {"valid": False, "reason": "quota_exhausted"}


def test_analyze_success_consumes_quota_and_returns_raw(client, monkeypatch):
    plain = auth.issue_key("analyze-ok", 7, 3)
    payload = {
        "model": "deepseek-flash",
        "messages": [
            {"role": "system", "content": "保持原样"},
            {"role": "user", "content": "hi"},
        ],
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
    }
    captured = _patch_async_client(
        monkeypatch, FakeResponse(text='{"answer":"A"}', status_code=200)
    )

    resp = client.post("/v1/analyze", headers={"X-License-Key": plain}, json=payload)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "raw": '{"answer":"A"}'}

    assert captured["url"] == "https://upstream.test/v1/chat/completions"
    assert captured["json"] == payload  # 原样透传，包括 system prompt
    assert captured["headers"]["Authorization"] == "Bearer test-deepseek-key"
    assert "X-License-Key" not in captured["headers"]

    stats = store.get_stats(auth.hash_key(plain))
    # 完整非重复题按新契约扣 2 次（转发前不再预扣，响应后按判定扣）。
    assert stats["used"] == 2
    assert stats["remaining"] == 1
    assert _usage_rows() == [("success", None)]


def test_analyze_server_overrides_client_model(client, monkeypatch):
    """服务端无条件用 DEEPSEEK_MODEL 覆盖客户端传入的 model。"""
    monkeypatch.setenv("DEEPSEEK_MODEL", "server-model")
    plain = auth.issue_key("override-model", 7, 3)
    payload = {
        "model": "client-specified-model",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.7,
        "response_format": {"type": "json_object"},
    }
    captured = _patch_async_client(
        monkeypatch, FakeResponse(text='{"answer":"A"}', status_code=200)
    )

    resp = client.post("/v1/analyze", headers={"X-License-Key": plain}, json=payload)
    assert resp.status_code == 200
    outgoing = captured["json"]
    assert outgoing["model"] == "server-model"
    # 其余字段原样透传
    assert outgoing["messages"] == payload["messages"]
    assert outgoing["temperature"] == payload["temperature"]
    assert outgoing["response_format"] == payload["response_format"]


def test_analyze_injects_server_model_when_client_omits(client, monkeypatch):
    """客户端未带 model 字段时，上游请求仍带服务端 model。"""
    monkeypatch.setenv("DEEPSEEK_MODEL", "server-model")
    plain = auth.issue_key("no-client-model", 7, 3)
    payload = {"messages": [{"role": "user", "content": "hi"}]}
    captured = _patch_async_client(
        monkeypatch, FakeResponse(text='{"answer":"A"}', status_code=200)
    )

    resp = client.post("/v1/analyze", headers={"X-License-Key": plain}, json=payload)
    assert resp.status_code == 200
    assert captured["json"]["model"] == "server-model"


def test_analyze_upstream_error_refunds_quota(client, monkeypatch):
    plain = auth.issue_key("analyze-fail", 7, 3)
    req = httpx.Request("POST", "https://upstream.test/v1/chat/completions")
    error = httpx.HTTPStatusError(
        "500 Server Error", request=req, response=httpx.Response(500, text="boom")
    )
    _patch_async_client(monkeypatch, FakeResponse(status_code=500, error=error))

    resp = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain},
        json={"model": "m", "messages": []},
    )
    assert resp.status_code == 502
    body = resp.json()
    assert body["detail"] == "upstream_error"
    assert isinstance(body["info"], str) and body["info"]
    assert plain not in body["info"]
    assert "test-deepseek-key" not in body["info"]

    stats = store.get_stats(auth.hash_key(plain))
    assert stats["used"] == 0
    assert stats["remaining"] == 3
    assert _usage_rows() == [("fail", "http_error")]


def test_analyze_timeout_refunds_quota(client, monkeypatch):
    plain = auth.issue_key("timeout", 7, 2)
    _patch_async_client(
        monkeypatch, FakeResponse(error=httpx.TimeoutException("upstream timeout"))
    )

    resp = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain},
        json={"model": "m", "messages": []},
    )
    assert resp.status_code == 504
    assert resp.json() == {"detail": "upstream_timeout"}
    assert store.get_stats(auth.hash_key(plain))["used"] == 0
    assert _usage_rows() == [("fail", "timeout")]


def test_analyze_missing_key_returns_401(client, monkeypatch):
    captured = _patch_async_client(monkeypatch, FakeResponse(text="should-not-happen"))
    resp = client.post("/v1/analyze", json={"model": "m", "messages": []})
    assert resp.status_code == 401
    assert resp.json() == {"detail": "invalid_key"}
    assert "url" not in captured  # 未触达上游


def test_quota_query(client):
    plain = auth.issue_key("quota-query", 2, 5)
    digest = auth.hash_key(plain)
    assert store.consume_quota(digest) is True

    resp = client.get("/v1/quota", headers={"X-License-Key": plain})
    assert resp.status_code == 200
    assert resp.json() == {
        "quota": 5,
        "used": 1,
        "remaining": 4,
        "expires_at": store.get_stats(digest)["expires_at"],
        "token_quota": 0,
        "tokens_used": 0,
        "token_remaining": 0,
    }


def test_quota_query_exhausted_returns_full_info(client):
    """配额用尽仍可查询：200 + 完整信息，remaining=0，不出现负数/明文。"""
    plain = auth.issue_key("quota-exhausted-query", 7, 1)
    digest = auth.hash_key(plain)
    assert store.consume_quota(digest) is True  # 用掉唯一一次配额

    resp = client.get("/v1/quota", headers={"X-License-Key": plain})
    assert resp.status_code == 200
    body = resp.json()
    assert body["quota"] == 1
    assert body["used"] == 1
    assert body["remaining"] == 0
    assert body["expires_at"] == store.get_stats(digest)["expires_at"]
    assert set(body) == {
        "quota",
        "used",
        "remaining",
        "expires_at",
        "token_quota",
        "tokens_used",
        "token_remaining",
    }
    assert body["token_quota"] == 0
    assert body["tokens_used"] == 0
    assert body["token_remaining"] == 0
    assert plain not in resp.text


def test_quota_query_other_states_keep_401(client):
    """不存在 / 已撤销 / 已过期仍按原状返回 401，错误形状不变。"""
    assert client.get("/v1/quota", headers={"X-License-Key": "sk-not-exist"}).json() == {
        "detail": "invalid_key"
    }

    revoked = auth.issue_key("quota-revoked", 7, 5)
    con = sqlite3.connect(str(store.get_db_path()))
    try:
        con.execute(
            "UPDATE license_keys SET revoked = 1 WHERE key_hash = ?",
            (auth.hash_key(revoked),),
        )
        con.commit()
    finally:
        con.close()
    resp = client.get("/v1/quota", headers={"X-License-Key": revoked})
    assert resp.status_code == 401
    assert resp.json() == {"detail": "revoked"}

    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    store.create_key(auth.hash_key("sk-expired-quota"), "expired", past, 5)
    resp = client.get("/v1/quota", headers={"X-License-Key": "sk-expired-quota"})
    assert resp.status_code == 401
    assert resp.json() == {"detail": "expired"}


def _set_key_state(digest: str, *, expires_at: str | None = None, revoked: int | None = None) -> None:
    """测试辅助：直接改 DB 模拟过期/撤销。"""
    assignments: list[str] = []
    params: list[object] = []
    if expires_at is not None:
        assignments.append("expires_at = ?")
        params.append(expires_at)
    if revoked is not None:
        assignments.append("revoked = ?")
        params.append(revoked)
    if not assignments:
        return
    params.append(digest)
    con = sqlite3.connect(str(store.get_db_path()))
    try:
        con.execute(
            f"UPDATE license_keys SET {', '.join(assignments)} WHERE key_hash = ?",
            params,
        )
        con.commit()
    finally:
        con.close()


def test_request_id_idempotent_charges_once(client, monkeypatch):
    """同一 request_id 两次 analyze 只扣一次；不同 request_id 各扣一次。"""
    plain = auth.issue_key("idem", 7, 10)
    digest = auth.hash_key(plain)
    payload = {"model": "m", "messages": []}
    _patch_async_client(
        monkeypatch,
        FakeResponse(text='{"ok":1,"usage":{"total_tokens":10}}', status_code=200),
    )
    headers = {"X-License-Key": plain, "X-Request-Id": "req-a"}

    first = client.post("/v1/analyze", headers=headers, json=payload)
    second = client.post("/v1/analyze", headers=headers, json=payload)
    assert first.status_code == 200
    assert second.status_code == 200
    stats = store.get_stats(digest)
    assert stats["used"] == 2  # 首次扣 2（完整题），重放不重复扣
    assert stats["tokens_used"] == 10  # 重复轮次不再累加 token

    third = client.post(
        "/v1/analyze", headers={**headers, "X-Request-Id": "req-b"}, json=payload
    )
    assert third.status_code == 200
    stats = store.get_stats(digest)
    assert stats["used"] == 4  # 新 request_id 再扣 2
    assert stats["tokens_used"] == 20


def test_request_id_concurrent_idempotent_charges_once(client, monkeypatch):
    """并发同 request_id：只有首次占位者扣费，used 必须为 2（完整题，核心回归）。"""
    plain = auth.issue_key("idem-concurrent", 7, 100)
    digest = auth.hash_key(plain)
    captured = _patch_async_client(
        monkeypatch,
        FakeResponse(text='{"usage":{"total_tokens":10}}', status_code=200),
    )
    headers = {"X-License-Key": plain, "X-Request-Id": "req-concurrent"}
    payload = {"model": "m", "messages": []}
    n = 16
    barrier = threading.Barrier(n)

    def fire(_):
        # 每线程独立 TestClient（独立事件循环），让 claim→consume 真正并发，
        # 否则单事件循环下同步代码段不会交错，测不出原 check-then-act 竞态。
        with TestClient(app_module.app) as c:
            barrier.wait()
            return c.post("/v1/analyze", headers=headers, json=payload).status_code

    with ThreadPoolExecutor(max_workers=n) as pool:
        statuses = list(pool.map(fire, range(n)))

    # S1 A1'：首次在途的并发同 rid 返回 409 + Retry-After: 1；首请求完成后
    # 缓存命中返回 200（idempotent_hit），因此允许多个 200，但计费/上游不变量不变。
    assert statuses.count(200) >= 1
    assert statuses.count(200) + statuses.count(409) == n
    assert captured["posts"] == 1  # 同 rid 至多 1 次上游（无 X-Retry-Attempt）
    stats = store.get_stats(digest)
    used = stats["used"]
    print(f"[并发实测] X-Request-Id 相同, 并发 {n} 次 -> used={used}, tokens_used={stats['tokens_used']}")
    assert used == 2  # 首次占位者按完整题扣 2，其余幂等命中不扣
    assert stats["tokens_used"] == 10  # 幂等命中不重复累加 token
    rows = _usage_rows()
    assert rows.count(("success", None)) == 1
    assert all(row == ("idempotent_hit", None) for row in rows if row != ("success", None))
    assert ("idempotent_retry", None) not in rows


def test_claim_release_reclaim(client):
    """store 层：claim→release→claim 可重新占位，且不能误删他人占位。"""
    digest_a = auth.hash_key("claim-a")
    digest_b = auth.hash_key("claim-b")
    rid = "claim-release-req"

    assert store.claim_request(digest_a, rid) is True   # 首次占位
    assert store.claim_request(digest_a, rid) is False  # 同一 ID 重复占位 = 幂等命中
    assert store.release_request(digest_b, rid) is False  # 别的 key 释放不了
    assert store.claim_request(digest_a, rid) is False  # 占位仍未被释放
    assert store.release_request(digest_a, rid) is True  # 正确释放
    assert store.claim_request(digest_a, rid) is True   # 释放后可重新占位


def test_idempotent_hit_still_rejects_expired_or_revoked(client, monkeypatch):
    """幂等命中只跳过配额校验，过期/撤销依然 401。"""
    _patch_async_client(monkeypatch, FakeResponse(text='{"ok":1}'))
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()

    expired = auth.issue_key("idem-expired", 7, 5)
    expired_headers = {"X-License-Key": expired, "X-Request-Id": "idem-expired-1"}
    assert client.post("/v1/analyze", headers=expired_headers, json={}).status_code == 200
    _set_key_state(auth.hash_key(expired), expires_at=past)
    resp = client.post("/v1/analyze", headers=expired_headers, json={})
    assert resp.status_code == 401
    assert resp.json() == {"detail": "expired"}

    revoked = auth.issue_key("idem-revoked", 7, 5)
    revoked_headers = {"X-License-Key": revoked, "X-Request-Id": "idem-revoked-1"}
    assert client.post("/v1/analyze", headers=revoked_headers, json={}).status_code == 200
    _set_key_state(auth.hash_key(revoked), revoked=1)
    resp = client.post("/v1/analyze", headers=revoked_headers, json={})
    assert resp.status_code == 401
    assert resp.json() == {"detail": "revoked"}


def test_tokens_accumulate_from_upstream_usage(client, monkeypatch):
    """raw 带 usage.total_tokens=100，每次新轮次累加 100。"""
    plain = auth.issue_key("tokens-acc", 7, 10)
    digest = auth.hash_key(plain)
    _patch_async_client(
        monkeypatch,
        FakeResponse(text='{"usage":{"total_tokens":100}}', status_code=200),
    )
    for request_id in ("tok-1", "tok-2"):
        resp = client.post(
            "/v1/analyze",
            headers={"X-License-Key": plain, "X-Request-Id": request_id},
            json={"model": "m", "messages": []},
        )
        assert resp.status_code == 200

    stats = store.get_stats(digest)
    assert stats["token_quota"] == 0
    assert stats["tokens_used"] == 200
    verify = client.post("/v1/auth/verify", json={"license_key": plain})
    assert verify.status_code == 200
    assert verify.json()["token_quota"] == 0
    assert verify.json()["tokens_used"] == 200
    assert verify.json()["token_remaining"] == 0  # token_quota=0 的约定


def test_token_quota_exhausted_but_quota_query_readable(client, monkeypatch):
    """token 超限后 analyze/verify 401，quota 查询仍 200 且 remaining=0。"""
    plain = auth.issue_key("token-limited", 7, 10, token_quota=50)
    digest = auth.hash_key(plain)
    _patch_async_client(
        monkeypatch,
        FakeResponse(text='{"usage":{"total_tokens":100}}', status_code=200),
    )
    resp = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain, "X-Request-Id": "limited-1"},
        json={"model": "m", "messages": []},
    )
    assert resp.status_code == 200

    verify = client.post("/v1/auth/verify", json={"license_key": plain})
    assert verify.status_code == 401
    assert verify.json() == {"valid": False, "reason": "token_quota_exhausted"}

    analyze_again = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain, "X-Request-Id": "limited-2"},
        json={"model": "m", "messages": []},
    )
    assert analyze_again.status_code == 401
    assert analyze_again.json() == {"detail": "token_quota_exhausted"}

    quota = client.get("/v1/quota", headers={"X-License-Key": plain})
    assert quota.status_code == 200
    body = quota.json()
    assert body["token_quota"] == 50
    assert body["tokens_used"] == 100
    assert body["token_remaining"] == 0
    assert body["remaining"] == 8  # 完整题按新契约扣 2
    assert store.get_stats(digest)["used"] == 2


def test_legacy_token_quota_zero_is_unlimited(client, monkeypatch):
    """token_quota=0 的旧密钥不受 token 数限制。"""
    plain = auth.issue_key("legacy-zero", 7, 10, token_quota=0)  # 调用配额留余量
    _patch_async_client(
        monkeypatch,
        FakeResponse(text='{"usage":{"total_tokens":100000}}', status_code=200),
    )
    for i in range(3):
        resp = client.post(
            "/v1/analyze",
            headers={"X-License-Key": plain, "X-Request-Id": f"legacy-{i}"},
            json={"model": "m", "messages": []},
        )
        assert resp.status_code == 200
    assert store.get_stats(auth.hash_key(plain))["tokens_used"] == 300000
    assert client.post("/v1/auth/verify", json={"license_key": plain}).status_code == 200


def test_upstream_failure_refunds_quota_and_tokens(client, monkeypatch):
    """上游失败：本轮扣的配额和 token 都退还，且 tokens_used 不低于 0。"""
    plain = auth.issue_key("refund-both", 7, 5, token_quota=1000)
    digest = auth.hash_key(plain)
    raw = '{"usage":{"total_tokens":100}}'
    req = httpx.Request("POST", "https://upstream.test/v1/chat/completions")
    error = httpx.HTTPStatusError(
        "500 Server Error", request=req, response=httpx.Response(500, text=raw)
    )
    _patch_async_client(monkeypatch, FakeResponse(text=raw, status_code=500, error=error))

    resp = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain, "X-Request-Id": "fail-1"},
        json={"model": "m", "messages": []},
    )
    assert resp.status_code == 502
    stats = store.get_stats(digest)
    assert stats["used"] == 0
    assert stats["tokens_used"] == 0
    # 额外防御：即便重复退还也不会低于 0
    assert store.refund_tokens(digest, 999) is True
    assert store.get_stats(digest)["tokens_used"] == 0


def test_migration_adds_token_columns_without_losing_data(tmp_path, monkeypatch):
    """旧建表语句创建的库经 init_db 后补齐新列，老数据不丢且可重复迁移。"""
    db_path = tmp_path / "legacy.db"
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
                revoked     INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        con.execute(
            "INSERT INTO license_keys"
            "(key_hash, label, issued_at, expires_at, quota, used, revoked) "
            "VALUES (?, ?, ?, ?, ?, ?, 0)",
            ("legacy-hash", "legacy", "2026-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00", 7, 2),
        )
        con.commit()
    finally:
        con.close()

    monkeypatch.setenv("SERVER_DB_PATH", str(db_path))
    store.init_db()
    store.init_db()  # 幂等

    con = sqlite3.connect(str(db_path))
    try:
        columns = {row[1] for row in con.execute("PRAGMA table_info(license_keys)")}
        assert {"token_quota", "tokens_used"} <= columns
        row = con.execute(
            "SELECT label, quota, used, token_quota, tokens_used "
            "FROM license_keys WHERE key_hash = ?",
            ("legacy-hash",),
        ).fetchone()
        assert row == ("legacy", 7, 2, 0, 0)
        assert con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'request_ledger'"
        ).fetchone() is not None
        assert con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'charge_groups'"
        ).fetchone() is None  # 分组计费已移除，init_db 不再创建该表
    finally:
        con.close()
