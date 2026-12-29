"""D1 回归测试：必须按标准 OpenAI/DeepSeek 包装体解包业务 JSON，且保留完整原始响应。

所有 HTTP 交互均使用本地假客户端，不访问真实网络。
"""

from __future__ import annotations

import asyncio
import inspect
import json

import httpx

from app import ai_client


def _wrapper(business_content: str) -> str:
    """构造标准 chat/completions 响应包装体。"""
    return json.dumps({
        "id": "chatcmpl-test", "object": "chat.completion",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": business_content},
            "finish_reason": "stop",
        }],
    }, ensure_ascii=False)


class _FakeResponse:
    status_code = 200

    def __init__(self, text: str):
        self.text = text

    def raise_for_status(self) -> None:
        return None


class _FakeClient:
    def __init__(self, text: str):
        self._response = _FakeResponse(text)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, *args, **kwargs):
        return self._response


def _call(monkeypatch, raw: str) -> ai_client.AIResult:
    monkeypatch.setattr(
        ai_client.httpx, "AsyncClient", lambda *a, **k: _FakeClient(raw)
    )
    return asyncio.run(ai_client.analyze_once(
        base_url="http://mock.local", api_key="test-key", model="deepseek-flash",
        system_prompt="sys", previous_context=None, image_b64="QUJD", timeout=1,
    ))


def test_extract_standard_wrapper_string_content():
    business = json.dumps({"recognition": {"content": "题目"}, "answer": {"answer": "A"}},
                          ensure_ascii=False)
    assert ai_client.extract_message_content(_wrapper(business)) == business


def test_extract_multimodal_array_content():
    business = '{"ok": true}'
    raw = json.dumps({"choices": [{"message": {
        "content": [{"type": "text", "text": business}]}}]})
    assert ai_client.extract_message_content(raw) == business


def test_extract_falls_back_to_plain_business_json():
    assert ai_client.extract_message_content('{"a": 1}') == '{"a": 1}'


def test_analyze_once_parses_business_json_from_standard_wrapper(monkeypatch):
    business = {
        "recognition": {"content": "1+1=?", "options": [], "screen_number": None,
                        "question_type": "choice", "recognition_status": "success"},
        "duplicate": {"is_duplicate": False, "confidence": "high", "reason": "无上一题"},
        "answer": {"answer": "A. 2", "explanation": "1+1=2"},
    }
    raw = _wrapper(json.dumps(business, ensure_ascii=False))
    result = _call(monkeypatch, raw)

    assert result.ok is True
    assert result.data == business
    assert result.error_type == ""
    assert result.raw == raw  # 完整原始响应体


def test_analyze_once_keeps_full_raw_on_bad_business_json(monkeypatch):
    """非法业务 JSON 时，原始响应体（含标记串）必须完整保留供排错。"""
    raw = _wrapper("RAW_MARKER_ZZZ 这不是 JSON")
    result = _call(monkeypatch, raw)

    assert result.ok is False
    assert result.error_type == "json_parse"
    assert result.data is None
    assert "RAW_MARKER_ZZZ" in result.raw
    assert result.raw == raw


def test_build_request_body_appends_contract_and_keeps_original_prompt():
    """注入后的 system_prompt 必须保留用户原文，并含 is_complete 与示例完整性规则。"""
    original = "用户旧提示词：输出 recognition 即可，不要求 is_complete"
    body = ai_client.build_request_body("m", original, None, "QUJD")
    content = body["messages"][0]["content"]

    assert original in content
    assert content.startswith(original)  # 原文在前，契约仅追加到末尾
    assert ai_client.MANDATORY_COMPLETENESS_CONTRACT in content
    assert "recognition 对象必须包含 is_complete 布尔字段" in content
    assert "即使上文的 JSON 输出格式示例未列出该字段，也必须补上" in content
    assert "示例" in content and "截断" in content and "is_complete=false" in content


