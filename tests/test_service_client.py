"""服务模式定向测试：mock httpx，验证传输构造/鉴权头/错误映射/verify_license，
以及 analyze_once 注入 transport 后 JSON 打回重试逻辑仍只有一份且仍生效。
不访问真实网络。
"""
from __future__ import annotations

import asyncio
import importlib
import json
import logging
import sys
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

from app import ai_client, service_client
from app.config import AppConfig, decrypt_api_key, encrypt_api_key


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, text="", headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload

    def raise_for_status(self):
        return None


class _FakeClient:
    """记录 post 参数；service_client 不调用 raise_for_status，这里也保留兼容。"""

    def __init__(self, response):
        self._response = response
        self.calls: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return self._response


def _wrapper(content: str) -> str:
    return json.dumps({"choices": [{"message": {"content": content}}]}, ensure_ascii=False)


def _business():
    return {
        "recognition": {"content": "1+1=?", "question_type": "choice",
                        "recognition_status": "success", "is_complete": True},
        "duplicate": {"is_duplicate": False, "confidence": "high", "reason": "新题"},
        "answer": {"answer": "A. 2", "explanation": "1+1=2"},
    }


# ---------- transport 构造与 200 路径 ----------

def test_transport_posts_to_service_with_license_header(monkeypatch):
    raw = _wrapper(json.dumps(_business(), ensure_ascii=False))
    client = _FakeClient(_FakeResponse(200, {"ok": True, "raw": raw}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport(
        "https://svc.local:29371/", "LIC-SECRET"
    )
    got, err = asyncio.run(transport({"body": {"model": "m", "messages": []}, "timeout": 3}))

    assert got == raw and err is None
    call = client.calls[0]
    assert call["url"] == "https://svc.local:29371/v1/analyze"
    assert call["headers"]["X-License-Key"] == "LIC-SECRET"
    assert call["json"] == {"model": "m", "messages": []}
    assert "Authorization" not in call["headers"]


def test_transport_reuses_ai_client_body_builder_when_body_missing(monkeypatch):
    client = _FakeClient(_FakeResponse(200, {"ok": True, "raw": "RAW"}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport("https://svc.local", "K")
    asyncio.run(transport({
        "model": "m", "system_prompt": "sys", "previous_context": None,
        "image_b64": "IMG", "extra_images": ["EXTRA"], "force_answer": True,
    }))

    body = client.calls[0]["json"]
    assert body["response_format"] == {"type": "json_object"}
    assert ai_client.COMPLETENESS_CONTRACT_MARKER in body["messages"][0]["content"]
    assert ai_client.FORCE_ANSWER_HINT in body["messages"][1]["content"][0]["text"]


# ---------- request_id -> X-Request-Id 头 ----------

def test_transport_sends_request_id_header_from_payload(monkeypatch):
    """payload 带 request_id 时构造 X-Request-Id 头；body 不受影响。"""
    client = _FakeClient(_FakeResponse(200, {"raw": "RAW"}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport("https://svc.local", "K")
    asyncio.run(transport({"body": {"model": "m"}, "request_id": "rid-123"}))

    call = client.calls[0]
    assert call["headers"]["X-Request-Id"] == "rid-123"
    assert call["headers"]["X-License-Key"] == "K"
    assert "request_id" not in call["json"]  # body 原样透传，不混入幂等键


@pytest.mark.parametrize("request_id", [None, ""])
def test_transport_omits_request_id_header_when_absent(monkeypatch, request_id):
    """payload 无/空 request_id 时不带头，兼容旧调用。"""
    client = _FakeClient(_FakeResponse(200, {"raw": "RAW"}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport("https://svc.local", "K")
    payload = {"body": {"model": "m"}}
    if request_id is not None:
        payload["request_id"] = request_id
    asyncio.run(transport(payload))

    assert "X-Request-Id" not in client.calls[0]["headers"]


# ---------- 错误映射 ----------

@pytest.mark.parametrize(
    "status, expected",
    [(401, "http_error"), (502, "http_error"), (504, "timeout")],
)
def test_transport_maps_service_errors_to_existing_types(monkeypatch, status, expected):
    client = _FakeClient(_FakeResponse(status, {"detail": "服务端拒绝"}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport("https://svc.local", "LIC-SECRET")
    raw, err = asyncio.run(transport({"body": {"model": "m"}, "timeout": 1}))

    assert raw == ""
    assert err is not None and err.ok is False
    assert err.error_type == expected
    # error_type 分类保持不变；文案由下面的专用用例覆盖


def test_transport_never_echoes_license_key_in_detail(monkeypatch):
    client = _FakeClient(_FakeResponse(401, {"detail": "bad key LIC-SECRET"}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport("https://svc.local", "LIC-SECRET")
    _, err = asyncio.run(transport({"body": {"model": "m"}}))

    assert "LIC-SECRET" not in err.error_detail
    assert "***" in err.error_detail


def test_transport_maps_network_and_timeout_exceptions(monkeypatch):
    import httpx

    for exc, expected in [
        (httpx.TimeoutException("timeout"), "timeout"),
        (httpx.ConnectError("offline"), "network"),
    ]:
        class _RaisingClient(_FakeClient):
            async def post(self, url, **kwargs):
                raise exc

        client = _RaisingClient(_FakeResponse())
        monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)
        transport = service_client.make_service_transport("https://svc.local", "K")
        _, err = asyncio.run(transport({"body": {"model": "m"}}))
        assert err.error_type == expected
        assert err.error_detail == service_client.SERVER_BUSY_TEXT


@pytest.mark.parametrize("status, expected", [(502, "http_error"), (504, "timeout")])
def test_transport_5xx_detail_is_server_busy(monkeypatch, status, expected):
    """服务端 5xx 统一提示繁忙；504 仍保持 timeout 分类。"""
    client = _FakeClient(_FakeResponse(status, {"detail": "upstream_error"}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport("https://svc.local", "K")
    _, err = asyncio.run(transport({"body": {"model": "m"}}))

    assert err.error_type == expected
    assert err.error_detail == service_client.SERVER_BUSY_TEXT


def test_transport_401_keeps_reason_text(monkeypatch):
    """401 保留 reason 中文映射，不能被繁忙文案覆盖。"""
    client = _FakeClient(_FakeResponse(401, {"detail": "expired"}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport("https://svc.local", "K")
    _, err = asyncio.run(transport({"body": {"model": "m"}}))

    assert err.error_detail == "授权已过期"
    assert err.error_detail != service_client.SERVER_BUSY_TEXT


# ---------- verify_license ----------

def test_verify_license_success(monkeypatch):
    client = _FakeClient(_FakeResponse(200, {
        "valid": True, "expires_at": "2026-12-31", "quota": 100, "used": 10, "remaining": 90,
    }))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    ok, message = asyncio.run(service_client.verify_license("https://svc.local/", "LIC"))

    assert ok is True
    assert "2026-12-31" in message and "90" in message
    call = client.calls[0]
    assert call["url"] == "https://svc.local/v1/auth/verify"
    assert call["json"] == {"license_key": "LIC"}


def test_verify_license_token_quota_tip(monkeypatch):
    """token_quota>0 时按 remaining 风格追加 token 余量提示。"""
    client = _FakeClient(_FakeResponse(200, {
        "valid": True, "token_quota": 1000, "tokens_used": 100, "token_remaining": 900,
    }))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    ok, message = asyncio.run(service_client.verify_license("https://svc.local", "LIC"))

    assert ok is True and "900" in message and "token" in message


def test_verify_license_no_token_tip_when_quota_zero(monkeypatch):
    """token_quota=0（未启用 token 计费）时不提示 token 余量。"""
    client = _FakeClient(_FakeResponse(200, {
        "valid": True, "token_quota": 0, "token_remaining": 0,
    }))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    ok, message = asyncio.run(service_client.verify_license("https://svc.local", "LIC"))

    assert ok is True and "token" not in message.lower()


def test_reason_text_token_quota_exhausted():
    """新 reason 自动映射为中文 token 额度用尽文案。"""
    text = service_client._reason_text("token_quota_exhausted")
    assert "token" in text and "额度已用尽" in text


@pytest.mark.parametrize("reason, zh", [
    ("invalid_key", "授权密钥无效"),
    ("expired", "授权已过期"),
    ("revoked", "授权已被撤销"),
    ("quota_exhausted", "授权额度已用尽"),
    ("token_quota_exhausted", "授权 token 额度已用尽"),
])
def test_verify_license_reason_mapping(monkeypatch, reason, zh):
    client = _FakeClient(_FakeResponse(401, {"valid": False, "reason": reason}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    ok, message = asyncio.run(service_client.verify_license("https://svc.local", "LIC"))

    assert ok is False and zh in message
    assert message != service_client.SERVER_BUSY_TEXT


@pytest.mark.parametrize("exc_type,expected", [
    ("connect", service_client.SERVICE_UNREACHABLE_TEXT),
    ("timeout", service_client.SERVER_BUSY_TEXT),
])
def test_verify_license_connection_failures_use_busy_text(monkeypatch, exc_type, expected):
    """连不上服务给出明确未连接提示；超时仍走统一繁忙文案，均不暴露英文细节。"""
    import httpx

    exc = (httpx.ConnectError("offline") if exc_type == "connect"
           else httpx.TimeoutException("timeout"))

    class _RaisingClient(_FakeClient):
        async def post(self, url, **kwargs):
            raise exc

    monkeypatch.setattr(
        service_client.httpx, "AsyncClient", lambda *a, **k: _RaisingClient(_FakeResponse())
    )
    ok, message = asyncio.run(service_client.verify_license("https://svc.local", "LIC"))
    assert ok is False and message == expected


@pytest.mark.parametrize("status", [500, 502, 504])
def test_verify_license_5xx_uses_busy_text(monkeypatch, status):
    """服务端 5xx：即使响应体像授权失败，也按繁忙处理。"""
    client = _FakeClient(_FakeResponse(status, {"detail": "upstream_error", "valid": False}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    ok, message = asyncio.run(service_client.verify_license("https://svc.local", "LIC"))
    assert ok is False and message == service_client.SERVER_BUSY_TEXT


def test_verify_license_default_base_and_no_secret_leak(monkeypatch):
    client = _FakeClient(_FakeResponse(401, {"valid": False, "reason": "bad LIC"}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    ok, message = asyncio.run(service_client.verify_license("", "LIC"))

    assert ok is False and "LIC" not in message
    assert client.calls[0]["url"] == "http://127.0.0.1:29371/v1/auth/verify"


# ---------- analyze_once 传输抽象 ----------

def test_analyze_once_default_transport_still_direct(monkeypatch):
    """未注入 transport 时仍走原 httpx 直连，body/headers 不变。"""
    raw = _wrapper(json.dumps({"ok": True}, ensure_ascii=False))
    client = _FakeClient(_FakeResponse(200, payload=None, text=raw))
    monkeypatch.setattr(ai_client.httpx, "AsyncClient", lambda *a, **k: client)

    result = asyncio.run(ai_client.analyze_once(
        base_url="http://direct.local", api_key="SK", model="m", system_prompt="sys",
        previous_context=None, image_b64="IMG", timeout=1,
    ))

    assert result.ok is True and result.data == {"ok": True}
    assert client.calls[0]["url"] == "http://direct.local/chat/completions"
    assert client.calls[0]["headers"]["Authorization"] == "Bearer SK"


def test_direct_transport_ignores_request_id(monkeypatch):
    """直连模式忽略 payload 里的 request_id：不加头、不进 body，行为不变。"""
    raw = _wrapper(json.dumps({"ok": True}, ensure_ascii=False))
    client = _FakeClient(_FakeResponse(200, payload=None, text=raw))
    monkeypatch.setattr(ai_client.httpx, "AsyncClient", lambda *a, **k: client)

    result = asyncio.run(ai_client.analyze_once(
        base_url="http://direct.local", api_key="SK", model="m", system_prompt="sys",
        previous_context=None, image_b64="IMG", timeout=1,
    ))

    assert result.ok is True
    assert "X-Request-Id" not in client.calls[0]["headers"]
    assert "request_id" not in client.calls[0]["json"]


def test_analyze_once_shares_request_id_across_retry():
    """同一轮首次与打回重试共用同一个 request_id（幂等键），且不进 body。"""
    good = json.dumps(_business(), ensure_ascii=False)
    broken = good[:-1]
    seen: list[dict] = []

    async def fake_transport(payload):
        seen.append(payload)
        return (_wrapper(broken if len(seen) == 1 else good), None)

    result = asyncio.run(ai_client.analyze_once(
        base_url="http://unused", api_key="LICENSE", model="m", system_prompt="sys",
        previous_context=None, image_b64="IMG", transport=fake_transport,
    ))

    assert result.ok is True
    assert len(seen) == 2
    rid = seen[0].get("request_id")
    assert isinstance(rid, str) and len(rid) == 32  # uuid4().hex
    assert seen[1].get("request_id") == rid
    for payload in seen:
        assert "request_id" not in payload["body"]
        assert "request_id" not in json.dumps(payload["body"], ensure_ascii=False)


def test_analyze_once_generates_new_request_id_per_round():
    """不同轮次生成不同的 request_id。"""
    seen: list[dict] = []

    async def fake_transport(payload):
        seen.append(payload)
        return (_wrapper(json.dumps(_business(), ensure_ascii=False)), None)

    for _ in range(2):
        asyncio.run(ai_client.analyze_once(
            base_url="http://unused", api_key="LICENSE", model="m", system_prompt="sys",
            previous_context=None, image_b64="IMG", transport=fake_transport,
        ))

    assert len(seen) == 2 and seen[0]["request_id"] != seen[1]["request_id"]


def test_analyze_once_with_service_transport_keeps_json_retry():
    """服务 transport 下打回重试仍生效，且提示词/图片契约原样透传。"""
    good = json.dumps(_business(), ensure_ascii=False)
    broken = good[:-1]
    seen: list[dict] = []

    async def fake_transport(payload):
        seen.append(payload)
        return (_wrapper(broken if len(seen) == 1 else good), None)

    result = asyncio.run(ai_client.analyze_once(
        base_url="http://unused", api_key="LICENSE", model="m", system_prompt="sys",
        previous_context=None, image_b64="IMG", extra_images=["EXTRA"],
        transport=fake_transport,
    ))

    assert result.ok is True and result.data == _business()
    assert len(seen) == 2
    retry_text = seen[1]["body"]["messages"][1]["content"][0]["text"]
    assert "你的上次输出不是合法 JSON" in retry_text
    assert ai_client.JSON_FORMAT_RETRY_HINT in retry_text
    assert "data:image/png;base64,IMG" in seen[1]["body"]["messages"][1]["content"][1]["image_url"]["url"]
    assert seen[0]["force_answer"] is False and seen[1]["force_answer"] is False


def test_analyze_once_transport_error_is_not_retried():
    calls: list[dict] = []

    async def fake_transport(payload):
        calls.append(payload)
        return "", ai_client.AIResult(False, None, "", "http_error", "401 未授权")

    result = asyncio.run(ai_client.analyze_once(
        base_url="http://unused", api_key="LICENSE", model="m", system_prompt="sys",
        previous_context=None, image_b64="IMG", transport=fake_transport,
    ))

    assert result.error_type == "http_error"
    assert "401 未授权" in result.error_detail
    assert len(calls) == 1  # HTTP 类错误不重试


# ---------- 配置字段 ----------

def test_config_service_fields_round_trip():
    encrypted = encrypt_api_key("LIC-SECRET")
    cfg = AppConfig.from_dict({"service_url": "https://svc.local", "license_key_encrypted": encrypted})

    assert cfg.service_url == "https://svc.local"
    assert decrypt_api_key(cfg.license_key_encrypted) == "LIC-SECRET"
    assert cfg.to_dict()["service_url"] == "https://svc.local"
    assert cfg.to_dict()["license_key_encrypted"] == encrypted


# ---------- 服务模式下打回重试 + 补括号兜底（经真实 transport，monkeypatch httpx） ----------

class _SequentialClient:
    """按调用次序返回不同 response，并记录每次 post 参数（含 headers/body）。

    _FakeClient 恒返回同一 response，无法覆盖"首次坏→重试好"与"两次都坏"的链路。
    超出预置响应数时复用最后一个，避免 analyze_once 多发请求时静默拿到 None。
    """

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        idx = len(self.calls)
        self.calls.append({"url": url, **kwargs})
        if not self._responses:
            return _FakeResponse(500, {})
        return self._responses[min(idx, len(self._responses) - 1)]


def _service_response(content: str) -> _FakeResponse:
    """构造服务端 200 响应：{"ok": true, "raw": <OpenAI 标准包装体>}。"""
    return _FakeResponse(200, {"ok": True, "raw": _wrapper(content)})


def _service_transport_case(monkeypatch, responses):
    """装配真实 make_service_transport + _SequentialClient，返回 (client, result)。"""
    client = _SequentialClient(responses)
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)
    transport = service_client.make_service_transport(
        "https://svc.local:29371", "LIC-SECRET"
    )
    result = asyncio.run(ai_client.analyze_once(
        base_url="http://unused", api_key="LICENSE", model="m", system_prompt="sys",
        previous_context=None, image_b64="IMG", transport=transport,
    ))
    return client, result


def test_service_transport_sends_same_request_id_header_on_retry(monkeypatch):
    """端到端（mock httpx）：首次与打回重试两次 HTTP 请求带同一个 X-Request-Id。"""
    good = json.dumps(_business(), ensure_ascii=False)
    broken = good[:-1]

    client, result = _service_transport_case(monkeypatch, [
        _service_response(broken),
        _service_response(good),
    ])

    assert result.ok is True
    assert len(client.calls) == 2
    rid_first = client.calls[0]["headers"].get("X-Request-Id")
    rid_retry = client.calls[1]["headers"].get("X-Request-Id")
    assert rid_first and rid_retry and rid_first == rid_retry
    for call in client.calls:
        assert "request_id" not in call["json"]  # 幂等键只在 HTTP 头，不进 body


def test_service_transport_sends_retry_attempt_header_only_on_retry(monkeypatch):
    """首次与正常重放不带 X-Retry-Attempt；仅 JSON 打回重试带 X-Retry-Attempt: 1。"""
    good = json.dumps(_business(), ensure_ascii=False)
    broken = good[:-1]

    client, result = _service_transport_case(monkeypatch, [
        _service_response(broken),
        _service_response(good),
    ])
    assert result.ok is True
    assert len(client.calls) == 2
    assert "X-Retry-Attempt" not in client.calls[0]["headers"]
    assert client.calls[1]["headers"].get("X-Retry-Attempt") == "1"
    assert client.calls[0]["headers"]["X-Request-Id"] == client.calls[1]["headers"]["X-Request-Id"]


def test_service_transport_first_bad_then_retry_ok(monkeypatch):
    """链路 a：首次残缺 JSON → 重试成功；真 transport 发包、打回提示词与鉴权头都在。"""
    good = json.dumps(_business(), ensure_ascii=False)
    broken = good[:-1]  # 去掉最外层结尾的 }

    client, result = _service_transport_case(monkeypatch, [
        _service_response(broken),
        _service_response(good),
    ])

    assert result.ok is True
    assert set(result.data.keys()) == {"recognition", "duplicate", "answer"}
    assert result.data == _business()
    assert len(client.calls) == 2

    retry_text = client.calls[1]["json"]["messages"][1]["content"][0]["text"]
    assert "JSON 格式打回重试" in retry_text
    assert ai_client.JSON_FORMAT_RETRY_HINT in retry_text

    for call in client.calls:
        assert call["url"] == "https://svc.local:29371/v1/analyze"
        assert call["headers"]["X-License-Key"] == "LIC-SECRET"
        assert "Authorization" not in call["headers"]


def test_service_transport_retry_still_bad_brace_repair_saves(monkeypatch):
    """链路 b（核心缺口）：两次都缺最外层 }，补括号救回；重试不能少发也不能发第 3 次。"""
    good = json.dumps(_business(), ensure_ascii=False)
    broken = good[:-1]

    client, result = _service_transport_case(monkeypatch, [
        _service_response(broken),
        _service_response(broken),
    ])

    assert result.ok is True
    assert set(result.data.keys()) == {"recognition", "duplicate", "answer"}
    assert result.data == _business()
    # 补括号兜底发生在重试之后，不能因此少发重试，也不能额外发第三次请求
    assert len(client.calls) == 2


def test_service_transport_two_bad_unrecoverable_is_json_parse(monkeypatch):
    """链路 c：两次都真正非法（补括号也救不回）→ json_parse，请求恰好 2 次。"""
    bad = '{"recognition":}'  # 缺值，补 } 无法修复

    client, result = _service_transport_case(monkeypatch, [
        _service_response(bad),
        _service_response(bad),
    ])

    assert result.ok is False
    assert result.error_type == "json_parse"
    assert len(client.calls) == 2


# ---------- 额度耗尽结构化判定 + 不再发送 X-Charge-Group 头 ----------

def test_transport_never_sends_charge_group_header_from_payload(monkeypatch):
    """即使 payload 带旧版 charge_group，也不发 X-Charge-Group 头、不进 body。"""
    client = _FakeClient(_FakeResponse(200, {"raw": "RAW"}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport("https://svc.local", "K")
    asyncio.run(transport({"body": {"model": "m"}, "charge_group": "run-1-r2"}))

    call = client.calls[0]
    assert "X-Charge-Group" not in call["headers"]
    assert "charge_group" not in call["json"]
    assert call["headers"]["X-License-Key"] == "K"


@pytest.mark.parametrize("charge_group", [None, ""])
def test_transport_omits_charge_group_header_when_absent(monkeypatch, charge_group):
    client = _FakeClient(_FakeResponse(200, {"raw": "RAW"}))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport("https://svc.local", "K")
    payload = {"body": {"model": "m"}}
    if charge_group is not None:
        payload["charge_group"] = charge_group
    asyncio.run(transport(payload))

    assert "X-Charge-Group" not in client.calls[0]["headers"]


def test_401_quota_exhausted_sets_auth_reason(monkeypatch):
    """401 原始英文 reason 写入 auth_reason；中文文案仍用于展示，判定只认结构字段。"""
    for reason, zh in [
        ("quota_exhausted", "授权额度已用尽"),
        ("token_quota_exhausted", "授权 token 额度已用尽"),
    ]:
        client = _FakeClient(_FakeResponse(401, {"detail": reason}))
        monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

        transport = service_client.make_service_transport("https://svc.local", "K")
        _, err = asyncio.run(transport({"body": {"model": "m"}}))

        assert err.auth_reason == reason
        assert err.error_detail == zh
        assert service_client.is_quota_exhausted(err) is True


@pytest.mark.parametrize(
    "response, exc",
    [
        (_FakeResponse(401, {"detail": "invalid_key"}), None),
        (_FakeResponse(401, {"detail": "expired"}), None),
        (_FakeResponse(502, {"detail": "quota_exhausted"}), None),
        (None, "timeout"),
        (None, "network"),
    ],
)
def test_is_quota_exhausted_false_for_other_errors(monkeypatch, response, exc):
    """其它 401/5xx/network/timeout 不触发暂停，保持原流程。"""
    import httpx

    if exc == "timeout":
        class _T(_FakeClient):
            async def post(self, url, **kwargs):
                raise httpx.TimeoutException("timeout")
        client = _T(response or _FakeResponse())
    elif exc == "network":
        class _N(_FakeClient):
            async def post(self, url, **kwargs):
                raise httpx.ConnectError("offline")
        client = _N(response or _FakeResponse())
    else:
        client = _FakeClient(response)

    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)
    transport = service_client.make_service_transport("https://svc.local", "K")
    _, err = asyncio.run(transport({"body": {"model": "m"}}))

    assert err is not None
    assert service_client.is_quota_exhausted(err) is False


# ---------- D-03：429 限流专属提示（不触发额度耗尽暂停） ----------

def test_429_transport_returns_friendly_text_and_no_auth_reason(monkeypatch, caplog):
    """429 返回精确限流文案与 http_error，auth_reason 为空，不触发额度暂停、不自动重试。"""
    client = _FakeClient(_FakeResponse(
        429,
        {"detail": "rate_limited", "message": "服务繁忙，请稍后再试"},
        headers={"Retry-After": "3"},
    ))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport("https://svc.local", "LIC-SECRET")
    with caplog.at_level(logging.DEBUG, logger=service_client.__name__):
        raw, err = asyncio.run(transport({"body": {"model": "m"}}))

    assert raw == ""
    assert err is not None and err.ok is False
    assert err.error_type == "http_error"
    assert err.error_detail == "服务繁忙，请稍后再试"
    assert err.error_detail == service_client.RATE_LIMIT_TEXT
    assert err.error_detail != service_client.SERVER_BUSY_TEXT
    assert err.auth_reason == ""
    assert service_client.is_quota_exhausted(err) is False
    assert len(client.calls) == 1  # 不做自动退避重试
    assert any("Retry-After" in rec.message for rec in caplog.records)
    assert "LIC-SECRET" not in caplog.text


def test_429_verify_license_returns_friendly_text(monkeypatch):
    """授权验证遇到 429 也返回限流文案，而非「授权验证失败（HTTP 429）」。"""
    client = _FakeClient(_FakeResponse(
        429,
        {"detail": "rate_limited", "message": "服务繁忙，请稍后再试"},
        headers={"Retry-After": "5"},
    ))
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    ok, message = asyncio.run(service_client.verify_license("https://svc.local", "LIC-SECRET"))

    assert ok is False and message == "服务繁忙，请稍后再试"


def test_429_error_type_and_detail_mapping():
    """429 保持 UI 已支持的 http_error 分类，文案专用。"""
    response = _FakeResponse(429, {"detail": "rate_limited"})
    assert service_client._error_type_for_status(429) == "http_error"
    assert service_client._detail_for_response(response, "K") == service_client.RATE_LIMIT_TEXT


# ---------- S1：409 request_in_flight 有界退避（不真 sleep） ----------

def test_transport_409_in_flight_bounded_backoff_then_success(monkeypatch):
    """409 request_in_flight 退避 1s/2s 后再试，成功返回 raw；单测 monkeypatch sleep 不真等。"""
    raw = _wrapper(json.dumps(_business(), ensure_ascii=False))
    client = _SequentialClient([
        _FakeResponse(409, {"detail": "request_in_flight"}),
        _FakeResponse(409, {"detail": "request_in_flight"}),
        _FakeResponse(200, {"ok": True, "raw": raw}),
    ])
    delays: list[float] = []

    async def _fake_sleep(seconds: float):
        delays.append(seconds)

    monkeypatch.setattr(service_client.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport("https://svc.local", "K")
    got, err = asyncio.run(transport({"body": {"model": "m"}, "request_id": "rid-409"}))

    assert got == raw and err is None
    assert len(client.calls) == 3
    assert delays == [1.0, 2.0]
    for call in client.calls:
        assert call["headers"]["X-Request-Id"] == "rid-409"
        assert "X-Retry-Attempt" not in call["headers"]


def test_transport_409_in_flight_exhausted_returns_friendly_text(monkeypatch):
    """退避 2 次仍 409：仅返回固定繁忙文案，绝不暴露 request_in_flight 原文。"""
    client = _SequentialClient([_FakeResponse(409, {"detail": "request_in_flight"})])
    delays: list[float] = []

    async def _fake_sleep(seconds: float):
        delays.append(seconds)

    monkeypatch.setattr(service_client.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: client)

    transport = service_client.make_service_transport("https://svc.local", "K")
    raw, err = asyncio.run(transport({"body": {"model": "m"}}))

    assert raw == ""
    assert err is not None and err.ok is False
    assert err.error_type == "http_error"
    assert err.error_detail == "服务繁忙，请稍后再试"
    assert "request_in_flight" not in err.error_detail
    assert err.auth_reason == ""
    assert len(client.calls) == 3
    assert delays == [1.0, 2.0]


# ---------- D-02：构建注入默认公网 HTTPS 地址 ----------

@contextmanager
def _injected_release_url(url):
    """临时注入/移除 app.release_url 并重载 service_client；退出时完整还原。"""
    key = "app.release_url"
    had_module = key in sys.modules
    previous = sys.modules.get(key)
    if url is None:
        sys.modules.pop(key, None)
    else:
        fake = types.ModuleType(key)
        fake.RELEASE_SERVICE_URL = url
        sys.modules[key] = fake
    try:
        importlib.reload(service_client)
        yield service_client
    finally:
        if had_module:
            sys.modules[key] = previous
        else:
            sys.modules.pop(key, None)
        importlib.reload(service_client)


def test_default_service_url_fallback_without_release_file():
    """无注入文件时默认地址保持本地服务地址。"""
    with _injected_release_url(None) as sc:
        assert sc.LOCAL_DEFAULT_SERVICE_URL == "http://127.0.0.1:29371"
        assert sc.DEFAULT_SERVICE_URL == "http://127.0.0.1:29371"
        assert sc._resolve_default_service_url() == "http://127.0.0.1:29371"
    assert service_client.DEFAULT_SERVICE_URL == "http://127.0.0.1:29371"


def test_default_service_url_uses_injected_https():
    """注入合法公网 HTTPS 地址后 DEFAULT_SERVICE_URL 随之生效，退出后恢复。"""
    with _injected_release_url("https://example.yourdomain.com") as sc:
        assert sc.DEFAULT_SERVICE_URL == "https://example.yourdomain.com"
    assert service_client.DEFAULT_SERVICE_URL == "http://127.0.0.1:29371"


@pytest.mark.parametrize("invalid", [
    "http://example.yourdomain.com",
    "https://example.com/a b",
    "https://exa mple.com",
    "https://example.com\"\n",
    "https://example.com\x00",
    "",
    None,
    123,
])
def test_default_service_url_rejects_invalid_injection(invalid):
    """非法注入（明文 HTTP/空白/引号/控制字符/空值）一律回落本地默认地址。"""
    with _injected_release_url(invalid) as sc:
        assert sc.DEFAULT_SERVICE_URL == "http://127.0.0.1:29371"
    assert service_client.DEFAULT_SERVICE_URL == "http://127.0.0.1:29371"


# ---------- C3：TLS 强制与非法地址最后一道防御 ----------

def test_service_client_source_never_disables_tls_verification():
    """静态断言：传输层源码不得出现 verify=False / verify = False。"""
    source = Path(service_client.__file__).read_text(encoding="utf-8")
    assert "verify=False" not in source
    assert "verify = False" not in source


@pytest.mark.parametrize("invalid", [
    "http://192.168.1.10:29371",
    "http://example.com",
    "ftp://example.com",
    "https://user@host",
    "https://host:99999",
    "https://example.com/path?x=1",
    "https://host?",
    "https://host#",
    "https://host/?",
    "https://host/#",
    "HTTPS://evil.example.com",
    "Https://evil.example.com",
    "https://example.com\nX-Injected: 1",
])
def test_invalid_url_transport_fails_without_request(monkeypatch, invalid):
    """非法 URL：make_service_transport 不发请求，直接返回失败 AIResult。"""
    called: list[dict] = []

    def forbidden_client(*args, **kwargs):
        called.append({"args": args, "kwargs": kwargs})
        raise AssertionError("非法地址不得构造 httpx.AsyncClient")

    monkeypatch.setattr(service_client.httpx, "AsyncClient", forbidden_client)
    transport = service_client.make_service_transport(invalid, "LICENSE-SECRET")
    got, err = asyncio.run(transport({"body": {"model": "m", "messages": []}, "timeout": 3}))
    assert got == ""
    assert err is not None
    assert err.ok is False
    assert err.error_type == "unexpected"
    assert err.error_detail == "服务地址无效"
    assert called == []


@pytest.mark.parametrize("invalid", [
    "http://192.168.1.10:29371",
    "http://example.com",
    "ftp://example.com",
    "https://user@host",
    "https://host:0",
    "https://example.com/path?x=1",
    "https://host?",
    "https://host#",
    "https://host/?",
    "https://host/#",
    "HTTPS://evil.example.com",
    "Https://evil.example.com",
    "https://example.com '",
])
def test_invalid_url_verify_license_fails_without_request(monkeypatch, invalid):
    """非法 URL：verify_license 不发请求，直接返回 (False, '服务地址无效')。"""
    called: list[dict] = []

    def forbidden_client(*args, **kwargs):
        called.append({"args": args, "kwargs": kwargs})
        raise AssertionError("非法地址不得构造 httpx.AsyncClient")

    monkeypatch.setattr(service_client.httpx, "AsyncClient", forbidden_client)
    assert asyncio.run(service_client.verify_license(invalid, "LICENSE-SECRET")) == (
        False, "服务地址无效"
    )
    assert called == []
