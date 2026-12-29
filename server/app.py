"""FastAPI 服务端：四个端点严格按 API 契约实现。

安全约定：
  * 不记录、不回显 license key 明文或 DeepSeek API Key；
  * 只把 hash 写入 usage_logs；
  * 配额在拿到上游成功响应后按判定差异化扣：完整题 2、重复/不完整 1；
  * 每轮请求按判定独立扣费，同一道题的重试链不封顶；
  * 携带 X-Request-Id 的同一轮（首次 + 打回重试）token 只累加一次，配额只扣一次；
    同一轮至多 2 次上游调用 / 1 次扣费，JSON 打回重试不重复扣费；
    幂等缓存命中与打回重试写 idempotent_hit / idempotent_retry 轻量审计，不计入成功统计；
  * analyze 上游失败不扣也不退还配额，token 按本轮实际累加值退还；
  * 密钥生命周期：次数或 Token 用尽（exhausted_at）后 30 天由后台物理删除，
    续费后若不再用尽则清空 exhausted_at 恢复可用；
  * 管理端提供 /admin/keys/delete 物理删除、/admin/keys/renew 续费与
    /admin/keys/freeze、/admin/keys/unfreeze 冻结/解冻，不再提供撤销接口；
    revoked 仅兼容历史库中的旧撤销记录；
  * /v1/auth/verify 每密钥每小时 10 次正常查询，第 11~13 次警告并冻结，
    冻结后 3 次「请联系管理员解冻」，之后静默不响应该密钥的任何请求。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

from . import auth, config, rate_limit, store
from .config import (
    DEFAULT_UPSTREAM_KEEPALIVE_EXPIRY,
    DEFAULT_UPSTREAM_MAX_KEEPALIVE_CONNECTIONS,
    FROZEN_NOTICE_LIMIT,
    Settings,
    VERIFY_CHECK_LIMIT_PER_HOUR,
    VERIFY_WARNING_LIMIT,
    get_settings,
    get_upstream_max_connections,
    get_upstream_proxy,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """P2-3：统一启动/关闭生命周期，替代已废弃的 @app.on_event。

    启动顺序与旧代码三个 startup 事件注册顺序完全一致：
    init_db() -> _RATE_LIMITER.reset() -> 创建上游客户端单例 -> 管理令牌告警
    -> 非 SERVER_NO_BROWSER=1 时延迟打开管理页（保留 threading.Timer 行为）。
    关闭时置空并 aclose 单例客户端，with TestClient(app) 时序等价。
    """
    global _UPSTREAM_CLIENT
    store.init_db()
    _RATE_LIMITER.reset()
    _UPSTREAM_CLIENT = build_upstream_client()
    if not get_admin_token():
        logger.warning(
            "SERVER_ADMIN_TOKEN 未配置，/admin/keys 接口将拒绝访问；"
            "请在 server.env 中设置 SERVER_ADMIN_TOKEN 后重启服务端"
        )
    if os.environ.get("SERVER_NO_BROWSER", "") != "1":

        def _open() -> None:
            try:
                webbrowser.open("http://127.0.0.1:29371/admin")
            except Exception as exc:  # 浏览器不可用也不应阻断服务端启动
                logger.warning("自动打开管理页面失败: %s", exc)

        threading.Timer(1.0, _open).start()
    try:
        yield
    finally:
        client = _UPSTREAM_CLIENT
        _UPSTREAM_CLIENT = None
        if client is not None:
            await client.aclose()


app = FastAPI(title="Writen Test Assist Server", version="1.0", lifespan=lifespan)


@app.middleware("http")
async def _block_admin_from_public_edge(request: Request, call_next):
    """纵深防御：经 Cloudflare 边缘转发的请求必带 Cf-Ray，禁止访问任何 /admin* 路径。"""
    path = request.url.path
    if (path == "/admin" or path.startswith("/admin/")) and "cf-ray" in request.headers:
        return JSONResponse(status_code=404, content={"detail": "not_found"})
    return await call_next(request)


# ---------------------------------------------------------------------------
# S2 / S3：请求体与幂等键输入边界（413 文案独立于 429）
# ---------------------------------------------------------------------------

_PAYLOAD_TOO_LARGE_MESSAGE = "请求内容过大，请稍后重试"
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")

# C6：管理端参数上限与 key_prefix 严格格式。
_ADMIN_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_ADMIN_LABEL_MAX_LENGTH = 64
_ADMIN_DAYS_MAX = 3650
_ADMIN_QUOTA_MAX = 10**7
_ADMIN_TOKEN_QUOTA_MAX = 10**12
_KEY_PREFIX_RE = re.compile(r"[0-9a-f]{8}")


class _PayloadTooLarge(Exception):
    """依赖/业务层触发的 413 信号，由统一异常处理器转成固定响应形状。"""


def _payload_too_large_response() -> JSONResponse:
    return JSONResponse(
        status_code=413,
        content={"detail": "payload_too_large", "message": _PAYLOAD_TOO_LARGE_MESSAGE},
    )


def _log_payload_too_large(source: str, **fields: object) -> None:
    """明确区分 payload_too_large 与 rate_limited，便于日志检索。"""
    details = " ".join(f"{k}={v}" for k, v in fields.items())
    logger.warning("payload_too_large source=%s %s", source, details)


@app.exception_handler(_PayloadTooLarge)
async def _handle_payload_too_large(request: Request, exc: _PayloadTooLarge):
    return _payload_too_large_response()


@app.exception_handler(RequestValidationError)
async def _handle_validation_error(request: Request, exc: RequestValidationError):
    """管理端参数类型非法也统一 400；其余路径保持 FastAPI 默认 422 语义。"""
    path = request.url.path
    if path == "/admin" or path.startswith("/admin/"):
        return JSONResponse(status_code=400, content={"detail": "invalid_params"})
    return await request_validation_exception_handler(request, exc)


class BodyLimitASGIMiddleware:
    """最外层纯 ASGI 中间件：在 FastAPI 解析 body 之前统一限制 /v1/analyze 请求体。

    不使用 BaseHTTPMiddleware，避免其自身缓冲 receive 导致大 body 先被读进内存；
    Content-Length 超限直接 413 且不读 body；未知长度/chunked 逐块累计，
    超限立即停止读取并返回 413；未超限通过 replay_receive 回放已读字节，
    使下游 FastAPI Body(...) 正常解析同一份字节。
    """

    def __init__(self, app, max_body_bytes: int | None = None):
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") != "/v1/analyze":
            await self.app(scope, receive, send)
            return

        limit = (
            self.max_body_bytes
            if self.max_body_bytes is not None
            else config.get_max_body_bytes()
        )
        headers = dict(scope.get("headers") or [])
        raw_length = headers.get(b"content-length")
        if raw_length is not None:
            try:
                length = int(raw_length.decode("latin-1"))
            except (ValueError, UnicodeDecodeError):
                length = None
            if length is not None and length > limit:
                _log_payload_too_large(
                    "content_length", content_length=length, limit=limit, path=scope.get("path")
                )
                await _payload_too_large_response()(scope, receive, send)
                return
            # 定长且合法：ASGI 服务端已按 Content-Length 成帧，直接透传，不读 body。
            if b"chunked" not in headers.get(b"transfer-encoding", b"").lower():
                await self.app(scope, receive, send)
                return

        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > limit:
                _log_payload_too_large(
                    "streamed_bytes", bytes=total, limit=limit, path=scope.get("path")
                )
                await _payload_too_large_response()(scope, receive, send)
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break

        body = b"".join(chunks)
        consumed = False

        async def replay_receive():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        await self.app(scope, replay_receive, send)


# ---------------------------------------------------------------------------
# C7：/admin* Host 白名单（剥离端口）+ 统一 Cache-Control: no-store
# ---------------------------------------------------------------------------

_ADMIN_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})


def _valid_port(text: str) -> bool:
    return bool(text) and text.isascii() and text.isdigit() and 1 <= int(text) <= 65535


def _parse_host_without_port(raw_host: str | None) -> str | None:
    """解析 Host 头并剥离端口；缺失或格式非法返回 None。

    兼容 127.0.0.1:29371 / localhost:29371 / [::1]:29371；不折叠大小写，
    自定义 hosts 名称与大小写变体均不放行。
    """
    if not raw_host:
        return None
    host = raw_host.strip()
    if not host or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in host):
        return None
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return None
        host_part = host[: end + 1]
        rest = host[end + 1 :]
        if rest and (not rest.startswith(":") or not _valid_port(rest[1:])):
            return None
        return host_part
    if host.count(":") > 1:
        return None
    if ":" in host:
        host_part, _, port_text = host.partition(":")
        if not _valid_port(port_text):
            return None
        host = host_part
    return host


class _AdminHostGuardASGIMiddleware:
    """纯 ASGI 中间件：/admin* 仅放行本机 Host，所有响应统一 no-store。

    非法 Host 返回 404 {"detail": "not_found"}，与公网 404 表现一致，
    不泄露管理页存在与任何密钥数据；与 Cf-Ray 404 和 BodyLimit 共存。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if not (path == "/admin" or path.startswith("/admin/")):
            await self.app(scope, receive, send)
            return

        raw_host = None
        for name, value in scope.get("headers") or ():
            if name.lower() == b"host":
                raw_host = value.decode("latin-1")
                break

        if _parse_host_without_port(raw_host) not in _ADMIN_ALLOWED_HOSTS:
            await JSONResponse(
                status_code=404,
                content={"detail": "not_found"},
                headers={"Cache-Control": "no-store"},
            )(scope, receive, send)
            return

        async def _send_no_store(message):
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != b"cache-control"
                ]
                headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send_no_store)


