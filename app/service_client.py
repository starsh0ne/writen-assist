"""服务模式传输层：把请求交给本地 FastAPI 服务，服务端独持 DeepSeek Key。

关键约束：
- 解析/打回重试/补括号容错等业务逻辑仍只由 ai_client.analyze_once 持有，
  本模块只负责"发包收文本"，绝不复制第二份解析逻辑；
- 不打印、不落日志授权密钥明文，错误详情也做一次脱敏；
- error_type 只用 UI 已支持的 http_error/timeout/network/unexpected。
"""

from __future__ import annotations

import asyncio
import importlib
import logging
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import ai_client
from .ai_client import AIResult

# 开发态默认地址；发布构建由 deploy/build_release.py 注入 app/release_url.py 覆盖
LOCAL_DEFAULT_SERVICE_URL = "http://127.0.0.1:29371"


def _is_valid_release_url(value: object) -> bool:
    """校验构建注入的公网 HTTPS 地址：https:// 开头、主机非空、无空白/引号/控制字符。"""
    if not isinstance(value, str) or not value.startswith("https://"):
        return False
    if not value.isascii():
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    if any(ch in value for ch in ('"', "'", "`", "\\", "<", ">")):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname)


def _resolve_default_service_url() -> str:
    """读取构建注入的 app/release_url.py；缺失或非法时回落本地默认地址。"""
    try:
        release_url = importlib.import_module("app.release_url")
        candidate = getattr(release_url, "RELEASE_SERVICE_URL", "")
        if _is_valid_release_url(candidate):
            return candidate
    except Exception:
        pass
    return LOCAL_DEFAULT_SERVICE_URL


DEFAULT_SERVICE_URL = _resolve_default_service_url()

_VERIFY_TIMEOUT = 10.0
_ANALYZE_TIMEOUT = 60.0
_LOGGER = logging.getLogger(__name__)

SERVER_BUSY_TEXT = "服务端繁忙，请稍后重试。"
# 仅用于 /health 与 /v1/auth/verify 两个探测按钮：连不上服务（未安装/未启动/地址错）
# 与「服务端繁忙」区分，避免首次安装时误导用户；答题传输的 network 文案保持不变。
SERVICE_UNREACHABLE_TEXT = "无法连接服务端，请先启动本机服务并核对服务地址"
RATE_LIMIT_TEXT = "服务繁忙，请稍后再试"
# 查询额度防滥用与冻结文案（与 server/auth.py 常量严格一致）
VERIFY_ABUSE_WARNING_TEXT = "请不要恶意查询，有封号风险"
FROZEN_TEXT = "请联系管理员解冻"
# 409 request_in_flight 有界退避：最多额外 2 次，间隔 1s / 2s（monkeypatch asyncio.sleep 可免真等待）。
IN_FLIGHT_BACKOFF_SECONDS = (1.0, 2.0)

# 额度耗尽的结构化 reason（与 server/auth.py 的 REASON_* 常量一致）。
# 判定只认这两个英文 reason，绝不依赖中文展示文案。
QUOTA_REASONS = ("quota_exhausted", "token_quota_exhausted")
# 契约保留名：本客户端不依赖 HTTP 头传 reason，而是写入 AIResult.auth_reason。
AUTH_REASON_HEADER = "X-Auth-Reason"

_REASON_ZH = {
    "invalid_key": "授权密钥无效",
    "expired": "授权已过期",
    "revoked": "授权已被撤销",
    "quota_exhausted": "授权额度已用尽",
    "token_quota_exhausted": "授权 token 额度已用尽",
    "verify_abuse_warning": VERIFY_ABUSE_WARNING_TEXT,
    "frozen": FROZEN_TEXT,
}


def _safe_detail(exc: BaseException, secret: str = "") -> str:
    """复用 ai_client 的错误详情截断，并兜底抹掉可能回显的密钥明文。"""
    text = ai_client._safe_detail(exc)
    if secret:
        text = text.replace(secret, "***")
    return text


def _mask(text: str, secret: str = "") -> str:
    if secret:
        return str(text).replace(secret, "***")
    return str(text)


def _service_body(payload: dict[str, Any]) -> dict[str, Any]:
    """复用 ai_client 构造的 body：正常路径直接转发 analyze_once 的 body，
    其中首次/重试 body 均由 build_request_body / _with_mandatory_contract 生成，
    打回重试提示词也随之透传。仅当 payload 缺 body 时才回退到 build_request_body。
    """
    body = payload.get("body")
    if isinstance(body, dict) and body:
        return body
    return ai_client.build_request_body(
        model=str(payload.get("model") or ""),
        system_prompt=str(payload.get("system_prompt") or ""),
        previous_context=payload.get("previous_context"),
        image_b64=str(payload.get("image_b64") or ""),
        extra_images=payload.get("extra_images"),
        force_answer=bool(payload.get("force_answer", False)),
    )


def _error_type_for_status(status_code: int) -> str:
    """服务端错误状态映射为 UI 已支持的 error_type，不新增类型（含 429/409）。"""
    if status_code in (409, 429):
        return "http_error"
    return "timeout" if status_code == 504 else "http_error"