def _realistic_business():
    """与线上一致的完整业务 JSON（含 recognition/duplicate/answer 三个键）。"""
    return {
        "recognition": {
            "content": "1+1=?",
            "options": [{"mark": "A", "text": "2"}],
            "screen_number": None,
            "question_type": "choice",
            "recognition_status": "success",
            "is_complete": True,
        },
        "duplicate": {"is_duplicate": False, "confidence": "high", "reason": "无上一题"},
        "answer": {"answer": "A. 2", "explanation": "1+1=2"},
    }


def test_parse_json_object_repairs_missing_outer_brace():
    """真实故障回归：多图返回最外层少一个 }，补 1 个括号后三键须全部解析出来。"""
    business = _realistic_business()
    valid = json.dumps(business, ensure_ascii=False)
    # 模拟数据库原文：停在 answer 对象的 } 处，最外层 } 丢失
    broken = valid[:-1]
    assert broken.endswith("}") and not broken.endswith("}}")

    obj = ai_client.parse_json_object(broken)
    assert obj is not None
    assert set(obj.keys()) == {"recognition", "duplicate", "answer"}
    assert obj["answer"]["answer"] == "A. 2"
    assert obj["recognition"]["is_complete"] is True


def test_analyze_once_repairs_missing_outer_brace(monkeypatch):
    """端到端回归：标准包装体内业务 JSON 缺最外层 } 时 ai_result.ok 应为 True。"""
    broken = json.dumps(_realistic_business(), ensure_ascii=False)[:-1]
    result = _call(monkeypatch, _wrapper(broken))

    assert result.ok is True
    assert result.error_type == ""
    assert result.data["answer"]["answer"] == "A. 2"


def test_parse_json_object_keeps_normal_and_fenced_behavior():
    """正常 JSON、围栏、前后废话的成功路径行为不变。"""
    valid = json.dumps(_realistic_business(), ensure_ascii=False)
    assert ai_client.parse_json_object(valid) == _realistic_business()
    assert ai_client.parse_json_object(f"```json\n{valid}\n```") == _realistic_business()
    assert ai_client.parse_json_object(f"说明：\n{valid}\n完毕") == _realistic_business()


def test_parse_json_object_does_not_rescue_truly_invalid_json():
    """补括号也救不回的非法 JSON 必须继续返回 None，不吞掉真正的错误。"""
    assert ai_client.parse_json_object("not json") is None
    assert ai_client.parse_json_object('{"a": 1, "b": }') is None
    assert ai_client.parse_json_object('{"a": {"b": }') is None
    assert ai_client.parse_json_object('```json\n{"a": 1, "b": }\n```') is None


def test_build_request_body_contract_injection_is_idempotent():
    """已含契约标记的 system_prompt 再传一次不会重复附加。"""
    original = "sys"
    once = ai_client.build_request_body("m", original, None, "QUJD")["messages"][0]["content"]
    twice = ai_client.build_request_body("m", once, None, "QUJD")["messages"][0]["content"]

    assert once.count(ai_client.COMPLETENESS_CONTRACT_MARKER) == 1
    assert twice == once
    assert twice.count(ai_client.COMPLETENESS_CONTRACT_MARKER) == 1


def test_build_request_body_keeps_user_parts_index_contract():
    """注入只改 system_prompt，user_parts[0]/[1] 的索引约束不变。"""
    body = ai_client.build_request_body(
        "m", "sys", None, "MAIN_B64", ["EXTRA_B64"], force_answer=True
    )
    user_parts = body["messages"][1]["content"]

    assert user_parts[0]["type"] == "text"
    assert user_parts[1]["type"] == "image_url"
    assert user_parts[1]["image_url"]["url"].endswith("MAIN_B64")
    assert [p["type"] for p in user_parts] == ["text", "image_url", "image_url"]
    assert "强制出答案" in user_parts[0]["text"]


# ==================== JSON 格式打回重试 ====================

class _SequenceClient:
    """按序返回每次 post 的结果（字符串 / 响应对象 / 异常），并记录调用参数。"""

    def __init__(self, *outcomes):
        self._outcomes = list(outcomes)
        self.calls: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, *args, **kwargs):
        self.calls.append({"args": args, "kwargs": kwargs})
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if hasattr(outcome, "raise_for_status"):
            return outcome
        return _FakeResponse(outcome)


