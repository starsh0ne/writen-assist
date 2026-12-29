"""AI 综合调用客户端：httpx 异步、60 秒超时、JSON 严格校验 + 打回重试一次 + 容错解析。

一次请求同时完成识别、判重与答案生成；图片以 base64 data URL 直传。
仅当响应 JSON 解析失败时打回重试一次；网络/超时/HTTP 错误不重试。
本模块不记录也不输出 Authorization 头或 API Key。
"""

from __future__ import annotations

import base64
import json
import re
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx

from .logging_conf import get_logger

DEFAULT_TIMEOUT = 60.0
MAX_DETAIL_CHARS = 2000

# 强制完整性契约：无论用户配置如何写 system_prompt，都附加到末尾生效。
# 用显式标记做幂等检测；契约文本本身只出现一次标记。
COMPLETENESS_CONTRACT_MARKER = "【强制完整性契约】"
MANDATORY_COMPLETENESS_CONTRACT = (
    "\n\n" + COMPLETENESS_CONTRACT_MARKER + "\n"
    "（本条为强制规则，优先级高于上文任何 JSON 输出格式示例，不可忽略。）\n"
    "1. 完整性判定：必须判断题目、题干、要求是否完整可作答。题目后若跟随输入/输出示例"
    "（如“示例1”“示例 1”“输入示例”“输出示例”“样例 1”“Example 1”等字样），"
    "只有示例的输入、输出及说明齐全且未被截断，才算题目完整；示例被截断、缺少输入或输出、"
    "说明不全时，即使题干本身看着完整，也必须判 is_complete=false。"
    "不确定时一律按 false 处理。\n"
    "2. 输出格式强制：输出的 JSON 中 recognition 对象必须包含 is_complete 布尔字段"
    "（true/false）。即使上文的 JSON 输出格式示例未列出该字段，也必须补上，不得省略、"
    "不得改用其他字段名。"
)

# JSON 格式打回重试的强化提示词：只纠正输出格式，不改动识别/判重/作答的业务要求。
JSON_FORMAT_RETRY_HINT = (
    "【JSON 格式重试要求】\n"
    "你的上次输出不是合法 JSON（具体错误原因见上方解析错误原文），请对照上方你自己的残缺输出，"
    "严格按系统提示的字段要求重新输出单个完整合法的 JSON 对象：\n"
    "1. 必须是单个完整的 JSON 对象，最外层大括号成对闭合，不得遗漏结尾的 }；\n"
    '2. 字符串内部的引号、反斜杠与换行必须正确转义，尤其 answer 中的代码/公式'
    '（如 print("hi")、正则、JSON 片段）必须转义成合法 JSON 字符串；\n'
    "3. 直接输出 JSON 原文，不得输出 Markdown 代码块或 ```json 围栏，"
    "也不要加任何解释性前后缀；\n"
    "4. 不得省略系统提示要求的任何字段（含 recognition.is_complete、duplicate、answer），"
    "字段类型也要与要求一致；\n"
    "5. 结合原始截图重新识别并补全答案，不要原样复述上次的残缺内容。"
)

# 强制出答案指令：首次请求与 JSON 打回重试共用同一份文案，避免两处漂移。
FORCE_ANSWER_HINT = (
    "\n\n【强制出答案】题目可能仍不完整，但必须基于已有截图自行推理给出"
    "最可能的答案，answer 不得为空，并在解析中说明推理依据。"
)


@dataclass
class AIResult:
    """综合调用结果。raw 始终保留原始响应，便于排错。"""

    ok: bool
    data: dict[str, Any] | None
    raw: str
    error_type: str = ""
    error_detail: str = ""
    # 服务端 401 的原始英文 reason（如 quota_exhausted），供结构化判定使用；
    # 展示文案仍由 error_detail 承载，二者互不替代。放最后并带默认值，兼容旧构造。
    auth_reason: str = ""

    @property
    def error(self) -> str:
        return self.error_type


# 统一传输协议：payload 含构造请求所需全部信息（url/headers/body/timeout 及原始输入），
# 返回 (上游原始响应文本, AIResult | None)。成功 (raw, None)；失败 ("", AIResult)。
# 解析、打回重试、补括号容错等业务逻辑仍只由 analyze_once 持有，transport 只负责"发包收文本"。
Transport = Callable[[dict[str, Any]], Awaitable[tuple[str, AIResult | None]]]