def _is_in_flight_conflict(response: httpx.Response) -> bool:
    """判定 409 是否为首次仍在途的 request_in_flight。"""
    try:
        data = response.json()
    except Exception:
        return False
    return isinstance(data, dict) and data.get("detail") == "request_in_flight"


def _log_rate_limit(response: httpx.Response, secret: str = "") -> None:
    """429 时仅把 Retry-After 写入 debug 日志；不实现自动退避重试，绝不打印密钥。"""
    headers = getattr(response, "headers", None)
    retry_after = ""
    if headers is not None:
        try:
            retry_after = str(headers.get("Retry-After") or "")
        except Exception:
            retry_after = ""
    if retry_after:
        _LOGGER.debug("service rate limited, Retry-After=%s", _mask(retry_after, secret))


def is_quota_exhausted(error_result: AIResult | None) -> bool:
    """额度耗尽判定：只看结构化 auth_reason，不做中文文案匹配。

    network/timeout/5xx 以及 invalid_key/expired/revoked 都返回 False，
    保持既有"继续下一轮"流程。
    """
    return bool(error_result is not None and error_result.auth_reason in QUOTA_REASONS)


def _response_detail(response: httpx.Response, secret: str = "") -> str:
    """从服务端错误体 {"detail": ...} 取可读文案，绝不回显密钥。"""
    text = ""
    try:
        data = response.json()
    except Exception:
        data = None
    if isinstance(data, dict):
        detail = data.get("detail", "")
        if isinstance(detail, list):
            detail = "; ".join(str(x) for x in detail)
        text = str(detail or "")
    if not text:
        text = str(response.text or "")
    return _mask(text[:ai_client.MAX_DETAIL_CHARS], secret)


def make_service_transport(service_url: str, license_key: str) -> ai_client.Transport:
    """构造符合 ai_client 传输协议的 async transport。

    payload 由 analyze_once 提供（含 body/timeout/url/headers 及原始输入）；
    服务端 200 的 raw 原样交回 analyze_once，401/502/504 等转成既有 AIResult 分类。
    """
    # C3 最后一道防御：非法地址绝不发出带密钥的请求（延迟导入避免与 config 循环依赖）
    from .config import validate_service_url

    base = str(service_url or DEFAULT_SERVICE_URL).strip().rstrip("/")
    secret = str(license_key or "")
    if not validate_service_url(base):
        async def _invalid_transport(payload: dict[str, Any]) -> tuple[str, AIResult | None]:
            return "", AIResult(False, None, "", "unexpected", "服务地址无效")

        return _invalid_transport

    async def _transport(payload: dict[str, Any]) -> tuple[str, AIResult | None]:
        url = base + "/v1/analyze"
        headers = {"X-License-Key": secret, "Content-Type": "application/json"}
        # request_id 由 analyze_once 每轮生成一次，首次与打回重试共用；服务端据此做扣费幂等。
        # 仅作为 HTTP 头透传，不写入 body；缺省/空值时保持旧调用行为（不带头）。
        request_id = str(payload.get("request_id") or "")
        if request_id:
            headers["X-Request-Id"] = request_id
        # 仅 JSON 打回重试标记（payload.retry_attempt == 1）发送 X-Retry-Attempt: 1。
        if payload.get("retry_attempt") == 1:
            headers["X-Retry-Attempt"] = "1"
        body = _service_body(payload)
        timeout = float(payload.get("timeout") or _ANALYZE_TIMEOUT)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
                response = await client.post(url, headers=headers, json=body)
                # 首次仍在途时做有界退避重试（1s / 2s），避免把 409 原文暴露给用户。
                for delay in IN_FLIGHT_BACKOFF_SECONDS:
                    if response.status_code != 409 or not _is_in_flight_conflict(response):
                        break
                    await asyncio.sleep(delay)
                    response = await client.post(url, headers=headers, json=body)
            if response.status_code == 409 and _is_in_flight_conflict(response):
                return "", AIResult(False, None, "", "http_error", RATE_LIMIT_TEXT, "")
            if response.status_code == 200:
                try:
                    data = response.json()
                except Exception:
                    return "", AIResult(False, None, "", "unexpected", "服务响应不是合法 JSON")
                raw = data.get("raw", "") if isinstance(data, dict) else ""
                return str(raw or ""), None
            if response.status_code == 429:
                _log_rate_limit(response, secret)
                # 限流专属文案，auth_reason 留空以避免触发额度耗尽暂停；不做自动重试
                return "", AIResult(
                    False, None, "", "http_error", RATE_LIMIT_TEXT, ""
                )
            # 401 的原始英文 reason 单独写入 auth_reason，供客户端结构化判定；
            # error_detail 仍保留中文文案用于展示，二者用途不同。
            auth_reason = (
                _response_reason(response, secret) if response.status_code == 401 else ""
            )
            return "", AIResult(
                False, None, "", _error_type_for_status(response.status_code),
                _detail_for_response(response, secret), auth_reason,
            )
        except httpx.TimeoutException:
            return "", AIResult(False, None, "", "timeout", SERVER_BUSY_TEXT)
        except httpx.RequestError:
            return "", AIResult(False, None, "", "network", SERVER_BUSY_TEXT)
        except Exception as exc:
            return "", AIResult(False, None, "", "unexpected", _safe_detail(exc, secret))

    return _transport


