"""服务端差异化计费测试：判定→扣费单位、每轮独立扣费、失败不退还。

沿用 test_server.py 的 TestClient + 临时 DB + monkeypatch _UPSTREAM_CLIENT 方式。
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from server import app as app_module
from server import auth, store


# 典型判定响应体
FULL_JSON = '{"recognition":{"is_complete":true},"duplicate":{"is_duplicate":false},"answer":"A"}'
DUP_JSON = '{"recognition":{"is_complete":true},"duplicate":{"is_duplicate":true}}'
INCOMPLETE_JSON = '{"recognition":{"is_complete":false},"duplicate":{"is_duplicate":false}}'
FORCE_FULL_JSON = (
    '{"recognition":{"is_complete":true},"duplicate":{"is_duplicate":false},'
    '"force_answer":true}'
)
PAYLOAD = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}


def _upstream_envelope(business: str, *, fence: bool = False) -> str:
    """构造真机形态的上游响应：业务 JSON 藏在 choices[0].message.content 字符串里。"""
    content = f"```json\n{business}\n```" if fence else business
    return json.dumps(
        {
            "id": "x",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"total_tokens": 10},
        },
        ensure_ascii=False,
    )


def _upstream_envelope_with_dict_content(business: dict) -> str:
    """content 直接是 dict 的兼容形态。"""
    return json.dumps(
        {"id": "x", "choices": [{"message": {"content": business}}],
         "usage": {"total_tokens": 10}},
        ensure_ascii=False,
    )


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


def _patch_async_client(monkeypatch, response: FakeResponse | list[FakeResponse]) -> dict:
    """替换 server.app 的 _UPSTREAM_CLIENT 单例；传 list 时按调用顺序返回不同响应。"""
    captured: dict = {"calls": []}
    responses = response if isinstance(response, list) else [response]

    class FakeAsyncClient:
        async def post(self, url, headers=None, json=None, timeout=None):
            i = len(captured["calls"])
            captured["calls"].append(
                {"url": url, "headers": headers, "json": json, "timeout": timeout}
            )
            return responses[min(i, len(responses) - 1)]

        async def aclose(self):
            return None

    fake = FakeAsyncClient()
    # 测试中可能有嵌套 TestClient startup，让其复用同一替身。
    monkeypatch.setattr(app_module, "_UPSTREAM_CLIENT", fake)
    monkeypatch.setattr(app_module, "build_upstream_client", lambda: fake)
    return captured


@pytest.fixture
def client(tmp_path, monkeypatch):
    """每个用例独立临时 DB 与环境变量。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://upstream.test/v1/")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    monkeypatch.setenv("SERVER_TIMEOUT", "5")
    # FR-03 限流有专项测试；历史计费回归使用宽松阈值。
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("SERVER_TENANT_MAX_CONCURRENCY", "100")
    monkeypatch.setenv("SERVER_TENANT_RATE_PER_SEC", "1000")
    monkeypatch.setenv("SERVER_TENANT_BURST", "1000")
    monkeypatch.setenv("SERVER_GLOBAL_MAX_CONCURRENCY", "100")
    app_module._RATE_LIMITER.reset()
    with TestClient(app_module.app) as c:
        yield c


def _used(plain: str) -> int:
    return store.get_stats(auth.hash_key(plain))["used"]


def test_charge_units_classification():
    """纯函数：完整非重复=2、重复=1、不完整=1、非法 JSON=2。"""
    assert app_module.charge_units_for_response(FULL_JSON) == 2
    assert app_module.charge_units_for_response(DUP_JSON) == 1
    assert app_module.charge_units_for_response(INCOMPLETE_JSON) == 1
    assert app_module.charge_units_for_response("not-json") == 2
    # 字符串形态与容错
    assert app_module.charge_units_for_response('{"recognition":{"is_complete":"false"}}') == 1
    assert app_module.charge_units_for_response('{"duplicate":{"is_duplicate":"true"}}') == 1
    assert app_module.charge_units_for_response("{}") == 2
    assert app_module.charge_units_for_response("[]") == 2