def _safe_detail(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text[:MAX_DETAIL_CHARS]


# 模型（尤其多图场景）偶发漏写最外层右花括号：业务字段其实齐全，只差闭合符。
# 直接丢弃会误伤已识别出的答案，故对这类"缺右括号"错误做尾部补 } 的重试。
_MAX_CLOSING_BRACES = 5
_MISSING_BRACE_ERROR_MARKERS = (
    "Expecting ',' delimiter",
    "Expecting property name",
    "Expecting ':' delimiter",
    "Expecting value",
    "Unterminated string",
    "Unterminated object",
)


def _is_missing_brace_error_message(message: str) -> bool:
    """判断解析错误是否属于"末尾缺右花括号"这一族，避免误补真正的非法 JSON。"""
    return any(marker in message for marker in _MISSING_BRACE_ERROR_MARKERS)


def _is_missing_brace_error(exc: json.JSONDecodeError) -> bool:
    """兼容旧调用：直接传 JSONDecodeError 的判定。"""
    return _is_missing_brace_error_message(str(exc))


def _describe_json_error(exc: json.JSONDecodeError) -> str:
    """把 JSONDecodeError 转成可读的错误原文（保留 msg/pos，标明缺右括号嫌疑）。"""
    hint = "（疑似缺少右花括号 }）" if _is_missing_brace_error_message(str(exc)) else ""
    return (f"JSONDecodeError: {exc.msg} at line {exc.lineno} column {exc.colno} "
            f"(char {exc.pos}){hint}")


def _json_candidates(raw: str) -> tuple[list[str], str]:
    """返回 (候选文本列表, 花括号切片)；候选顺序与旧实现一致。"""
    if not raw or not raw.strip():
        return [], ""
    text = raw.strip()
    candidates = [text]

    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    if fence:
        candidates.append(fence.group(1).strip())

    start, end = text.find("{"), text.rfind("}")
    brace_slice = ""
    if 0 <= start < end:
        brace_slice = text[start:end + 1]
        candidates.append(brace_slice)
    return candidates, brace_slice


def parse_json_object_with_error(raw: str) -> tuple[dict[str, Any] | None, str]:
    """严格解析：只判断不补全。返回 (JSON 对象或 None, 错误描述)；成功时错误描述为空。

    错误描述取自 json.JSONDecodeError 的 msg/pos，足以让打回重试提示词说明失败原因。
    这里刻意不含补括号容错，容错统一留在 parse_json_object，避免严格校验误放行。
    """
    candidates, _ = _json_candidates(raw)
    error_text = ""
    for candidate in candidates:
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError as exc:
            error_text = _describe_json_error(exc)  # 最后一个候选（花括号切片）最具代表性
            continue
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            return obj, ""
        error_text = "解析结果不是 JSON 对象"
    return None, error_text or "响应为空或不含 JSON 对象"


def parse_json_object(raw: str) -> dict[str, Any] | None:
    """从可能带 Markdown 围栏或前后废话的响应中提取单个 JSON 对象。

    先走严格解析；全部候选失败且错误属于"缺右括号"一族时，才对花括号切片
    最多补 5 个 } 重试；只有补后能解析出 dict 才返回，绝不吞掉真正非法 JSON。
    对外签名与行为（含补括号容错）保持不变。
    """
    obj, error_text = parse_json_object_with_error(raw)
    if obj is not None:
        return obj

    # 容错补全：模型有时漏写最外层 }（多图尤甚）。仅当严格解析报"缺右括号"
    # 类错误且存在花括号切片时才尝试，且只有补后能解析出 dict 才认账。
    if error_text and _is_missing_brace_error_message(error_text):
        _, brace_slice = _json_candidates(raw)
        if brace_slice:
            repaired = brace_slice
            for _ in range(_MAX_CLOSING_BRACES):
                repaired += "}"
                try:
                    obj = json.loads(repaired)
                    if isinstance(obj, dict):
                        return obj
                except (ValueError, TypeError):
                    continue
    return None


def extract_message_content(raw: str) -> str:
    """从 OpenAI/DeepSeek 标准响应体中提取 choices[0].message.content。

    兼容三种形态：
    1. content 为字符串（本项目的标准路径）；
    2. content 为多模态数组（拼接其中 type=text 的片段）；
    3. 非标准响应（裸业务 JSON）—— 原样返回，交由 parse_json_object 处理。

    解析失败时一律原样返回，绝不丢字节，便于完整保留原始响应排错。
    """
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        envelope = json.loads(text)
    except (ValueError, TypeError):
        return text
    if not isinstance(envelope, dict):
        return text
    choices = envelope.get("choices")
    if not isinstance(choices, list) or not choices:
        return text
    first = choices[0]
    if not isinstance(first, dict):
        return text
    message = first.get("message")
    if not isinstance(message, dict):
        return text
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text") or ""))
        if parts:
            return "".join(parts)
    if content is not None:
        return str(content)
    return text


def build_user_content(
    previous_context: dict[str, Any] | None,
    image_b64: str,
    extra_images: list[str] | None = None,
    force_answer: bool = False,
) -> list[dict[str, Any]]:
    """构造 user content 数组：一个文本 part + 按主图在前顺序排列的图片 parts。

    多图与强制出答案的指令都写进同一个文本 part，保证 user_parts[0] 恒为 text、
    user_parts[1] 恒为主图，不破坏既有调用方的索引断言。
    """
    context = previous_context if isinstance(previous_context, dict) else {}
    text = (
        "【上一道题的上下文（只与这一道题比较，不要与更早的历史题目比较）】\n"
        + json.dumps(context, ensure_ascii=False)
        + "\n\n【指令】\n"
        "请按系统提示要求识别当前截图中的题目，仅与上述上一道题判重，"
        "并按要求输出单个 JSON 对象。若无上一题上下文，一律按新题处理。\n"
        "注意：不要根据屏幕原始题号推断内部编号。"
    )
    images = [image_b64] + list(extra_images or [])
    if len(images) > 1:
        text += (
            f"\n\n【多张截图】以下共 {len(images)} 张截图：第一张为本轮最新截图，"
            f"其余 {len(images) - 1} 张为历史截图（按采集时间从早到晚排列），"
            "请综合还原完整题目。"
        )
    if force_answer:
        text += FORCE_ANSWER_HINT

    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for b64 in images:
        parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
    return parts


def build_retry_user_content(
    business_content: str,
    parse_error: str,
    image_b64: str,
    extra_images: list[str] | None,
    previous_context: dict[str, Any] | None,
    force_answer: bool = False,
) -> list[dict[str, Any]]:
    """构造"格式打回重试"的 user content：文本 part + 原始截图 parts。

    user_parts[0] 恒为 text，含上一题上下文、解析错误原文、模型残缺输出与强化提示词；
    图片顺序与 build_user_content 完全一致（[image_b64] + extra_images，主图在 [1]）。
    force_answer=True 时追加与 build_user_content 相同的强制出答案指令，避免重试丢指令。
    不修改 build_user_content 本身，保持其索引断言与既有测试。
    """
    context = previous_context if isinstance(previous_context, dict) else {}
    text = (
        "【上一道题的上下文（只与这一道题比较，不要与更早的历史题目比较）】\n"
        + json.dumps(context, ensure_ascii=False)
        + "\n\n【JSON 格式打回重试】\n"
        "你的上次输出不是合法 JSON，解析错误原文：\n"
        + str(parse_error or "")
        + "\n\n【你上次的输出（残缺原文，请对照并重新生成）】\n"
        + str(business_content or "")
        + "\n\n" + JSON_FORMAT_RETRY_HINT
    )
    images = [image_b64] + list(extra_images or [])
    if len(images) > 1:
        text += (
            f"\n\n【多张截图】以下共 {len(images)} 张截图：第一张为本轮最新截图，"
            f"其余 {len(images) - 1} 张为历史截图（按采集时间从早到晚排列），"
            "请综合还原完整题目。"
        )
    if force_answer:
        text += FORCE_ANSWER_HINT

    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for b64 in images:
        parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
    return parts


def _with_mandatory_contract(system_prompt: str) -> str:
    """保留用户原提示词全文，仅在末尾附加强制契约；已含标记则原样返回（幂等）。"""
    prompt = system_prompt if isinstance(system_prompt, str) else str(system_prompt or "")
    if COMPLETENESS_CONTRACT_MARKER in prompt:
        return prompt
    return prompt + MANDATORY_COMPLETENESS_CONTRACT


def build_request_body(
    model: str,
    system_prompt: str,
    previous_context: dict[str, Any] | None,
    image_b64: str,
    extra_images: list[str] | None = None,
    force_answer: bool = False,
) -> dict[str, Any]:
    return {
        "model": model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _with_mandatory_contract(system_prompt)},
            {"role": "user", "content": build_user_content(
                previous_context, image_b64, extra_images, force_answer
            )},
        ],
    }