def _call_with_client(monkeypatch, client, **overrides):
    monkeypatch.setattr(ai_client.httpx, "AsyncClient", lambda *a, **k: client)
    params = dict(
        base_url="http://mock.local", api_key="test-key", model="m",
        system_prompt="sys", previous_context=None, image_b64="MAIN",
        extra_images=["EXTRA"], timeout=1,
    )
    params.update(overrides)
    return asyncio.run(ai_client.analyze_once(**params))


def _bodies(client):
    return [call["kwargs"]["json"] for call in client.calls]


def test_build_retry_user_content_carries_error_broken_output_hint_and_images():
    broken = '{"recognition": {"content": "题目"}'
    err = "JSONDecodeError: Expecting ',' delimiter at line 1 column 5 (char 4)"
    parts = ai_client.build_retry_user_content(
        broken, err, "MAIN_B64", ["EXTRA1", "EXTRA2"], {"content": "上一题"}
    )

    assert parts[0]["type"] == "text"
    text = parts[0]["text"]
    assert "上一题" in text
    assert "你的上次输出不是合法 JSON" in text
    assert err in text
    assert broken in text
    assert ai_client.JSON_FORMAT_RETRY_HINT in text
    assert "强制出答案" not in text  # 默认不带强制出答案指令
    assert [p["type"] for p in parts] == ["text", "image_url", "image_url", "image_url"]
    assert [p["image_url"]["url"] for p in parts[1:]] == [
        "data:image/png;base64,MAIN_B64",
        "data:image/png;base64,EXTRA1",
        "data:image/png;base64,EXTRA2",
    ]


def test_build_retry_user_content_force_answer_hint():
    """force_answer=True 时重试文本必须携带与首次请求同语义的强制出答案指令。"""
    parts = ai_client.build_retry_user_content(
        '{"broken":', "parse error", "MAIN_B64", None, None, force_answer=True
    )
    text = parts[0]["text"]

    assert ai_client.FORCE_ANSWER_HINT in text
    assert "强制出答案" in text
    assert "answer 不得为空" in text
    assert "推理依据" in text
    assert [p["type"] for p in parts] == ["text", "image_url"]


def test_parse_json_object_with_error_reports_json_error_and_is_strict():
    obj, err = ai_client.parse_json_object_with_error('{"a": 1}')
    assert obj == {"a": 1} and err == ""

    obj, err = ai_client.parse_json_object_with_error("RAW_MARKER not json")
    assert obj is None
    assert "JSONDecodeError" in err
    assert "Expecting value" in err and "(char 0)" in err


def test_parse_json_object_with_error_is_strict_and_parse_json_object_repairs():
    broken = json.dumps(_realistic_business(), ensure_ascii=False)[:-1]
    obj, err = ai_client.parse_json_object_with_error(broken)
    assert obj is None  # 严格校验不补全
    assert err and "右花括号" in err
    assert ai_client.parse_json_object(broken) == _realistic_business()  # 兜底仍生效


def test_analyze_once_retries_on_bad_json_then_succeeds(monkeypatch):
    broken = json.dumps(_realistic_business(), ensure_ascii=False)[:-1]
    good = json.dumps(_realistic_business(), ensure_ascii=False)
    client = _SequenceClient(_wrapper(broken), _wrapper(good))

    result = _call_with_client(monkeypatch, client)

    assert result.ok is True
    assert result.data == _realistic_business()
    assert result.raw == _wrapper(good)
    assert len(client.calls) == 2
    bodies = _bodies(client)
    assert all(b["response_format"] == {"type": "json_object"} for b in bodies)
    assert bodies[1]["messages"][0]["content"] == ai_client._with_mandatory_contract("sys")
    retry_parts = bodies[1]["messages"][1]["content"]
    assert retry_parts[0]["type"] == "text"
    assert "你的上次输出不是合法 JSON" in retry_parts[0]["text"]
    assert broken in retry_parts[0]["text"]
    assert ai_client.JSON_FORMAT_RETRY_HINT in retry_parts[0]["text"]
    assert retry_parts[1]["image_url"]["url"].endswith("MAIN")
    assert retry_parts[2]["image_url"]["url"].endswith("EXTRA")