# ---------------------------------------------------------------------------
# 密钥冻结 / 静默守卫：冻结后提示 3 次「请联系管理员解冻」，之后不再响应该密钥
# 的任何请求（不发送任何 ASGI 响应事件，连接直接关闭）。
# ---------------------------------------------------------------------------

_VERIFY_KEY_MAX_BODY = 8 * 1024


def _header_license(scope) -> str:
    for name, value in scope.get("headers") or ():
        if name.lower() == b"x-license-key":
            return value.decode("latin-1")
    return ""


async def _extract_verify_key(scope, receive) -> tuple[str, object]:
    """仅对 /v1/auth/verify 缓冲最多 8 KiB 以提取 license_key，并回放 body。"""
    chunks: list[bytes] = []
    total = 0
    truncated = False
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunk = message.get("body", b"")
        total += len(chunk)
        if total > _VERIFY_KEY_MAX_BODY:
            truncated = True
            break
        chunks.append(chunk)
        if not message.get("more_body", False):
            break

    buffered = b"".join(chunks)
    consumed = False

    async def replay_receive():
        nonlocal consumed
        if not consumed:
            consumed = True
            return {"type": "http.request", "body": buffered, "more_body": truncated}
        if truncated:
            return await receive()
        return {"type": "http.disconnect"}

    if truncated:
        return "", replay_receive
    try:
        data = json.loads(buffered)
    except Exception:
        return "", replay_receive
    plain = data.get("license_key") if isinstance(data, dict) else ""
    return (plain if isinstance(plain, str) else ""), replay_receive