async def _post_chat_completion(
    url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
) -> tuple[str, AIResult | None]:
    """发一次 chat/completions 请求；成功返回 (raw, None)，失败返回 ("", AIResult)。

    超时/HTTP/网络/异常都按原 error_type 归类，绝不重试（只对 JSON 解析失败重试）。
    """
    location = "ai_client.analyze_once"
    log = get_logger()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
            response = await client.post(url, headers=headers, json=body)
            response.raise_for_status()
            raw = response.text
        log.info("ai", location, "综合调用返回",
                 module="ai", status="success", span_id="chat/completions",
                 extra={"http_status": response.status_code, "raw_len": len(raw)})
        return raw, None
    except httpx.TimeoutException as exc:
        log.error("ai", location, "AI 请求超时",
                  module="ai", status="timeout", span_id="chat/completions",
                  error={"type": type(exc).__name__, "message": str(exc), "stack": ""})
        return "", AIResult(False, None, "", "timeout", _safe_detail(exc))
    except httpx.HTTPStatusError as exc:
        # 原始错误响应体完整保留，供 errors.raw_response 落库排错
        log.warn("ai", location, "AI 返回 HTTP 错误",
                 module="ai", status="fail", span_id="chat/completions",
                 extra={"http_status": exc.response.status_code})
        return "", AIResult(False, None, exc.response.text, "http_error", _safe_detail(exc))
    except httpx.RequestError as exc:
        log.error("ai", location, "网络请求失败",
                  module="ai", status="fail", span_id="chat/completions",
                  error={"type": type(exc).__name__, "message": str(exc), "stack": ""})
        return "", AIResult(False, None, "", "network", _safe_detail(exc))
    except Exception as exc:
        log.exception("ai", location, "AI 调用未预期异常", exc=exc,
                      module="ai", status="fail", span_id="chat/completions")
        return "", AIResult(False, None, "", "unexpected", _safe_detail(exc))


