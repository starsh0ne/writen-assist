"""阶段 2（S2 / S3）专项测试：请求体上限、chunked 流式边界、三层图片校验、X-Request-Id 校验。

全部使用本地假上游，不访问真实网络；断言 413/400 不打上游、不占并发、不扣费、不写流水。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import sqlite3
import tracemalloc

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from server import app as app_module
from server import auth, config, store

MIB = 1024 * 1024
PAYLOAD_TOO_LARGE_BODY = {
    "detail": "payload_too_large",
    "message": "请求内容过大，请稍后重试",
}


class _FakeResponse:
    def __init__(self, text: str):
        self.text = text
        self.status_code = 200

    def raise_for_status(self) -> None:
        return None


class _RecordingUpstream:
    """记录每次上游 post 的 json 参数，返回固定完整题响应。"""

    def __init__(self, raw: str):
        self.raw = raw
        self.calls: list[dict] = []

    async def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return _FakeResponse(self.raw)

    async def aclose(self):
        return None


def _business() -> dict:
    return {
        "recognition": {"is_complete": True, "confidence": 0.99},
        "duplicate": {"is_duplicate": False, "similarity": 0.0},
        "answer": {"answer": "A. 2"},
    }


def _good_raw(tokens: int = 10) -> str:
    return json.dumps(
        {
            "id": "chatcmpl-s2",
            "choices": [{"message": {"role": "assistant", "content": json.dumps(_business())}}],
            "usage": {"total_tokens": tokens},
        },
        ensure_ascii=False,
    )


def _b64_of_size(size: int) -> str:
    """生成指定Base64字符长度的确定性内容（实际字节数约 size*3/4）。"""
    raw_bytes = (size // 4) * 3
    return base64.b64encode(b"A" * raw_bytes).decode("ascii")


def _image_payload(image_count: int, b64_size: int, *, marker: str = "s2") -> dict:
    b64 = _b64_of_size(b64_size)
    parts = [
        {
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{b64}"},
        }
        for _ in range(image_count)
    ]
    return {
        "model": "client-specified-model",
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "marker": marker,
        "messages": [
            {"role": "system", "content": "保持原样"},
            {
                "role": "user",
                "content": [{"type": "text", "text": "请识别题目"}] + parts,
            },
        ],
    }


def _db_rows(sql: str, params: tuple = ()) -> list[tuple]:
    con = sqlite3.connect(str(store.get_db_path()))
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """每个用例独立临时 DB 与环境变量，返回（client, 假上游, 明文 key）。"""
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
    upstream = _RecordingUpstream(_good_raw())
    monkeypatch.setattr(app_module, "_UPSTREAM_CLIENT", upstream)
    monkeypatch.setattr(app_module, "build_upstream_client", lambda: upstream)
    app_module._RATE_LIMITER.reset()
    with TestClient(app_module.app) as client:
        plain = auth.issue_key("s2-tester", 7, 100)
        yield client, upstream, plain


def _assert_no_side_effects(upstream: _RecordingUpstream, plain: str, status: str) -> None:
    """413/400 不占并发、不扣费、不写流水、不写 ledger。"""
    assert upstream.calls == []
    assert _db_rows("SELECT status FROM usage_logs") == []
    assert _db_rows("SELECT request_id FROM request_ledger") == []
    stats = store.get_stats(auth.hash_key(plain))
    assert stats["used"] == 0
    assert stats["tokens_used"] == 0
    assert app_module._RATE_LIMITER._global_inflight == 0
    tenant_state = app_module._RATE_LIMITER._tenants.get(auth.hash_key(plain))
    assert tenant_state is None or tenant_state.inflight == 0
    assert status in ("payload_too_large", "invalid_request_id")


def _headers(plain: str, rid: str | None = None) -> dict[str, str]:
    headers = {"X-License-Key": plain, "Content-Type": "application/json"}
    if rid is not None:
        headers["X-Request-Id"] = rid
    return headers


def test_fixed_length_over_8mib_returns_413_and_logs(env, caplog):
    client, upstream, plain = env
    body = json.dumps({"padding": "A" * (9 * MIB)}).encode("utf-8")
    assert len(body) > 8 * MIB
    with caplog.at_level(logging.WARNING, logger="server.app"):
        resp = client.post("/v1/analyze", content=body, headers=_headers(plain))
    assert resp.status_code == 413
    assert resp.json() == PAYLOAD_TOO_LARGE_BODY
    assert "payload_too_large" in caplog.text
    assert "rate_limited" not in caplog.text
    _assert_no_side_effects(upstream, plain, "payload_too_large")


@pytest.mark.parametrize("size_mib", [10, 32])
def test_non_json_chunked_oversized_returns_413_without_422(env, caplog, monkeypatch, size_mib):
    """非 JSON chunked 超长 body 在 FastAPI 解析前即 413，不产生 422、不打上游。"""
    client, upstream, plain = env
    read_sizes: list[int] = []
    orig_body = Request.body

    async def traced_body(self):
        data = await orig_body(self)
        read_sizes.append(len(data))
        return data

    monkeypatch.setattr(Request, "body", traced_body)
    chunks = [b"x" * (1 * MIB) for _ in range(size_mib)]
    headers = _headers(plain)
    headers["Transfer-Encoding"] = "chunked"
    with caplog.at_level(logging.WARNING, logger="server.app"):
        resp = client.post("/v1/analyze", content=iter(chunks), headers=headers)
    assert resp.status_code == 413, resp.text
    assert resp.json() == PAYLOAD_TOO_LARGE_BODY
    assert read_sizes == []  # FastAPI 未解析 body，故不可能出现 422 json_invalid
    assert "payload_too_large source=streamed_bytes" in caplog.text
    _assert_no_side_effects(upstream, plain, "payload_too_large")


@pytest.mark.parametrize("size_mib", [10, 32])
def test_asgi_middleware_stops_reading_and_bounds_memory(env, size_mib):
    """直接驱动 ASGI receive：超限立即停止读取，峰值内存与输入大小无关。"""
    _, upstream, plain = env
    receive_calls = 0

    async def receive():
        nonlocal receive_calls
        receive_calls += 1
        return {"type": "http.request", "body": b"x" * (1 * MIB), "more_body": True}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def downstream(scope, receive, send):
        raise AssertionError("超限请求不得进入下游 FastAPI")

    scope = {
        "type": "http",
        "path": "/v1/analyze",
        "headers": [(b"transfer-encoding", b"chunked")],
    }
    middleware = app_module.BodyLimitASGIMiddleware(downstream)
    tracemalloc.start()
    try:
        asyncio.run(middleware(scope, receive, send))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert sent[0]["status"] == 413
    assert receive_calls == 9  # 8 MiB 放行 + 第 9 块超限即停，未消费剩余 23 MiB
    assert peak < 20 * MIB
    assert upstream.calls == []


def test_chunked_four_images_returns_200_with_complete_body(env):
    """chunked 无 Content-Length 时 Body(...) 解析出的字段必须完整、未被读空。"""
    client, upstream, plain = env
    # 4 张 ~550 KB base64 图片，总请求约 2.2 MB（对齐真实重试链）。
    payload = _image_payload(4, 550 * 1024, marker="chunked-four-images")
    raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    assert 2 * 1024 * 1024 < len(raw_bytes) < 8 * MIB
    chunks = [raw_bytes[i : i + 64 * 1024] for i in range(0, len(raw_bytes), 64 * 1024)]
    headers = _headers(plain)
    headers["Transfer-Encoding"] = "chunked"
    resp = client.post("/v1/analyze", content=iter(chunks), headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True, "raw": upstream.raw}
    assert len(upstream.calls) == 1
    sent = upstream.calls[0]["json"]
    assert sent["marker"] == "chunked-four-images"
    assert sent["temperature"] == 0.2
    assert sent["response_format"] == {"type": "json_object"}
    assert sent["model"] == "deepseek-flash"
    user_content = sent["messages"][1]["content"]
    assert user_content[0]["type"] == "text"
    image_urls = [p["image_url"]["url"] for p in user_content[1:]]
    assert len(image_urls) == 4
    assert image_urls == [
        p["image_url"]["url"]
        for p in payload["messages"][1]["content"][1:]
    ]
    assert store.get_stats(auth.hash_key(plain))["used"] == 2


def test_fixed_length_four_images_valid_returns_200(env):
    client, upstream, plain = env
    payload = _image_payload(4, 550 * 1024, marker="fixed-four-images")
    raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    assert 2 * 1024 * 1024 < len(raw_bytes) < 8 * MIB
    resp = client.post("/v1/analyze", content=raw_bytes, headers=_headers(plain))
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True, "raw": upstream.raw}
    assert len(upstream.calls) == 1
    assert upstream.calls[0]["json"]["marker"] == "fixed-four-images"
    assert len(upstream.calls[0]["json"]["messages"][1]["content"]) == 5
    assert _db_rows("SELECT status FROM usage_logs") == [("success",)]
    assert store.get_stats(auth.hash_key(plain))["used"] == 2


@pytest.mark.parametrize(
    "case_name, image_count, b64_size",
    [
        ("eight_images_total_base64_over_7mib", 8, 920 * 1024),
        ("single_data_url_over_2mib", 1, 2150 * 1024),
        ("more_than_eight_images", 9, 1024),
    ],
)
def test_image_layer_limits_return_413(env, case_name, image_count, b64_size):
    client, upstream, plain = env
    payload = _image_payload(image_count, b64_size, marker=case_name)
    raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    assert len(raw_bytes) < 8 * MIB, "此用例须确保未触发 8 MiB 总上限，专门验证图片层校验"
    resp = client.post("/v1/analyze", content=raw_bytes, headers=_headers(plain))
    assert resp.status_code == 413, (case_name, resp.text)
    assert resp.json() == PAYLOAD_TOO_LARGE_BODY
    _assert_no_side_effects(upstream, plain, "payload_too_large")


@pytest.mark.parametrize(
    "bad_rid",
    [
        "a" * 1024,
        "has space",
        "中文-id".encode("utf-8"),
        "ctrl\x00char",
        "ctrl\nchar",
        "pct%id",
        "bad@id",
        "slash/id",
    ],
)
def test_invalid_request_id_returns_400_without_ledger(env, bad_rid):
    client, upstream, plain = env
    payload = _image_payload(1, 1024)
    resp = client.post(
        "/v1/analyze",
        json=payload,
        headers=_headers(plain, bad_rid),
    )
    assert resp.status_code == 400, (repr(bad_rid), resp.text)
    assert resp.json() == {"detail": "invalid_request_id"}
    _assert_no_side_effects(upstream, plain, "invalid_request_id")


@pytest.mark.parametrize(
    "rid",
    ["AbC_09.-", "..", "a" * 128, "A-Za-z0-9._-" * 10 + "ABCD"],
)
def test_valid_request_id_is_idempotent(env, rid):
    assert 1 <= len(rid) <= 128
    client, upstream, plain = env
    payload = _image_payload(1, 1024)
    headers = _headers(plain, rid)
    first = client.post("/v1/analyze", json=payload, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json() == {"ok": True, "raw": upstream.raw}
    second = client.post("/v1/analyze", json=payload, headers=headers)
    assert second.status_code == 200, second.text
    assert second.json() == {"ok": True, "raw": upstream.raw}
    assert len(upstream.calls) == 1
    assert store.get_stats(auth.hash_key(plain))["used"] == 2
    assert _db_rows("SELECT request_id FROM request_ledger") == [(rid,)]
    assert _db_rows("SELECT status FROM usage_logs") == [("success",), ("idempotent_hit",)]


def test_413_and_400_do_not_consume_concurrency_or_tokens(tmp_path, monkeypatch):
    """严格限流（租户并发 1、令牌桶 1、速率极低）下，413/400 之后正常请求仍须 200。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://upstream.test/v1/")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    monkeypatch.setenv("SERVER_TIMEOUT", "5")
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("SERVER_TENANT_MAX_CONCURRENCY", "1")
    monkeypatch.setenv("SERVER_TENANT_RATE_PER_SEC", "0.001")
    monkeypatch.setenv("SERVER_TENANT_BURST", "1")
    monkeypatch.setenv("SERVER_GLOBAL_MAX_CONCURRENCY", "1")
    upstream = _RecordingUpstream(_good_raw())
    monkeypatch.setattr(app_module, "_UPSTREAM_CLIENT", upstream)
    monkeypatch.setattr(app_module, "build_upstream_client", lambda: upstream)
    app_module._RATE_LIMITER.reset()
    with TestClient(app_module.app) as client:
        plain = auth.issue_key("strict", 7, 10)
        digest = auth.hash_key(plain)

        assert client.post(
            "/v1/analyze",
            content=b"A" * (9 * MIB),
            headers=_headers(plain),
        ).status_code == 413
        state = app_module._RATE_LIMITER._tenants.get(digest)
        assert state is None or (state.tokens == 1.0 and state.inflight == 0)
        assert app_module._RATE_LIMITER._global_inflight == 0

        assert client.post(
            "/v1/analyze",
            json=_image_payload(1, 1024),
            headers=_headers(plain, "bad%rid"),
        ).status_code == 400
        state = app_module._RATE_LIMITER._tenants.get(digest)
        assert state is None or (state.tokens == 1.0 and state.inflight == 0)
        assert app_module._RATE_LIMITER._global_inflight == 0

        resp = client.post("/v1/analyze", json=_image_payload(1, 1024), headers=_headers(plain))
        assert resp.status_code == 200, resp.text
        assert len(upstream.calls) == 1
        assert store.get_stats(digest)["used"] == 2
        assert _db_rows("SELECT status FROM usage_logs") == [("success",)]