def test_analyze_once_retry_keeps_force_answer_hint(monkeypatch):
    """端到端回归：force_answer 轮次首返坏 JSON 时，重试请求仍须强制出答案。"""
    broken = json.dumps(_realistic_business(), ensure_ascii=False)[:-1]
    good = json.dumps(_realistic_business(), ensure_ascii=False)
    client = _SequenceClient(_wrapper(broken), _wrapper(good))

    result = _call_with_client(monkeypatch, client, force_answer=True)

    assert result.ok is True
    assert len(client.calls) == 2
    bodies = _bodies(client)
    assert "强制出答案" in bodies[0]["messages"][1]["content"][0]["text"]
    retry_text = bodies[1]["messages"][1]["content"][0]["text"]
    assert ai_client.FORCE_ANSWER_HINT in retry_text
    assert "answer 不得为空" in retry_text
    assert "推理依据" in retry_text


def test_analyze_once_retry_failure_falls_back_to_brace_repair(monkeypatch):
    broken = json.dumps(_realistic_business(), ensure_ascii=False)[:-1]
    client = _SequenceClient(_wrapper("NOT_JSON_AT_ALL"), _wrapper(broken))

    result = _call_with_client(monkeypatch, client)

    assert result.ok is True
    assert len(client.calls) == 2
    assert result.data["answer"]["answer"] == "A. 2"


def test_analyze_once_returns_json_parse_when_retry_and_fallback_fail(monkeypatch):
    client = _SequenceClient(_wrapper("FIRST_BAD"), _wrapper("SECOND_BAD"))

    result = _call_with_client(monkeypatch, client)

    assert result.ok is False
    assert result.error_type == "json_parse"
    assert "含重试与容错" in result.error_detail
    assert "SECOND_BAD" in result.raw
    assert len(client.calls) == 2


def test_analyze_once_does_not_retry_on_timeout_or_http_error(monkeypatch):
    client = _SequenceClient(httpx.TimeoutException("timeout"))
    result = _call_with_client(monkeypatch, client)
    assert result.error_type == "timeout"
    assert len(client.calls) == 1

    request = httpx.Request("POST", "http://mock.local/chat/completions")
    response = httpx.Response(500, text="SERVER_BROKEN", request=request)
    http_error = httpx.HTTPStatusError("500 Server Error", request=request, response=response)
    client2 = _SequenceClient(http_error)
    result2 = _call_with_client(monkeypatch, client2)
    assert result2.error_type == "http_error"
    assert result2.raw == "SERVER_BROKEN"
    assert len(client2.calls) == 1


def test_analyze_once_retry_payload_retry_attempt_via_transport():
    """仅 JSON 打回重试的 transport 载荷带 retry_attempt=1，首次不带且共用同一 request_id。"""
    broken = json.dumps(_realistic_business(), ensure_ascii=False)[:-1]
    good = json.dumps(_realistic_business(), ensure_ascii=False)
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
    assert "retry_attempt" not in seen[0]
    assert seen[1]["retry_attempt"] == 1
    assert seen[0]["request_id"] == seen[1]["request_id"]


def test_analyze_once_has_no_charge_group_parameter():
    """analyze_once 签名与 payload 均不再含 charge_group；request_id 仍保留。"""
    assert "charge_group" not in inspect.signature(ai_client.analyze_once).parameters

    seen: list[dict] = []

    async def fake_transport(payload):
        seen.append(payload)
        return (_wrapper(json.dumps({"ok": True})), None)

    common = dict(
        base_url="http://unused", api_key="LICENSE", model="m", system_prompt="sys",
        previous_context=None, image_b64="IMG", transport=fake_transport,
    )
    asyncio.run(ai_client.analyze_once(**common))

    assert "charge_group" not in seen[0]
    assert "request_id" in seen[0]
    assert "charge_group" not in seen[0]["body"]
    assert "charge_group" not in json.dumps(seen[0]["body"], ensure_ascii=False)

