"""FR-03 跨租户隔离：不同 key 使用相同 X-Request-Id 时各自独立校验与扣费。"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from server import app as app_module
from server import auth, store


class FakeResponse:
    def __init__(self, text: str, status_code: int = 200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _full_question_envelope(total_tokens: int = 20) -> str:
    """真实 DeepSeek 外壳：choices[0].message.content 内为完整非重复题业务 JSON。"""
    business = {
        "recognition": {"is_complete": True, "confidence": 0.99},
        "duplicate": {"is_duplicate": False, "similarity": 0.0},
        "questions": [{"id": "q1", "answer": "A"}],
    }
    return json.dumps(
        {
            "id": "chatcmpl-tenant-test",
            "object": "chat.completion",
            "model": "deepseek-flash",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(business, ensure_ascii=False),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 12,
                "completion_tokens": 8,
                "total_tokens": total_tokens,
            },
        },
        ensure_ascii=False,
    )


def _patch_upstream(monkeypatch, raw: str) -> None:
    class FakeAsyncClient:
        async def post(self, url, headers=None, json=None, timeout=None):
            return FakeResponse(raw)

        async def aclose(self):
            return None

    fake = FakeAsyncClient()
    monkeypatch.setattr(app_module, "_UPSTREAM_CLIENT", fake)
    monkeypatch.setattr(app_module, "build_upstream_client", lambda: fake)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://upstream.test/v1/")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    monkeypatch.setenv("SERVER_TIMEOUT", "5")
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    # FR-03 限流有专项测试；跨租户幂等回归使用宽松阈值。
    monkeypatch.setenv("SERVER_TENANT_MAX_CONCURRENCY", "100")
    monkeypatch.setenv("SERVER_TENANT_RATE_PER_SEC", "1000")
    monkeypatch.setenv("SERVER_TENANT_BURST", "1000")
    monkeypatch.setenv("SERVER_GLOBAL_MAX_CONCURRENCY", "100")
    app_module._RATE_LIMITER.reset()
    with TestClient(app_module.app) as c:
        yield c


def test_cross_tenant_same_request_id_charges_both(client, monkeypatch):
    """A、B 两把 key 使用相同 X-Request-Id 各自扣 2 次并独立累加 token。"""
    plain_a = auth.issue_key("tenant-a", 7, 10, token_quota=1000)
    plain_b = auth.issue_key("tenant-b", 7, 10, token_quota=1000)
    digest_a, digest_b = auth.hash_key(plain_a), auth.hash_key(plain_b)
    raw = _full_question_envelope(total_tokens=20)
    _patch_upstream(monkeypatch, raw)

    shared_rid = "shared-request-id"
    payload = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    resp_a = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain_a, "X-Request-Id": shared_rid},
        json=payload,
    )
    resp_b = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain_b, "X-Request-Id": shared_rid},
        json=payload,
    )
    assert resp_a.status_code == 200
    assert resp_b.status_code == 200
    assert resp_a.json() == {"ok": True, "raw": raw}
    assert resp_b.json() == {"ok": True, "raw": raw}

    stats_a, stats_b = store.get_stats(digest_a), store.get_stats(digest_b)
    assert stats_a["used"] == 2 and stats_a["tokens_used"] == 20
    assert stats_b["used"] == 2 and stats_b["tokens_used"] == 20

    # 同租户同 request_id 重放仍幂等，不重复扣费/累加 token。
    replay_a = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain_a, "X-Request-Id": shared_rid},
        json=payload,
    )
    assert replay_a.status_code == 200
    assert store.get_stats(digest_a)["used"] == 2
    assert store.get_stats(digest_a)["tokens_used"] == 20
    assert store.get_stats(digest_b)["used"] == 2


def test_cross_tenant_concurrent_same_request_id_charges_both(client, monkeypatch):
    """双租户并发相同 X-Request-Id：两把 key 均按完整题扣 2 并累加 token。"""
    plain_a = auth.issue_key("tenant-a-conc", 7, 10)
    plain_b = auth.issue_key("tenant-b-conc", 7, 10)
    digest_a, digest_b = auth.hash_key(plain_a), auth.hash_key(plain_b)
    _patch_upstream(monkeypatch, _full_question_envelope(total_tokens=20))
    payload = {"model": "m", "messages": []}
    shared_rid = "shared-concurrent-rid"
    barrier = threading.Barrier(2)

    def fire(plain):
        with TestClient(app_module.app) as c:
            barrier.wait()
            return c.post(
                "/v1/analyze",
                headers={"X-License-Key": plain, "X-Request-Id": shared_rid},
                json=payload,
            ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(fire, [plain_a, plain_b]))

    assert statuses == [200, 200]
    assert store.get_stats(digest_a)["used"] == 2
    assert store.get_stats(digest_a)["tokens_used"] == 20
    assert store.get_stats(digest_b)["used"] == 2
    assert store.get_stats(digest_b)["tokens_used"] == 20