class _KeyFreezeASGIMiddleware:
    """纯 ASGI 中间件：所有携带冻结密钥的 /v1/* 请求统一计数、提示或静默。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/v1/"):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        plain = _header_license(scope)
        if not plain and path == "/v1/auth/verify":
            plain, receive = await _extract_verify_key(scope, receive)
        if not plain:
            await self.app(scope, receive, send)
            return

        key_hash = auth.hash_key(plain)
        if store.is_silenced(key_hash):
            return  # 不发任何响应事件：彻底不响应该密钥
        if store.is_frozen(key_hash):
            notices = store.bump_frozen_notice(key_hash)
            if notices > FROZEN_NOTICE_LIMIT:
                return  # 提示 3 次后静默
            content = (
                {"valid": False, "reason": auth.REASON_FROZEN, "message": auth.FROZEN_TEXT}
                if path == "/v1/auth/verify"
                else {"detail": auth.REASON_FROZEN}
            )
            await JSONResponse(status_code=401, content=content)(scope, receive, send)
            return
        await self.app(scope, receive, send)


# add_middleware 插到 user_middleware 首位；先注册冻结守卫，再注册 C7 守卫，
# 最后注册 BodyLimit，使 BodyLimitASGIMiddleware 保持最外层，其次 C7 守卫，
# 再其次冻结守卫，最后 Cf-Ray 404 守卫。
app.add_middleware(_KeyFreezeASGIMiddleware)
app.add_middleware(_AdminHostGuardASGIMiddleware)
app.add_middleware(BodyLimitASGIMiddleware)


def _validate_request_id(
    x_request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> None:
    """鉴权前统一校验 X-Request-Id；缺省/空值走旧客户端无 rid 分支。"""
    if x_request_id and _REQUEST_ID_RE.fullmatch(x_request_id) is None:
        raise HTTPException(status_code=400, detail="invalid_request_id")


def _validate_image_payload(body: dict[str, Any]) -> None:
    """三层图片校验：数量 ≤ 8、单张 data URL ≤ 2 MiB、总 base64 ≤ 7 MiB。"""
    max_images = config.get_max_image_count()
    max_data_url = config.get_max_data_url_bytes()
    max_base64 = config.get_max_base64_bytes()
    messages = body.get("messages")
    if not isinstance(messages, list):
        return
    image_count = 0
    total_base64 = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            url_obj = part.get("image_url")
            if isinstance(url_obj, dict):
                url = url_obj.get("url")
            elif isinstance(url_obj, str):
                url = url_obj
            else:
                continue
            if not isinstance(url, str):
                continue
            image_count += 1
            data_url_bytes = len(url.encode("utf-8"))
            if image_count > max_images or data_url_bytes > max_data_url:
                _log_payload_too_large(
                    "image_payload",
                    image_count=image_count,
                    data_url_bytes=data_url_bytes,
                    max_images=max_images,
                    max_data_url=max_data_url,
                )
                raise _PayloadTooLarge()
            b64 = url.split(",", 1)[1] if url.startswith("data:") and "," in url else url
            total_base64 += len(b64.encode("utf-8"))
            if total_base64 > max_base64:
                _log_payload_too_large(
                    "image_payload",
                    total_base64=total_base64,
                    max_base64=max_base64,
                )
                raise _PayloadTooLarge()

# FR-01：应用生命周期内复用的模块级上游客户端单例。
_UPSTREAM_CLIENT: httpx.AsyncClient | None = None

# FR-03：单进程内存限流器单例；阈值动态读取 server.config，测试可 reset/monkeypatch。
_RATE_LIMITER = rate_limit.RateLimiter()


def build_upstream_client() -> httpx.AsyncClient:
    """构造单例上游客户端：默认直连、显式连接池上限、不固化全局超时。"""
    proxy = get_upstream_proxy()
    max_connections = get_upstream_max_connections()
    kwargs: dict[str, Any] = {
        "trust_env": False,
        "limits": httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=DEFAULT_UPSTREAM_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_UPSTREAM_KEEPALIVE_EXPIRY,
        ),
    }
    if proxy:
        kwargs["proxy"] = proxy
    logger.info(
        "初始化上游客户端: proxy=%s, max_connections=%s",
        "explicit" if proxy else "direct",
        max_connections,
    )
    return httpx.AsyncClient(**kwargs)


class IssueKeyRequest(BaseModel):
    """管理端签发请求；数值范围由端点手动校验并返回 400。"""

    label: str
    days: int
    quota: int
    token_quota: int = 0


class DeleteKeyRequest(BaseModel):
    """管理端物理删除请求；key_prefix 为 8 位 key_hash 前缀。"""

    key_prefix: str


class KeyActionRequest(BaseModel):
    """管理端冻结/解冻请求；key_prefix 为 8 位 key_hash 前缀。"""

    key_prefix: str


class RenewKeyRequest(BaseModel):
    """管理端续费请求；为密钥增加次数与 Token 额度。"""

    key_prefix: str
    add_quota: int
    add_token_quota: int = 0


def _key_status(row: Any) -> str:
    """由密钥记录推导友好状态，优先级与 auth.verify_key 的拒绝顺序一致。"""
    if int(row["frozen"]) != 0:
        return "frozen"
    if int(row["revoked"]) != 0:
        return "revoked"
    expires = auth._parse_iso(row["expires_at"])
    if expires is None or expires <= datetime.now(timezone.utc):
        return "expired"
    if int(row["used"]) >= int(row["quota"]):
        return "quota_exhausted"
    token_quota = int(row["token_quota"])
    if token_quota > 0 and int(row["tokens_used"]) >= token_quota:
        return "token_quota_exhausted"
    return "active"


class VerifyRequest(BaseModel):
    license_key: str


def _license_from_header(x_license_key: str | None) -> str:
    """缺失 X-License-Key 时按契约返回 401 invalid_key。"""
    if not x_license_key:
        raise HTTPException(status_code=401, detail=auth.REASON_INVALID_KEY)
    return x_license_key


def _safe_info(value: object, settings: Settings, plain: str) -> str:
    """错误详情脱敏：替换掉上游密钥与 license key 明文，并限制长度。"""
    text = str(value)
    for secret in (settings.deepseek_api_key, plain):
        if secret:
            text = text.replace(secret, "***")
    return text[:2000]


def _extract_total_tokens(raw: str) -> int:
    """从 OpenAI 风格响应体提取 usage.total_tokens；缺失/异常按 0 处理。"""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return 0
    if not isinstance(payload, dict):
        return 0
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return 0
    try:
        return max(int(usage.get("total_tokens") or 0), 0)
    except (TypeError, ValueError):
        return 0


async def _charge_tokens(key_hash: str, raw: str) -> int:
    """记录本轮 token 消耗；解析或写入失败都不阻断答题，返回实际累加值。"""
    total = _extract_total_tokens(raw)
    if total <= 0:
        return 0
    try:
        return total if await asyncio.to_thread(store.add_tokens, key_hash, total) else 0
    except Exception:
        return 0


def _strip_markdown_fence(text: str) -> str | None:
    """剥离 ```json ... ``` 之类围栏；无围栏或剥离后为空返回 None。"""
    body = text.strip()
    if not body.startswith("```"):
        return None
    body = body[3:]
    if body[:4].lower() == "json":
        body = body[4:]
    body = body.strip()
    if body.endswith("```"):
        body = body[:-3]
    body = body.strip()
    return body or None


def _extract_business_payload(raw: str) -> dict | None:
    """从上游响应外壳或裸业务 JSON 中取出业务 JSON 对象。

    与客户端 ai_client.extract_message_content + parse_json_object 语义对齐：
    服务端转发的 raw 是上游 DeepSeek 的完整响应，业务 JSON 藏在
    choices[0].message.content 这个 JSON 字符串里（真机多扣费的根因就是
    过去只在顶层找 recognition/duplicate，找不到就兜底按完整题扣 2）。
    顶层无 choices 时按裸业务 JSON 原样返回，兼容直连与现有测试。
    任何解析失败返回 None，由调用方按"完整题"=2 兜底，不漏扣。
    """
    try:
        envelope = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(envelope, dict):
        return None

    choices = envelope.get("choices")
    if not isinstance(choices, list) or not choices:
        # 裸业务 JSON（直连/旧测试）：顶层即业务对象。
        return envelope

    try:
        first = choices[0]
        if not isinstance(first, dict):
            return None
        message = first.get("message")
        if not isinstance(message, dict):
            return None
        content = message.get("content")
        if isinstance(content, dict):
            return content
        if isinstance(content, list):
            # 对齐客户端多模态 content：拼接 type=text 的片段。
            parts: list[str] = []
            for part in content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict) and part.get("type") == "text":
                    parts.append(str(part.get("text") or ""))
            content = "".join(parts)
        if not isinstance(content, str):
            return None
        text = content.strip()
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            # 模型偶尔把业务 JSON 包在 markdown fence 里，剥壳后再试一次。
            unwrapped = _strip_markdown_fence(text)
            if unwrapped is None:
                return None
            try:
                payload = json.loads(unwrapped)
            except (TypeError, ValueError):
                return None
        return payload if isinstance(payload, dict) else None
    except (TypeError, ValueError, KeyError, IndexError):
        return None


def charge_units_for_response(raw: str) -> int:
    """由上游响应 JSON 判定本次调用应扣的配额单位数（纯函数，便于单测）。

    先用 _extract_business_payload 穿透 choices[0].message.content 外壳（也兼容
    裸业务 JSON），再按业务字段判定：recognition.is_complete 为不完整（bool
    False 或字符串 "false"）→ 1；否则 duplicate.is_duplicate 为重复（bool True
    或字符串 "true"）→ 1；其余（完整且非重复）→ 2。任何解析异常/字段缺失都按
    "完整题"=2 处理，保证不漏扣。force_answer 的响应由客户端把 is_complete
    强制为 true；每轮请求按判定独立扣费，不因属于同一道题或重试链而豁免。
    """
    try:
        payload = _extract_business_payload(raw)
        if not isinstance(payload, dict):
            return 2

        recognition = payload.get("recognition")
        if isinstance(recognition, dict):
            is_complete = recognition.get("is_complete")
            if is_complete is False or (
                isinstance(is_complete, str) and is_complete.strip().lower() == "false"
            ):
                return 1

        duplicate = payload.get("duplicate")
        if isinstance(duplicate, dict):
            is_duplicate = duplicate.get("is_duplicate")
            if is_duplicate is True or (
                isinstance(is_duplicate, str) and is_duplicate.strip().lower() == "true"
            ):
                return 1

        return 2
    except Exception:
        # 兜底不漏扣：任何解析异常/字段形态异常都按完整题处理。
        return 2


async def _consume_quota_units(key_hash: str, units: int) -> int:
    """按 units 逐次扣配额；单次失败不抛异常，返回实际扣成功的次数。"""
    charged = 0
    for _ in range(max(int(units), 0)):
        try:
            if await asyncio.to_thread(store.consume_quota, key_hash):
                charged += 1
        except Exception:
            # 单笔扣费失败不向外抛、不阻断答题，尽量继续扣剩余单位。
            continue
    return charged


async def _refund_and_log(
    key_hash: str,
    latency_ms: int,
    error_type: str,
    charged: bool = False,
    tokens: int = 0,
) -> None:
    """上游失败：退还本轮实际扣过的配额与 token，并记 fail 日志。"""
    if charged:
        await asyncio.to_thread(store.refund_quota, key_hash)
    if tokens > 0:
        # 独立退还函数，tokens_used 不会低于 0。
        await asyncio.to_thread(store.refund_tokens, key_hash, tokens)
    await asyncio.to_thread(
        store.log_usage,
        key_hash,
        status="fail",
        latency_ms=latency_ms,
        error_type=error_type,
    )


@app.get("/health")
def health() -> dict[str, str]:
    """1. 健康检查。"""
    return {"status": "ok", "version": "1.0"}


@app.post("/v1/auth/verify")
def verify(payload: VerifyRequest):
    """2. 校验限时密钥；每密钥每小时 10 次正常查询，第 11~13 次警告并冻结。

    查询本身不消耗额度；第 13 次（第 3 次警告）自动冻结密钥，
    后续请求由 _KeyFreezeASGIMiddleware 统一提示「请联系管理员解冻」3 次后静默。
    """
    plain = payload.license_key
    key_hash = auth.hash_key(plain)
    if store.find_by_hash(key_hash) is None:
        return JSONResponse(
            status_code=401, content={"valid": False, "reason": auth.REASON_INVALID_KEY}
        )
    state = store.record_verify_check(key_hash)
    count = int(state["check_count"])
    if count > VERIFY_CHECK_LIMIT_PER_HOUR:
        warnings = count - VERIFY_CHECK_LIMIT_PER_HOUR
        if warnings >= VERIFY_WARNING_LIMIT:
            store.freeze_by_hash(key_hash)
        return JSONResponse(
            status_code=429,
            content={
                "valid": False,
                "reason": auth.REASON_VERIFY_ABUSE_WARNING,
                "message": auth.VERIFY_ABUSE_WARNING_TEXT,
                "warnings": min(warnings, VERIFY_WARNING_LIMIT),
            },
        )
    ok, info, reason = auth.verify_key(plain)
    if not ok:
        return JSONResponse(
            status_code=401, content={"valid": False, "reason": reason}
        )
    return {"valid": True, **info}


@app.post("/v1/analyze")
async def analyze(
    _rid_guard: None = Depends(_validate_request_id),
    body: dict[str, Any] = Body(...),
    x_license_key: str | None = Header(default=None, alias="X-License-Key"),
    x_request_id: str | None = Header(default=None, alias="X-Request-Id"),
    x_retry_attempt: str | None = Header(default=None, alias="X-Retry-Attempt"),
):
    """3. 按响应判定差异化扣配额后原样转发；同 rid 至多 2 次上游 / 1 次扣费。"""
    started = time.perf_counter()
    _validate_image_payload(body)
    plain = _license_from_header(x_license_key)
    key_hash = auth.hash_key(plain)

    claimed_this_round = False
    owns_round = False  # 本轮首次：决定 token 是否累加、响应后是否扣配额
    retry_round = False  # 唯一一次带 X-Retry-Attempt:1 的打回重试，不扣费/不累加 token
    tokens_charged = 0
    units = 0
    charged_units = 0

    if x_request_id:
        # 原子占位：只有首次占位者进入扣费路径，其余并发/重放走幂等命中。
        claimed = await asyncio.to_thread(store.claim_request, key_hash, x_request_id)
        if not claimed:
            # 幂等命中：不校验配额/token、不扣费，但仍必须验身份（撤销/过期失效）。
            ok, _info, reason = await asyncio.to_thread(auth.verify_identity, plain)
            if not ok:
                raise HTTPException(status_code=401, detail=reason)
            settings = get_settings()
        else:
            # 本轮首次：转发前只校验身份与额度未耗尽，**不预扣配额**（判定要等
            # 响应回来才知道）。任何一步失败都必须释放占位，否则该 request_id
            # 会被永久占位，后续重放被当成已付费而白白转发。
            claimed_this_round = True
            ok, _info, reason = await asyncio.to_thread(auth.verify_key, plain)
            if not ok:
                await asyncio.to_thread(store.release_request, key_hash, x_request_id)
                raise HTTPException(status_code=401, detail=reason)
            try:
                settings = get_settings()
            except Exception:
                await asyncio.to_thread(store.release_request, key_hash, x_request_id)
                raise
            owns_round = True
    else:
        # 旧客户端无 request_id：完整校验（身份 + 额度未耗尽），不占位、不预扣。
        ok, _info, reason = await asyncio.to_thread(auth.verify_key, plain)
        if not ok:
            raise HTTPException(status_code=401, detail=reason)
        settings = get_settings()
        owns_round = True

    # FR-03：鉴权与 claim_request 占位之后、构造上游请求之前做限流判定；
    # 认证失败分支已在上方返回 401，不消耗限流计数。
    decision = await _RATE_LIMITER.acquire(key_hash)
    if not decision.allowed:
        # 429 不扣配额/token、不打上游、不写 success 流水；释放本轮占位避免残留。
        # 幂等命中不持有占位，无须 release（占位属于首次请求）。
        if claimed_this_round:
            await asyncio.to_thread(store.release_request, key_hash, x_request_id)
            claimed_this_round = False
        logger.info(
            "analyze rate_limited key_hash=%s reason=%s retry_after=%s",
            key_hash[:8],
            decision.reason,
            decision.retry_after,
        )
        return JSONResponse(
            status_code=429,
            content={
                "detail": "rate_limited",
                "reason": decision.reason,
                "message": "服务繁忙，请稍后再试",
            },
            headers={"Retry-After": str(decision.retry_after)},
        )

    try:
        # 幂等命中分流（均在限流通过后执行，429 契约不变）。
        if x_request_id and not owns_round:
            if x_retry_attempt == "1":
                retry_round = await asyncio.to_thread(
                    store.try_claim_retry, key_hash, x_request_id
                )
            if not retry_round:
                cached = await asyncio.to_thread(
                    store.get_request_response, key_hash, x_request_id
                )
                if cached:
                    await asyncio.to_thread(
                        store.log_usage,
                        key_hash,
                        status="idempotent_hit",
                        image_count=0,
                        latency_ms=int((time.perf_counter() - started) * 1000),
                    )
                    return {"ok": True, "raw": cached}
                # 首次仍在途或响应超 64 KB 未缓存：不打上游，客户端按 409 退避。
                return JSONResponse(
                    status_code=409,
                    content={"detail": "request_in_flight"},
                    headers={"Retry-After": "1"},
                )

        # 服务端强制覆盖模型：客户端传什么都不生效，上游只用服务端配置。
        # 浅拷贝避免原地修改请求对象；其余字段（messages/temperature/...）原样透传。
        outgoing = dict(body)
        outgoing["model"] = settings.deepseek_model
        logger.info("服务端强制覆盖请求模型为 %s", settings.deepseek_model)

        upstream_headers = {
            "Authorization": f"Bearer {settings.deepseek_api_key}",
            "Content-Type": "application/json",
        }

        async def _restore_or_release() -> None:
            """首次失败释放占位；打回重试失败回退 done，保留首次缓存与 attempts=2。"""
            if claimed_this_round:
                await asyncio.to_thread(store.release_request, key_hash, x_request_id)
            elif retry_round:
                await asyncio.to_thread(store.restore_retry_done, key_hash, x_request_id)

        try:
            response = await _UPSTREAM_CLIENT.post(
                settings.upstream_url(),
                headers=upstream_headers,
                json=outgoing,
                timeout=httpx.Timeout(settings.timeout),
            )
            raw = response.text
            # token 计费与扣费只属于本轮首次；打回重试不重复累加/扣费。
            if owns_round:
                tokens_charged = await _charge_tokens(key_hash, raw)
            response.raise_for_status()
        except httpx.TimeoutException:
            latency = int((time.perf_counter() - started) * 1000)
            # 转发前未扣配额，故 charged=False；token 退还逻辑保持现状。
            await _refund_and_log(key_hash, latency, "timeout", charged=False, tokens=tokens_charged)
            await _restore_or_release()
            raise HTTPException(status_code=504, detail="upstream_timeout")
        except httpx.HTTPStatusError as exc:
            latency = int((time.perf_counter() - started) * 1000)
            await _refund_and_log(key_hash, latency, "http_error", charged=False, tokens=tokens_charged)
            await _restore_or_release()
            return JSONResponse(
                status_code=502,
                content={
                    "detail": "upstream_error",
                    "info": _safe_info(exc, settings, plain),
                },
            )
        except httpx.RequestError as exc:
            latency = int((time.perf_counter() - started) * 1000)
            await _refund_and_log(key_hash, latency, "network", charged=False, tokens=tokens_charged)
            await _restore_or_release()
            return JSONResponse(
                status_code=502,
                content={
                    "detail": "upstream_error",
                    "info": _safe_info(exc, settings, plain),
                },
            )
        except Exception as exc:
            latency = int((time.perf_counter() - started) * 1000)
            await _refund_and_log(
                key_hash, latency, type(exc).__name__, charged=False, tokens=tokens_charged
            )
            await _restore_or_release()
            return JSONResponse(
                status_code=502,
                content={
                    "detail": "upstream_error",
                    "info": _safe_info(exc, settings, plain),
                },
            )

        # 先缓存响应，再按首次响应判定扣费一次、写 success 流水并返回 raw。
        # 打回重试只更新缓存 + 写 idempotent_retry 轻量审计，不扣费/不累加 token。
        if x_request_id:
            await asyncio.to_thread(store.save_request_response, key_hash, x_request_id, raw)

        if owns_round:
            units = charge_units_for_response(raw)
            charged_units = await _consume_quota_units(key_hash, units)

        latency_ms = int((time.perf_counter() - started) * 1000)
        if retry_round:
            await asyncio.to_thread(
                store.log_usage,
                key_hash,
                status="idempotent_retry",
                image_count=0,
                latency_ms=latency_ms,
            )
            return {"ok": True, "raw": raw}

        logger.info(
            "analyze 计费 key_hash=%s units=%s charged_units=%s",
            key_hash[:8],
            units,
            charged_units,
        )

        await asyncio.to_thread(
            store.log_usage,
            key_hash,
            status="success",
            latency_ms=latency_ms,
        )
        return {"ok": True, "raw": raw}
    finally:
        # 覆盖 504/502 异常分支与成功分支，保证并发槽必释放。
        _RATE_LIMITER.release(key_hash)


@app.get("/v1/quota")
def quota(
    x_license_key: str | None = Header(default=None, alias="X-License-Key"),
):
    """4. 查询配额。

    配额或 token 用尽都是合法的查询对象：只校验身份、不校验配额/token，
    仍返回完整信息（remaining/token_remaining=0），让客户端能读到用量与
    过期时间；/v1/analyze 与 /v1/auth/verify 继续使用严格校验。
    """
    plain = _license_from_header(x_license_key)
    ok, info, reason = auth.verify_identity(plain)
    if not ok:
        raise HTTPException(status_code=401, detail=reason)
    return {
        "quota": info["quota"],
        "used": info["used"],
        "remaining": info["remaining"],
        "expires_at": info["expires_at"],
        "token_quota": info["token_quota"],
        "tokens_used": info["tokens_used"],
        "token_remaining": info["token_remaining"],
    }


# ---------------------------------------------------------------------------
# 本地管理端：签发 / 监控（刻意不读取 get_settings，缺 DeepSeek key 也能打开）
# ---------------------------------------------------------------------------


def get_admin_token() -> str:
    """读取 SERVER_ADMIN_TOKEN；未配置或全空白时返回空串。"""
    return os.environ.get("SERVER_ADMIN_TOKEN", "").strip()


def _require_admin_token(
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> None:
    """管理数据端点统一鉴权；常量时间比较，任何日志/响应都不回显令牌。"""
    token = get_admin_token()
    if not token:
        raise HTTPException(status_code=401, detail="admin_auth_not_configured")
    if not x_admin_token or not hmac.compare_digest(
        x_admin_token.encode("utf-8"), token.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="invalid_admin_token")


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    """管理页面（静态 HTML，不含任何密钥数据）：免鉴权，数据端点单独鉴权。"""
    return FileResponse(Path(__file__).with_name("admin.html"))


@app.get("/admin/keys")
def admin_list_keys(_admin_guard: None = Depends(_require_admin_token)) -> dict[str, Any]:
    """列出历史密钥；仅返回 key_hash 前 8 位，绝不泄露完整 hash 或明文。"""
    keys: list[dict[str, Any]] = []
    for row in store.list_keys():
        quota = int(row["quota"])
        used = int(row["used"])
        token_quota = int(row["token_quota"])
        tokens_used = int(row["tokens_used"])
        abuse = store.get_abuse_state(row["key_hash"]) or {}
        keys.append(
            {
                "label": row["label"],
                "key_prefix": row["key_hash"][:8],
                "issued_at": row["issued_at"],
                "expires_at": row["expires_at"],
                "quota": quota,
                "used": used,
                "remaining": max(quota - used, 0),
                "revoked": bool(int(row["revoked"])),
                "frozen": bool(int(row["frozen"])),
                "token_quota": token_quota,
                "tokens_used": tokens_used,
                "token_remaining": max(token_quota - tokens_used, 0),
                "exhausted_at": row["exhausted_at"],
                "verify_checks": int(abuse.get("check_count", 0)),
                "frozen_notices": int(abuse.get("frozen_notices", 0)),
                "silenced": bool(int(abuse.get("silenced", 0))),
                "status": _key_status(row),
            }
        )
    return {"keys": keys}


@app.post("/admin/keys")
def admin_issue_key(
    payload: IssueKeyRequest,
    _admin_guard: None = Depends(_require_admin_token),
) -> dict[str, Any]:
    """签发新密钥；明文仅本次响应返回一次，数据库只保存 sha256 hash。

    C6：label 去除控制字符后须为 1..64 字符；days 1..3650；
    quota 1..10^7；token_quota 0..10^12；非法一律 400。
    """
    label = _ADMIN_CONTROL_CHARS_RE.sub("", payload.label)
    if (
        not 1 <= len(label) <= _ADMIN_LABEL_MAX_LENGTH
        or not 1 <= payload.days <= _ADMIN_DAYS_MAX
        or not 1 <= payload.quota <= _ADMIN_QUOTA_MAX
        or not 0 <= payload.token_quota <= _ADMIN_TOKEN_QUOTA_MAX
    ):
        raise HTTPException(
            status_code=400,
            detail="invalid_params: label=1..64, days=1..3650, "
            "quota=1..10000000, token_quota=0..1000000000000",
        )
    plain = auth.issue_key(label, payload.days, payload.quota, payload.token_quota)
    digest = auth.hash_key(plain)
    row = store.find_by_hash(digest)
    return {
        "license_key": plain,
        "expires_at": row["expires_at"] if row else "",
        "label": label,
        "quota": payload.quota,
        "token_quota": payload.token_quota,
        "key_prefix": digest[:8],
    }


@app.post("/admin/keys/delete")
def admin_delete_key(
    payload: DeleteKeyRequest,
    _admin_guard: None = Depends(_require_admin_token),
) -> dict[str, bool]:
    """按 key_prefix 精确物理删除一把密钥；仅接受严格 8 位小写十六进制。

    删除后该密钥立即 invalid_key 且不可恢复；绝不产生新的 revoked 记录。
    """
    if _KEY_PREFIX_RE.fullmatch(payload.key_prefix) is None:
        raise HTTPException(status_code=400, detail="invalid_key_prefix")
    if not store.delete_by_prefix(payload.key_prefix):
        raise HTTPException(status_code=404, detail="key not found")
    return {"ok": True}


@app.post("/admin/keys/renew")
def admin_renew_key(
    payload: RenewKeyRequest,
    _admin_guard: None = Depends(_require_admin_token),
) -> dict[str, Any]:
    """给指定密钥增加次数与 Token 额度；续费后不再用尽则恢复可用。

    add_quota 1..10^7，add_token_quota 0..10^12；
    续费后总额不超过 C6 上限（quota <= 10^7；原 token_quota > 0 时 <= 10^12）。
    """
    if _KEY_PREFIX_RE.fullmatch(payload.key_prefix) is None:
        raise HTTPException(status_code=400, detail="invalid_key_prefix")
    if (
        not 1 <= payload.add_quota <= _ADMIN_QUOTA_MAX
        or not 0 <= payload.add_token_quota <= _ADMIN_TOKEN_QUOTA_MAX
    ):
        raise HTTPException(
            status_code=400,
            detail="invalid_params: add_quota=1..10000000, add_token_quota=0..1000000000000",
        )
    row = store.find_by_prefix(payload.key_prefix)
    if row is None:
        raise HTTPException(status_code=404, detail="key not found")
    new_quota = int(row["quota"]) + payload.add_quota
    old_token_quota = int(row["token_quota"])
    new_token_quota = (
        old_token_quota + payload.add_token_quota if old_token_quota > 0 else 0
    )
    if new_quota > _ADMIN_QUOTA_MAX or new_token_quota > _ADMIN_TOKEN_QUOTA_MAX:
        raise HTTPException(status_code=400, detail="invalid_params: quota_limit_exceeded")
    if not store.renew_by_prefix(
        payload.key_prefix, payload.add_quota, payload.add_token_quota
    ):
        raise HTTPException(status_code=404, detail="key not found")
    updated = store.find_by_prefix(payload.key_prefix)
    return {
        "ok": True,
        "quota": int(updated["quota"]) if updated else new_quota,
        "token_quota": (
            int(updated["token_quota"]) if updated else new_token_quota
        ),
    }


@app.post("/admin/keys/freeze")
def admin_freeze_key(
    payload: KeyActionRequest,
    _admin_guard: None = Depends(_require_admin_token),
) -> dict[str, bool]:
    """管理员手动冻结指定密钥；冻结后按 3 次提示 + 静默口径拒绝该密钥请求。"""
    if _KEY_PREFIX_RE.fullmatch(payload.key_prefix) is None:
        raise HTTPException(status_code=400, detail="invalid_key_prefix")
    if not store.freeze_by_prefix(payload.key_prefix):
        raise HTTPException(status_code=404, detail="key not found")
    return {"ok": True}


@app.post("/admin/keys/unfreeze")
def admin_unfreeze_key(
    payload: KeyActionRequest,
    _admin_guard: None = Depends(_require_admin_token),
) -> dict[str, bool]:
    """管理员解冻：恢复密钥并清空查询计数、冻结提示与静默标记。"""
    if _KEY_PREFIX_RE.fullmatch(payload.key_prefix) is None:
        raise HTTPException(status_code=400, detail="invalid_key_prefix")
    if not store.unfreeze_by_prefix(payload.key_prefix):
        raise HTTPException(status_code=404, detail="key not found")
    return {"ok": True}