def test_body_limit_config_defaults_and_fallback(monkeypatch):
    for name in (
        "SERVER_MAX_BODY_BYTES",
        "SERVER_MAX_DATA_URL_BYTES",
        "SERVER_MAX_BASE64_BYTES",
        "SERVER_MAX_IMAGE_COUNT",
    ):
        monkeypatch.delenv(name, raising=False)
    assert config.get_max_body_bytes() == 8 * MIB
    assert config.get_max_data_url_bytes() == 2 * MIB
    assert config.get_max_base64_bytes() == 7 * MIB
    assert config.get_max_image_count() == 8

    monkeypatch.setenv("SERVER_MAX_BODY_BYTES", "abc")
    monkeypatch.setenv("SERVER_MAX_DATA_URL_BYTES", "0")
    monkeypatch.setenv("SERVER_MAX_BASE64_BYTES", "-1")
    monkeypatch.setenv("SERVER_MAX_IMAGE_COUNT", "invalid")
    assert config.get_max_body_bytes() == 8 * MIB
    assert config.get_max_data_url_bytes() == 2 * MIB
    assert config.get_max_base64_bytes() == 7 * MIB
    assert config.get_max_image_count() == 8

    monkeypatch.setenv("SERVER_MAX_BODY_BYTES", "1048576")
    assert config.get_max_body_bytes() == MIB


def test_store_request_id_defensive_length_assertions(env):
    _, _, plain = env
    key_hash = auth.hash_key(plain)
    long_rid = "x" * 129
    with pytest.raises(ValueError):
        store.claim_request(key_hash, long_rid)
    with pytest.raises(ValueError):
        store.record_request(key_hash, long_rid)
    with pytest.raises(ValueError):
        store.request_recorded(key_hash, long_rid)
    with pytest.raises(ValueError):
        store.get_request_response(key_hash, long_rid)
    with pytest.raises(ValueError):
        store.release_request(key_hash, long_rid)
    assert _db_rows("SELECT request_id FROM request_ledger") == []