def _make_direct_transport(
    url: str, headers: dict[str, str], timeout: float
) -> Transport:
    """默认直连传输：原样转发给 _post_chat_completion，行为与错误分类一个字不改。"""
    async def _direct(payload: dict[str, Any]) -> tuple[str, AIResult | None]:
        return await _post_chat_completion(
            payload["url"], payload["headers"], payload["body"], payload["timeout"]
        )
    return _direct


async def analyze_once(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    previous_context: dict[str, Any] | None,
    image_b64: str,
    extra_images: list[str] | None = None,
    force_answer: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Transport | None = None,
) -> AIResult:
    """综合调用：1) 首次请求；2) JSON 解析失败则打回重试一次；3) 补括号兜底。

    网络/超时/HTTP 错误不重试，最多 2 次 HTTP 请求，绝不循环。
    """
    if not image_b64:
        return AIResult(False, None, "", "empty_image", "截图为空，未发起 AI 请求")
    if not api_key:
        return AIResult(False, None, "", "missing_api_key", "API Key 未配置")

    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}  # 绝不入日志

    # 传输层只负责发包收文本；未注入时保持原直连行为。下面的解析/重试/容错逻辑不分模式。
    active_transport: Transport = transport or _make_direct_transport(url, headers, timeout)
    # 每轮只生成一次 request_id，首次请求与打回重试都从 base_payload 展开，
    # 因此共用同一个幂等键；仅放在 payload 层，不进入 body/messages（body 原样透传上游）。
    request_id = uuid.uuid4().hex
    base_payload: dict[str, Any] = {
        "request_id": request_id,
        "url": url,
        "headers": headers,
        "timeout": timeout,
        "model": model,
        "system_prompt": system_prompt,
        "previous_context": previous_context,
        "image_b64": image_b64,
        "extra_images": extra_images,
        "force_answer": force_answer,
    }

    log = get_logger()
    location = "ai_client.analyze_once"
    log.info("ai", location, "发起综合调用",
             module="ai", status="start", span_id="chat/completions",
             extra={"model": model, "base_url": base_url, "image_b64_len": len(image_b64),
                    "has_previous": bool(previous_context),
                    "image_count": 1 + len(extra_images or []),
                    "force_answer": force_answer})

    # ---- 第 1 次请求：原输入 ----
    first_body = build_request_body(model, system_prompt, previous_context, image_b64,
                                    extra_images, force_answer)
    raw, error_result = await active_transport({**base_payload, "body": first_body})
    if error_result is not None:
        return error_result

    business_content = extract_message_content(raw)
    data, parse_error = parse_json_object_with_error(business_content)
    if data is not None:
        log.info("ai", location, "AI 响应解析成功",
                 module="ai", status="success", span_id="parse",
                 extra={"keys": sorted(list(data.keys()))})
        return AIResult(True, data, raw)

    # ---- 第 2 次请求：带原始截图 + 残缺输出 + 解析错误 + 强化提示词，打回重试一次 ----
    log.warn("ai", location, "AI 响应 JSON 解析失败，打回重试一次",
             module="ai", status="fail", span_id="parse",
             extra={"retry": 1, "parse_error": parse_error,
                    "content_len": len(business_content), "raw_head": raw[:200]})
    retry_body = {
        "model": model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _with_mandatory_contract(system_prompt)},
            {"role": "user", "content": build_retry_user_content(
                business_content, parse_error, image_b64, extra_images, previous_context,
                force_answer,
            )},
        ],
    }
    log.info("ai", location, "发起 JSON 格式打回重试",
             module="ai", status="start", span_id="chat/completions/retry",
             extra={"retry": 1, "parse_error": parse_error})
    # retry_attempt=1 仅在 JSON 解析失败打回重试时出现，供服务模式传输层发送
    # X-Retry-Attempt: 1；首次请求不带该键，避免重复扣费。
    raw_retry, error_result = await active_transport(
        {**base_payload, "body": retry_body, "retry_attempt": 1}
    )
    if error_result is not None:
        return error_result

    retry_content = extract_message_content(raw_retry)
    retry_data, retry_error = parse_json_object_with_error(retry_content)
    if retry_data is not None:
        log.info("ai", location, "AI 重试响应解析成功",
                 module="ai", status="success", span_id="parse/retry",
                 extra={"retry": 1, "keys": sorted(list(retry_data.keys()))})
        return AIResult(True, retry_data, raw_retry)

    # ---- 兜底：重试仍不合格时，才启用原有补括号容错 ----
    repaired = parse_json_object(retry_content)
    if repaired is not None:
        log.warn("ai", location, "重试严格解析失败，补括号容错救回",
                 module="ai", status="success", span_id="parse/retry-fallback",
                 extra={"retry": 1, "parse_error": retry_error,
                        "keys": sorted(list(repaired.keys()))})
        return AIResult(True, repaired, raw_retry)

    log.warn("ai", location, "AI 响应 JSON 解析失败（含重试与容错）",
             module="ai", status="fail", span_id="parse/retry-fallback",
             extra={"retry": 1, "parse_error": retry_error, "raw_head": raw_retry[:200]})
    return AIResult(False, None, raw_retry, "json_parse",
                    "AI 响应不是合法 JSON 对象（含重试与容错）")


async def test_connection(
    *, base_url: str, api_key: str, model: str, timeout: float = 10.0
) -> tuple[bool, str]:
    """连通性测试：只发文本，不上传图片。返回 (是否成功, 提示文字)。"""
    if not api_key:
        return False, "API Key 未配置"
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {
        "model": model,
        "temperature": 0.2,
        "messages": [{"role": "user", "content": "请只回复 OK"}],
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
            response = await client.post(url, headers=headers, json=body)
            response.raise_for_status()
            return True, "连接成功"
    except httpx.TimeoutException as exc:
        return False, f"请求超时：{_safe_detail(exc)}"
    except httpx.HTTPStatusError as exc:
        return False, f"HTTP {exc.response.status_code}：{_safe_detail(exc)}"
    except Exception as exc:
        return False, f"连接失败：{_safe_detail(exc)}"


def image_to_base64(image_bytes: bytes) -> str:
    return base64.b64encode(image_bytes).decode("ascii")