def test_charge_units_from_real_upstream_envelope():
    """真机形态：业务 JSON 藏在 choices[0].message.content 的 JSON 字符串里。"""
    assert app_module.charge_units_for_response(_upstream_envelope(INCOMPLETE_JSON)) == 1
    assert app_module.charge_units_for_response(_upstream_envelope(DUP_JSON)) == 1
    assert app_module.charge_units_for_response(_upstream_envelope(FULL_JSON)) == 2
    # 字符串形态的 false 在真实外壳里同样生效
    assert app_module.charge_units_for_response(
        _upstream_envelope('{"recognition":{"is_complete":"FALSE"}}')
    ) == 1
    # content 直接是 dict 的形态也要兼容
    assert app_module.charge_units_for_response(
        _upstream_envelope_with_dict_content(json.loads(INCOMPLETE_JSON))
    ) == 1
    # 提取函数本身：外壳取业务对象、裸 JSON 原样返回、非法输入返回 None
    assert app_module._extract_business_payload(_upstream_envelope(FULL_JSON)) == json.loads(FULL_JSON)
    assert app_module._extract_business_payload(FULL_JSON) == json.loads(FULL_JSON)
    assert app_module._extract_business_payload("not-json") is None


def test_charge_units_with_markdown_fence_content():
    """content 带 ```json ... ``` 围栏时仍按业务字段判定。"""
    for business, expected in (
        (INCOMPLETE_JSON, 1),
        (DUP_JSON, 1),
        (FULL_JSON, 2),
    ):
        assert (
            app_module.charge_units_for_response(_upstream_envelope(business, fence=True))
            == expected
        )


def test_charge_units_envelope_malformed_content():
    """content 非法 / 外壳异常时不崩，兜底按完整题扣 2（不漏扣）。"""
    assert app_module.charge_units_for_response(_upstream_envelope("not-a-json-content")) == 2
    assert app_module.charge_units_for_response(
        _upstream_envelope("```json\nnot-json\n```")
    ) == 2
    assert app_module.charge_units_for_response(_upstream_envelope("[1,2,3]")) == 2
    assert app_module.charge_units_for_response('{"choices":[]}') == 2
    assert app_module.charge_units_for_response('{"choices":[{"message":{}}]}') == 2


def test_charge_full_question_deducts_two(client, monkeypatch):
    plain = auth.issue_key("charge-full", 7, 20)
    _patch_async_client(monkeypatch, FakeResponse(text=FULL_JSON, status_code=200))
    resp = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain, "X-Charge-Group": "g-full"},
        json=PAYLOAD,
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "raw": FULL_JSON}
    assert _used(plain) == 2


def test_charge_duplicate_deducts_one(client, monkeypatch):
    plain = auth.issue_key("charge-dup", 7, 20)
    _patch_async_client(monkeypatch, FakeResponse(text=DUP_JSON, status_code=200))
    resp = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain, "X-Charge-Group": "g-dup"},
        json=PAYLOAD,
    )
    assert resp.status_code == 200
    assert _used(plain) == 1


def test_charge_incomplete_deducts_one(client, monkeypatch):
    plain = auth.issue_key("charge-incomplete", 7, 20)
    _patch_async_client(monkeypatch, FakeResponse(text=INCOMPLETE_JSON, status_code=200))
    resp = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain, "X-Charge-Group": "g-incomplete"},
        json=PAYLOAD,
    )
    assert resp.status_code == 200
    assert _used(plain) == 1


def test_charge_real_envelope_incomplete_deducts_one(client, monkeypatch):
    """端到端：上游真实外壳的不完整响应扣 1（不是 2）；旧版 X-Charge-Group 头被忽略。"""
    plain = auth.issue_key("charge-envelope-incomplete", 7, 20)
    envelope = _upstream_envelope(INCOMPLETE_JSON)
    _patch_async_client(monkeypatch, FakeResponse(text=envelope, status_code=200))
    resp = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain, "X-Charge-Group": "g-envelope-incomplete"},
        json=PAYLOAD,
    )
    assert resp.status_code == 200
    # 服务端原样转发上游 raw，客户端仍按自己的 extract_message_content 解析。
    assert resp.json() == {"ok": True, "raw": envelope}
    assert _used(plain) == 1


def test_charge_real_envelope_full_deducts_two(client, monkeypatch):
    """端到端：上游真实外壳的完整题仍扣 2，确认修复没有少扣。"""
    plain = auth.issue_key("charge-envelope-full", 7, 20)
    envelope = _upstream_envelope(FULL_JSON)
    _patch_async_client(monkeypatch, FakeResponse(text=envelope, status_code=200))
    resp = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain, "X-Charge-Group": "g-envelope-full"},
        json=PAYLOAD,
    )
    assert resp.status_code == 200
    assert _used(plain) == 2