def _response_reason(response: httpx.Response, secret: str = "") -> str:
    """取服务端错误体的原始 reason（英文），只用于结构化判定，不用于展示。"""
    try:
        data = response.json()
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    detail = data.get("detail", "")
    if isinstance(detail, list):
        detail = "; ".join(str(x) for x in detail)
    return _mask(str(detail or ""), secret)


def _reason_text(reason: str) -> str:
    """服务端 reason 映射成中文提示；未知原因原样保留便于排错。"""
    key = str(reason or "")
    if key in _REASON_ZH:
        return _REASON_ZH[key]
    return f"授权验证失败：{key or '未知原因'}"


def _detail_for_response(response: httpx.Response, secret: str = "") -> str:
    """按响应状态分流错误文案：429 限流专属，5xx 统一繁忙，401 保留 reason 中文，其它 4xx 原样。"""
    if response.status_code == 429:
        return RATE_LIMIT_TEXT
    if response.status_code >= 500:
        return SERVER_BUSY_TEXT
    detail = _response_detail(response, secret)
    if response.status_code == 401:
        return _reason_text(detail)
    return detail


async def verify_license(service_url: str, license_key: str) -> tuple[bool, str]:
    """调 /v1/auth/verify，返回 (是否有效, 中文提示文案)。绝不回显密钥。"""
    # C3 最后一道防御：非法地址绝不发出带密钥的请求
    from .config import validate_service_url

    base = str(service_url or DEFAULT_SERVICE_URL).strip().rstrip("/")
    if not validate_service_url(base):
        return False, "服务地址无效"
    url = base + "/v1/auth/verify"
    secret = str(license_key or "")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(_VERIFY_TIMEOUT)) as client:
            response = await client.post(
                url,
                headers={"Content-Type": "application/json"},
                json={"license_key": secret},
            )
        try:
            data = response.json()
        except Exception:
            data = None
        if not isinstance(data, dict):
            data = {}

        if response.status_code == 429:
            _log_rate_limit(response, secret)
            if data.get("reason") == "verify_abuse_warning":
                return False, VERIFY_ABUSE_WARNING_TEXT
            return False, RATE_LIMIT_TEXT

        if response.status_code >= 500:
            return False, SERVER_BUSY_TEXT

        # 冻结优先于通用 401 reason 映射，保证文案与服务端完全一致
        if data.get("reason") == "frozen" or data.get("message") == FROZEN_TEXT:
            return False, FROZEN_TEXT

        if response.status_code == 200 and data.get("valid") is True:
            tip = "授权验证成功"
            expires = data.get("expires_at")
            if expires:
                tip += f"，有效期至 {expires}"
            remaining = data.get("remaining")
            if isinstance(remaining, int):
                tip += f"，剩余额度 {remaining}"
            # token 计费提示：token_quota=0（未启用 token 计费）时不提示。
            token_quota = data.get("token_quota")
            token_remaining = data.get("token_remaining")
            if token_quota and isinstance(token_remaining, int):
                tip += f"，剩余 token 额度 {token_remaining}"
            return True, _mask(tip, secret)

        if response.status_code == 401 or data.get("valid") is False:
            return False, _mask(_reason_text(str(data.get("reason") or "")), secret)
        return False, _mask(f"授权验证失败（HTTP {response.status_code}）", secret)
    except httpx.TimeoutException:
        return False, SERVER_BUSY_TEXT
    except httpx.RequestError:
        return False, SERVICE_UNREACHABLE_TEXT
    except Exception as exc:
        return False, f"验证失败：{_safe_detail(exc, secret)}"


async def check_service_health(service_url: str) -> tuple[bool, str]:
    """检查服务端是否在线：GET {base}/health，不发送任何授权密钥。

    与 verify_license 职责分离：仅探测服务可达性，不暴露密钥，也不触碰 /v1/auth/verify；
    所有返回文案均为固定文本，绝不回显密钥或响应体。
    """
    # C3 最后一道防御：非法地址直接拒绝，不发出任何请求
    from .config import validate_service_url

    base = str(service_url or DEFAULT_SERVICE_URL).strip().rstrip("/")
    if not validate_service_url(base):
        return False, "服务地址无效"
    url = base + "/health"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(_VERIFY_TIMEOUT)) as client:
            response = await client.get(url)
        status_code = response.status_code
        if status_code == 200:
            return True, "服务连接正常"
        if status_code == 429:
            return False, RATE_LIMIT_TEXT
        if status_code >= 500:
            return False, SERVER_BUSY_TEXT
        return False, f"服务不可用（HTTP {status_code}）"
    except httpx.TimeoutException:
        return False, SERVER_BUSY_TEXT
    except httpx.RequestError:
        return False, SERVICE_UNREACHABLE_TEXT
