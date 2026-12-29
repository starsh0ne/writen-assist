"""FR-03 服务端限流与防滥用专项测试。

沿用 TestClient + 临时 DB + 假上游方式；不访问真实网络，不触碰真实 data/server.db。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from server import app as app_module
from server import auth, config, rate_limit, store

PAYLOAD = {"model": "client-model", "messages": [{"role": "user", "content": "hi"}]}
FULL_JSON = json.dumps(
    {
        "id": "rl-test",
        "choices": [{"message": {"content": '{"recognition":{"is_complete":true}}'}}],
        "usage": {"total_tokens": 20},
    }
)
RATE_ENV_NAMES = (
    "SERVER_TENANT_MAX_CONCURRENCY",
    "SERVER_TENANT_RATE_PER_SEC",
    "SERVER_TENANT_BURST",
    "SERVER_GLOBAL_MAX_CONCURRENCY",
)


class FakeResponse:
    def __init__(self, text: str = FULL_JSON, status_code: int = 200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("POST", "https://upstream.test/chat/completions"),
                response=httpx.Response(self.status_code),
            )


class GatedFakeAsyncClient:
    """可控上游：前 gate_first 次调用阻塞在 gate 上，用于构造真实并发 in-flight。"""

    def __init__(self, raw: str = FULL_JSON, gate_first: int = 0):
        self.raw = raw
        self.gate_first = gate_first
        self.calls = 0
        self.entered = threading.Event()
        self._gate: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    async def post(self, url, headers=None, json=None, timeout=None):
        self.calls += 1
        if self.calls <= self.gate_first:
            if self._gate is None:
                self._loop = asyncio.get_running_loop()
                self._gate = asyncio.Event()
            if self.calls == self.gate_first:
                self.entered.set()
            await self._gate.wait()
        return FakeResponse(self.raw)

    def open_gate(self) -> None:
        if self._gate is not None and self._loop is not None:
            self._loop.call_soon_threadsafe(self._gate.set)

    async def aclose(self):
        return None


def _patch_upstream(monkeypatch, *, gate_first: int = 0) -> GatedFakeAsyncClient:
    fake = GatedFakeAsyncClient(gate_first=gate_first)
    monkeypatch.setattr(app_module, "_UPSTREAM_CLIENT", fake)
    monkeypatch.setattr(app_module, "build_upstream_client", lambda: fake)
    return fake


@pytest.fixture
def client(tmp_path, monkeypatch):
    """独立临时 DB + 默认限流建议初值（清理可能遗留的限流环境变量）。"""
    for name in RATE_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://upstream.test/v1/")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    monkeypatch.setenv("SERVER_TIMEOUT", "5")
    app_module._RATE_LIMITER.reset()
    with TestClient(app_module.app) as c:
        yield c
    app_module._RATE_LIMITER.reset()


def _headers(plain: str, rid: str | None = None) -> dict[str, str]:
    headers = {"X-License-Key": plain}
    if rid is not None:
        headers["X-Request-Id"] = rid
    return headers


def _assert_429(resp, reason: str, plain: str) -> None:
    assert resp.status_code == 429
    assert resp.json() == {
        "detail": "rate_limited",
        "reason": reason,
        "message": "服务繁忙，请稍后再试",
    }
    assert int(resp.headers["Retry-After"]) >= 1
    assert plain not in resp.text
    assert "test-deepseek-key" not in resp.text


def _db_rows(db_path, sql: str, params: tuple = ()) -> list[tuple]:
    con = sqlite3.connect(str(db_path))
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def test_tenant_concurrency_limit_returns_429(client, monkeypatch):
    """每租户并发上限 2：第 3 路起 429 tenant_concurrency，上游调用数不超过 2，释放后恢复 200。"""
    monkeypatch.setenv("SERVER_TENANT_MAX_CONCURRENCY", "2")
    monkeypatch.setenv("SERVER_TENANT_RATE_PER_SEC", "1000")  # 隔离并发维度
    monkeypatch.setenv("SERVER_TENANT_BURST", "1000")
    monkeypatch.setenv("SERVER_GLOBAL_MAX_CONCURRENCY", "8")
    assert config.get_tenant_max_concurrency() == 2

    plain = auth.issue_key("rl-tenant-concurrency", 7, 100)
    fake = _patch_upstream(monkeypatch, gate_first=2)
    headers_list = [_headers(plain, f"rl-tc-{i}") for i in range(5)]
    responses: list[httpx.Response] = []
    lock = threading.Lock()
    arrived = threading.Event()

    def fire(headers: dict[str, str]) -> httpx.Response:
        resp = client.post("/v1/analyze", headers=headers, json=PAYLOAD)
        with lock:
            responses.append(resp)
            if len(responses) >= 3:
                arrived.set()
        return resp

    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(fire, h) for h in headers_list]
        try:
            assert arrived.wait(timeout=5), "应有 3 个请求立即返回（含 429）"
            assert fake.entered.wait(timeout=5)
            assert fake.calls == 2
            early = list(responses)
            assert len(early) == 3
            for resp in early:
                _assert_429(resp, "tenant_concurrency", plain)
        finally:
            fake.open_gate()
        all_responses = [f.result(timeout=5) for f in futures]

    assert sorted(r.status_code for r in all_responses) == [200, 200, 429, 429, 429]
    assert fake.calls == 2
    # 释放连接后可恢复 200
    recovered = client.post("/v1/analyze", headers=_headers(plain, "rl-tc-recover"), json=PAYLOAD)
    assert recovered.status_code == 200
    assert fake.calls == 3


def test_tenant_rate_limit_and_isolation(client, monkeypatch):
    """建议初值 1.0 token/s + 桶容量 2：单租户第 3 次触发 tenant_rate，另一租户不受影响。"""
    assert config.get_tenant_rate_per_sec() == 1.0
    assert config.get_tenant_burst() == 2
    plain_a = auth.issue_key("rl-rate-a", 7, 100)
    plain_b = auth.issue_key("rl-rate-b", 7, 100)
    fake = _patch_upstream(monkeypatch)

    for i in range(2):
        assert client.post(
            "/v1/analyze", headers=_headers(plain_a, f"rate-a-{i}"), json=PAYLOAD
        ).status_code == 200
    denied = client.post("/v1/analyze", headers=_headers(plain_a, "rate-a-2"), json=PAYLOAD)
    _assert_429(denied, "tenant_rate", plain_a)

    # 同一时刻另一租户按 key_hash 隔离，令牌桶独立
    for i in range(2):
        assert client.post(
            "/v1/analyze", headers=_headers(plain_b, f"rate-b-{i}"), json=PAYLOAD
        ).status_code == 200
    assert fake.calls == 4


def test_global_concurrency_limit(client, monkeypatch):
    """多租户合计超过全局上限（调低为 2 验证配置读取）时触发 global_concurrency。"""
    monkeypatch.setenv("SERVER_GLOBAL_MAX_CONCURRENCY", "2")
    monkeypatch.setenv("SERVER_TENANT_MAX_CONCURRENCY", "10")
    monkeypatch.setenv("SERVER_TENANT_RATE_PER_SEC", "1000")
    monkeypatch.setenv("SERVER_TENANT_BURST", "1000")
    assert config.get_global_max_concurrency() == 2

    keys = [auth.issue_key(f"rl-global-{i}", 7, 100) for i in range(3)]
    fake = _patch_upstream(monkeypatch, gate_first=2)
    headers_list = [_headers(keys[i], f"global-{i}") for i in range(3)]
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            pool.submit(client.post, "/v1/analyze", headers=h, json=PAYLOAD) for h in headers_list
        ]
        try:
            assert fake.entered.wait(timeout=5)
            # 等待 1 个 429 返回
            deadline = time.monotonic() + 5
            limited = []
            while time.monotonic() < deadline:
                limited = [f.result() for f in futures if f.done() and f.result().status_code == 429]
                if limited:
                    break
                time.sleep(0.01)
            assert fake.calls == 2
            assert len(limited) == 1
            _assert_429(limited[0], "global_concurrency", keys[2])
        finally:
            fake.open_gate()
        responses = [f.result(timeout=5) for f in futures]

    assert sorted(r.status_code for r in responses) == [200, 200, 429]
    # 释放后恢复
    assert client.post(
        "/v1/analyze", headers=_headers(keys[2], "global-recover"), json=PAYLOAD
    ).status_code == 200


def test_429_no_charge_no_upstream_no_ledger_leak(client, monkeypatch):
    """429 不扣配额/token/不打上游/不写 success 流水，且释放 X-Request-Id 占位。"""
    monkeypatch.setenv("SERVER_TENANT_MAX_CONCURRENCY", "2")
    monkeypatch.setenv("SERVER_TENANT_RATE_PER_SEC", "1000")
    monkeypatch.setenv("SERVER_TENANT_BURST", "1000")
    monkeypatch.setenv("SERVER_GLOBAL_MAX_CONCURRENCY", "8")

    plain = auth.issue_key("rl-no-charge", 7, 100)
    digest = auth.hash_key(plain)
    fake = _patch_upstream(monkeypatch, gate_first=2)
    retry_rid = "rl-429-retry-rid"

    def snapshot():
        stats = store.get_stats(digest)
        logs = _db_rows(config.get_db_path(), "SELECT status, error_type FROM usage_logs")
        ledger = _db_rows(
            config.get_db_path(),
            "SELECT request_id FROM request_ledger WHERE key_hash = ?",
            (digest,),
        )
        return (stats["used"], stats["tokens_used"], logs, fake.calls, ledger)

    with ThreadPoolExecutor(max_workers=2) as pool:
        hold_futures = [
            pool.submit(client.post, "/v1/analyze", headers=_headers(plain, rid), json=PAYLOAD)
            for rid in ("rl-hold-1", "rl-hold-2")
        ]
        try:
            assert fake.entered.wait(timeout=5), f"fake.calls={fake.calls}"
            # 2 路合法请求已占位并阻塞在上游；以 429 请求发出前的状态为基线
            before = snapshot()
            # 第 3 路带 X-Request-Id，必然撞上 tenant_concurrency 429
            limited = client.post("/v1/analyze", headers=_headers(plain, retry_rid), json=PAYLOAD)
            _assert_429(limited, "tenant_concurrency", plain)
            # 429 请求前后：used / tokens_used / usage_logs / 上游调用数 / request_ledger 均不变
            assert snapshot() == before
            assert (retry_rid,) not in snapshot()[4]
        finally:
            fake.open_gate()
        responses = [f.result(timeout=5) for f in hold_futures]

    assert sorted(r.status_code for r in responses) == [200, 200]
    assert fake.calls == 2
    # 2 路成功请求：完整题各扣 2、各累加 20 token、各写一条 success 日志
    stats = store.get_stats(digest)
    assert stats["used"] == 4
    assert stats["tokens_used"] == 40
    assert len(_db_rows(config.get_db_path(), "SELECT status FROM usage_logs WHERE status='success'")) == 2
    assert (retry_rid,) not in _db_rows(
        config.get_db_path(), "SELECT request_id FROM request_ledger WHERE key_hash = ?", (digest,)
    )

    # 同一 request_id 重试应能正常 200 且只扣一次（不残留占位、不重复扣费）
    retried = client.post("/v1/analyze", headers=_headers(plain, retry_rid), json=PAYLOAD)
    assert retried.status_code == 200
    assert store.get_stats(digest)["used"] == 6
    assert store.get_stats(digest)["tokens_used"] == 60
    assert fake.calls == 3
    assert _db_rows(
        config.get_db_path(), "SELECT request_id FROM request_ledger WHERE key_hash = ?", (digest,)
    ).count((retry_rid,)) == 1
    # 再次同 request_id 重放走响应缓存幂等命中，零上游、零扣费（S1 新口径）
    replay = client.post("/v1/analyze", headers=_headers(plain, retry_rid), json=PAYLOAD)
    assert replay.status_code == 200
    assert replay.json() == retried.json()
    assert store.get_stats(digest)["used"] == 6
    assert fake.calls == 3


def test_quota_exhausted_still_401(client, monkeypatch):
    """额度/token 耗尽与认证失败仍为 401，与 429 完全分离且不消耗限流计数。"""
    fake = _patch_upstream(monkeypatch)
    limiter = app_module._RATE_LIMITER

    assert client.post(
        "/v1/analyze", headers={"X-License-Key": "sk-not-exist"}, json=PAYLOAD
    ).status_code == 401

    quota_key = auth.issue_key("rl-quota-exhausted", 7, 1)
    quota_hash = auth.hash_key(quota_key)
    assert store.consume_quota(quota_hash) is True
    resp = client.post("/v1/analyze", headers=_headers(quota_key, "qe-1"), json=PAYLOAD)
    assert resp.status_code == 401
    assert resp.json() == {"detail": "quota_exhausted"}

    token_key = auth.issue_key("rl-token-exhausted", 7, 10, token_quota=5)
    token_hash = auth.hash_key(token_key)
    assert store.add_tokens(token_hash, 5) is True
    resp = client.post("/v1/analyze", headers=_headers(token_key, "te-1"), json=PAYLOAD)
    assert resp.status_code == 401
    assert resp.json() == {"detail": "token_quota_exhausted"}

    assert fake.calls == 0
    assert limiter._global_inflight == 0
    for digest in (quota_hash, token_hash):
        state = limiter._tenants.get(digest)
        assert state is None or state.tokens == float(config.get_tenant_burst())
        assert state is None or state.inflight == 0


def test_rate_limit_config_defaults_and_invalid_fallback(monkeypatch):
    """四个阈值默认即建议初值；空值、非法值、<=0 均回落默认且不抛错。"""
    for name in RATE_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    assert config.get_tenant_max_concurrency() == 2
    assert config.get_tenant_rate_per_sec() == 1.0
    assert config.get_tenant_burst() == 2
    assert config.get_global_max_concurrency() == 8

    invalid = {
        "SERVER_TENANT_MAX_CONCURRENCY": ("", "abc", "0", "-3", "1.5"),
        "SERVER_TENANT_RATE_PER_SEC": ("", "abc", "0", "-1", "nan", "inf"),
        "SERVER_TENANT_BURST": ("", "abc", "0", "-5", "2.0"),
        "SERVER_GLOBAL_MAX_CONCURRENCY": ("", "abc", "0", "-8"),
    }
    for name, values in invalid.items():
        for value in values:
            monkeypatch.setenv(name, value)
            assert config.get_tenant_max_concurrency() == 2
            assert config.get_tenant_rate_per_sec() == 1.0
            assert config.get_tenant_burst() == 2
            assert config.get_global_max_concurrency() == 8
    for name in RATE_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setenv("SERVER_TENANT_MAX_CONCURRENCY", "4")
    monkeypatch.setenv("SERVER_TENANT_RATE_PER_SEC", "2.5")
    monkeypatch.setenv("SERVER_TENANT_BURST", "6")
    monkeypatch.setenv("SERVER_GLOBAL_MAX_CONCURRENCY", "16")
    assert config.get_tenant_max_concurrency() == 4
    assert config.get_tenant_rate_per_sec() == 2.5
    assert config.get_tenant_burst() == 6
    assert config.get_global_max_concurrency() == 16


def test_rate_limiter_atomic_acquire_and_release():
    """asyncio.gather 并发压测：检查+占用原子，恰好放行上限个请求；release 幂等安全。"""
    limiter = rate_limit.RateLimiter(
        tenant_max_concurrency=3,
        tenant_rate_per_sec=1000.0,
        tenant_burst=100,
        global_max_concurrency=10,
    )
    async def _burst() -> list[rate_limit.RateLimitDecision]:
        return await asyncio.gather(*(limiter.acquire("tenant-a") for _ in range(20)))

    decisions = asyncio.run(_burst())
    assert sum(d.allowed for d in decisions) == 3
    denied = [d for d in decisions if not d.allowed]
    assert len(denied) == 17
    assert all(d == rate_limit.RateLimitDecision(False, 1, "tenant_concurrency") for d in denied)

    for _ in range(3):
        limiter.release("tenant-a")
    limiter.release("tenant-a")  # 多余 release 幂等，计数不低于 0
    assert limiter._global_inflight == 0
    assert limiter._tenants["tenant-a"].inflight == 0

    async def _two() -> list[rate_limit.RateLimitDecision]:
        return await asyncio.gather(*(limiter.acquire("tenant-a") for _ in range(2)))

    assert all(d.allowed for d in asyncio.run(_two()))
    limiter.reset()
    assert limiter._tenants == {} and limiter._global_inflight == 0


def test_rate_limiter_retry_after_calculation(monkeypatch):
    """速率受限的 Retry-After 为距离下一令牌的向上取整秒数（最小 1），且 429 不扣令牌。"""
    clock = [100.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: clock[0])

    limiter = rate_limit.RateLimiter(
        tenant_max_concurrency=5,
        tenant_rate_per_sec=1.0,
        tenant_burst=1,
        global_max_concurrency=5,
    )
    assert asyncio.run(limiter.acquire("t")).allowed
    assert asyncio.run(limiter.acquire("t")) == rate_limit.RateLimitDecision(
        False, 1, "tenant_rate"
    )
    clock[0] += 0.25
    assert asyncio.run(limiter.acquire("t")) == rate_limit.RateLimitDecision(
        False, 1, "tenant_rate"
    )
    assert limiter._tenants["t"].tokens == pytest.approx(0.25)  # 429 不消耗令牌
    clock[0] += 0.75
    assert asyncio.run(limiter.acquire("t")).allowed
    limiter.release("t")
    limiter.release("t")

    slow = rate_limit.RateLimiter(
        tenant_max_concurrency=5,
        tenant_rate_per_sec=0.5,
        tenant_burst=2,
        global_max_concurrency=5,
    )
    assert asyncio.run(slow.acquire("t")).allowed
    assert asyncio.run(slow.acquire("t")).allowed
    assert asyncio.run(slow.acquire("t")) == rate_limit.RateLimitDecision(False, 2, "tenant_rate")
    clock[0] += 1.0
    assert asyncio.run(slow.acquire("t")) == rate_limit.RateLimitDecision(False, 1, "tenant_rate")
    clock[0] += 1.0
    assert asyncio.run(slow.acquire("t")).allowed
    slow.release("t")
    slow.release("t")


def test_rate_limiter_global_concurrency_decision():
    """全局并发按所有租户的 in-flight 总数判定，租户间互不影响令牌桶。"""
    limiter = rate_limit.RateLimiter(
        tenant_max_concurrency=5,
        tenant_rate_per_sec=1000.0,
        tenant_burst=100,
        global_max_concurrency=2,
    )
    assert asyncio.run(limiter.acquire("a")).allowed
    assert asyncio.run(limiter.acquire("b")).allowed
    assert asyncio.run(limiter.acquire("c")) == rate_limit.RateLimitDecision(
        False, 1, "global_concurrency"
    )
    assert limiter._global_inflight == 2
    limiter.release("b")  # 全局空出 1 个槽
    assert asyncio.run(limiter.acquire("a")).allowed  # "a" 仍有空闲租户并发槽与令牌
    assert asyncio.run(limiter.acquire("c")) == rate_limit.RateLimitDecision(
        False, 1, "global_concurrency"
    )
    limiter.release("a")
    limiter.release("a")
    assert limiter._global_inflight == 0


def test_rate_limiter_idle_eviction(monkeypatch):
    """C5：inflight==0 且空闲 >3600s 的租户被惰性淘汰；in-flight 租户绝不被淘汰。"""
    clock = [1000.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: clock[0])
    limiter = rate_limit.RateLimiter(
        tenant_max_concurrency=3,
        tenant_rate_per_sec=1.0,
        tenant_burst=2,
        global_max_concurrency=10,
    )

    # 空闲租户：恰好 3600s 时严格 > 不成立，状态对象不被淘汰；超过后重建令牌桶
    assert asyncio.run(limiter.acquire("idle")).allowed
    limiter.release("idle")
    state = limiter._tenants["idle"]
    state.tokens = 0.0
    state.marker = "original"  # 淘汰后新建的状态不带该标记
    clock[0] += 3600.0
    assert asyncio.run(limiter.acquire("idle")).allowed
    assert limiter._tenants["idle"] is state
    assert getattr(limiter._tenants["idle"], "marker", "") == "original"
    limiter.release("idle")
    state.tokens = 0.0
    state.updated_at = clock[0] - 3601.0  # 模拟此后 3601s 无任何请求
    assert asyncio.run(limiter.acquire("idle")).allowed
    assert not hasattr(limiter._tenants["idle"], "marker")
    assert limiter._tenants["idle"].tokens == pytest.approx(1.0)
    limiter.release("idle")

    # in-flight 租户即使 updated_at 很旧也不得淘汰，并发计数与令牌状态保持
    assert asyncio.run(limiter.acquire("busy")).allowed
    limiter._tenants["busy"].updated_at = clock[0] - 10000.0
    limiter._tenants["busy"].tokens = 0.0
    assert asyncio.run(limiter.acquire("busy")).allowed
    busy_state = limiter._tenants["busy"]
    assert busy_state.inflight == 2
    assert busy_state.updated_at == clock[0]
    assert busy_state.tokens == pytest.approx(1.0)
    limiter.release("busy")
    limiter.release("busy")
    limiter.reset()
    assert limiter._tenants == {} and limiter._global_inflight == 0


def test_rate_limiter_capacity_sweep(monkeypatch):
    """C5：_tenants 超过 10000 条时全量 sweep 清理空闲过期项，保留 in-flight 项。"""
    clock = [50000.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: clock[0])
    limiter = rate_limit.RateLimiter(
        tenant_max_concurrency=3,
        tenant_rate_per_sec=1000.0,
        tenant_burst=10,
        global_max_concurrency=20,
    )

    for i in range(rate_limit.MAX_TENANT_STATES + 5):
        limiter._tenants[f"tenant-{i}"] = rate_limit._TenantState(
            tokens=1.0, updated_at=clock[0] - 3601.0, inflight=0
        )
    limiter._tenants["active-1"] = rate_limit._TenantState(
        tokens=1.0, updated_at=clock[0] - 7200.0, inflight=1
    )
    limiter._tenants["active-2"] = rate_limit._TenantState(
        tokens=1.0, updated_at=clock[0] - 7200.0, inflight=2
    )
    limiter._global_inflight = 3
    assert len(limiter._tenants) > rate_limit.MAX_TENANT_STATES

    assert asyncio.run(limiter.acquire("new-tenant")).allowed
    assert set(limiter._tenants) == {"active-1", "active-2", "new-tenant"}
    assert limiter._tenants["active-1"].inflight == 1
    assert limiter._tenants["active-2"].inflight == 2
    assert limiter._global_inflight == 4
    limiter.release("active-1")
    limiter.release("active-2")
    limiter.release("active-2")
    limiter.release("new-tenant")
    limiter.reset()
    assert limiter._tenants == {} and limiter._global_inflight == 0