def test_charge_same_group_never_capped_deducts_each(client, monkeypatch):
    """同一 group 连发 4 次（3 次不完整 + 1 次 force 完整）不封顶，每轮独立扣，共 3×1 + 2 = 5。"""
    plain = auth.issue_key("charge-group", 7, 20)
    responses = [
        FakeResponse(text=INCOMPLETE_JSON),
        FakeResponse(text=INCOMPLETE_JSON),
        FakeResponse(text=INCOMPLETE_JSON),
        FakeResponse(text=FORCE_FULL_JSON),
    ]
    _patch_async_client(monkeypatch, responses)
    # 每次 AI 调用是独立 request_id；即使旧客户端带上同一个 X-Charge-Group，服务端也忽略。
    for i, _ in enumerate(responses):
        resp = client.post(
            "/v1/analyze",
            headers={
                "X-License-Key": plain,
                "X-Charge-Group": "g-same-question",
                "X-Request-Id": f"retry-{i}",
            },
            json=PAYLOAD,
        )
        assert resp.status_code == 200
    assert _used(plain) == 5


def test_charge_group_full_then_retry_deducts_each(client, monkeypatch):
    """完整题首次扣 2，同 group 后续 force_answer 完整请求仍独立扣 2，共 4。"""
    plain = auth.issue_key("charge-group-full", 7, 20)
    _patch_async_client(
        monkeypatch,
        [FakeResponse(text=FULL_JSON), FakeResponse(text=FORCE_FULL_JSON)],
    )
    for i in range(2):
        headers = {
            "X-License-Key": plain,
            "X-Charge-Group": "g-full-then-retry",
            "X-Request-Id": f"full-retry-{i}",
        }
        assert client.post("/v1/analyze", headers=headers, json=PAYLOAD).status_code == 200
    assert _used(plain) == 4


def test_five_rounds_no_cap_deduct_seven(client, monkeypatch):
    """大老师算例：2 道题 5 次请求（3 不完整 + 2 完整），同题不封顶，按真机外壳扣 3×1 + 2×2 = 7。"""
    plain = auth.issue_key("five-rounds-no-cap", 7, 50)
    before = _used(plain)
    sequence = [INCOMPLETE_JSON, FULL_JSON, INCOMPLETE_JSON, INCOMPLETE_JSON, FULL_JSON]
    _patch_async_client(
        monkeypatch, [FakeResponse(text=_upstream_envelope(b)) for b in sequence]
    )
    # 两道题共 5 轮，每轮独立 request_id；可带同一个 X-Charge-Group，服务端必须忽略。
    for i, business in enumerate(sequence):
        resp = client.post(
            "/v1/analyze",
            headers={
                "X-License-Key": plain,
                "X-Charge-Group": "same-run-group",
                "X-Request-Id": f"run-q{i // 3}-r{i}",
            },
            json=PAYLOAD,
        )
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "raw": _upstream_envelope(business)}
    assert _used(plain) - before == 7


def test_charge_no_group_deducts_each(client, monkeypatch):
    """不带 X-Charge-Group：完整题每次独立扣 2，两次共扣 4。"""
    plain = auth.issue_key("charge-no-group", 7, 20)
    _patch_async_client(monkeypatch, FakeResponse(text=FULL_JSON, status_code=200))
    for _ in range(2):
        resp = client.post("/v1/analyze", headers={"X-License-Key": plain}, json=PAYLOAD)
        assert resp.status_code == 200
    assert _used(plain) == 4


def test_upstream_failure_no_quota_refund(client, monkeypatch):
    """上游超时：转发前未扣配额，失败路径不得退还导致额度虚增。"""
    plain = auth.issue_key("charge-fail", 7, 20)
    _patch_async_client(
        monkeypatch, FakeResponse(error=httpx.TimeoutException("upstream timeout"))
    )
    resp = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain, "X-Charge-Group": "g-fail"},
        json=PAYLOAD,
    )
    assert resp.status_code == 504
    assert resp.json() == {"detail": "upstream_timeout"}
    stats = store.get_stats(auth.hash_key(plain))
    assert stats["used"] == 0
    assert stats["remaining"] == 20


def test_quota_exhausted_rejected_before_upstream(client, monkeypatch):
    """额度已尽：转发前 verify_key 就 401，不触达上游、不额外扣费。"""
    plain = auth.issue_key("charge-exhausted", 7, 1)
    digest = auth.hash_key(plain)
    assert store.consume_quota(digest) is True  # 用掉唯一一次额度
    captured = _patch_async_client(monkeypatch, FakeResponse(text=FULL_JSON))
    resp = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain, "X-Charge-Group": "g-exhausted"},
        json=PAYLOAD,
    )
    assert resp.status_code == 401
    assert resp.json() == {"detail": "quota_exhausted"}
    assert captured["calls"] == []
    assert _used(plain) == 1
