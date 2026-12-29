"""限时密钥的签发与校验。

安全约定：明文只在 issue_key() 返回时短暂出现一次；数据库只保存 sha256 hash。
reason 字符串与 HTTP API 契约完全一致，不可随意改动。
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from . import store

REASON_INVALID_KEY = "invalid_key"
REASON_EXPIRED = "expired"
REASON_REVOKED = "revoked"
REASON_QUOTA_EXHAUSTED = "quota_exhausted"
REASON_TOKEN_QUOTA_EXHAUSTED = "token_quota_exhausted"
REASON_FROZEN = "frozen"
REASON_VERIFY_ABUSE_WARNING = "verify_abuse_warning"

FROZEN_TEXT = "请联系管理员解冻"
VERIFY_ABUSE_WARNING_TEXT = "请不要恶意查询，有封号风险"

# 简写别名，方便调用方引用
INVALID_KEY = REASON_INVALID_KEY
EXPIRED = REASON_EXPIRED
REVOKED = REASON_REVOKED
QUOTA_EXHAUSTED = REASON_QUOTA_EXHAUSTED
TOKEN_QUOTA_EXHAUSTED = REASON_TOKEN_QUOTA_EXHAUSTED


def hash_key(plain: str) -> str:
    """license key -> sha256 hex（唯一落库形式）。"""
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def issue_key(label: str, days: int, quota: int, token_quota: int = 0) -> str:
    """生成 sk- 开头的 24 随机字节（urlsafe base64，无 padding）密钥并返回明文。

    token_quota=0 表示不按 token 数限制，兼容旧密钥。
    """
    token = base64.urlsafe_b64encode(secrets.token_bytes(24)).decode("ascii").rstrip("=")
    plain = "sk-" + token
    expires_at = (datetime.now(timezone.utc) + timedelta(days=int(days))).isoformat()
    store.create_key(hash_key(plain), label, expires_at, int(quota), int(token_quota))
    return plain


def _parse_iso(value: str) -> datetime | None:
    """解析 ISO8601；无时区的旧数据按 UTC 处理。"""
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _token_info(row: Any) -> dict[str, int]:
    """从密钥记录提取 token 计费三字段；token_quota=0 时 remaining 为 0。"""
    token_quota = int(row["token_quota"])
    tokens_used = int(row["tokens_used"])
    return {
        "token_quota": token_quota,
        "tokens_used": tokens_used,
        "token_remaining": max(token_quota - tokens_used, 0),
    }


def verify_key(plain: str) -> tuple[bool, dict[str, Any], str]:
    """校验密钥。返回 (是否有效, 配额信息, reason)。

    有效时 info 含 expires_at / quota / used / remaining 及 token 三字段；
    无效时 info 为空 dict。调用次数与 token 任一超限都会拒绝。
    """
    if not plain:
        return False, {}, REASON_INVALID_KEY

    row = store.find_by_hash(hash_key(plain))
    if row is None:
        return False, {}, REASON_INVALID_KEY
    if int(row["revoked"]) != 0:
        return False, {}, REASON_REVOKED
    if int(row["frozen"]) != 0:
        return False, {}, REASON_FROZEN

    expires = _parse_iso(row["expires_at"])
    if expires is None or expires <= datetime.now(timezone.utc):
        return False, {}, REASON_EXPIRED

    quota = int(row["quota"])
    used = int(row["used"])
    if used >= quota:
        return False, {}, REASON_QUOTA_EXHAUSTED

    token_info = _token_info(row)
    if token_info["token_quota"] > 0 and token_info["tokens_used"] >= token_info["token_quota"]:
        return False, {}, REASON_TOKEN_QUOTA_EXHAUSTED

    return True, {
        "expires_at": row["expires_at"],
        "quota": quota,
        "used": used,
        "remaining": max(quota - used, 0),
        **token_info,
    }, ""


def verify_identity(plain: str) -> tuple[bool, dict[str, Any], str]:
    """只校验身份（存在 / 未撤销 / 未过期），不校验配额或 token 是否超限。

    /v1/quota 这类"查询授权状态"的端点用它：任一配额用尽仍视为身份有效，
    以便返回完整信息让客户端读到剩余量、过期时间并判断是否需要续期。
    错误形状与 verify_key 完全一致（不存在/撤销/过期分别返回对应 reason）；
    remaining 用 max(0, quota-used) 计算，绝不出现负数。明文不写入 info。
    """
    if not plain:
        return False, {}, REASON_INVALID_KEY

    row = store.find_by_hash(hash_key(plain))
    if row is None:
        return False, {}, REASON_INVALID_KEY
    if int(row["revoked"]) != 0:
        return False, {}, REASON_REVOKED
    if int(row["frozen"]) != 0:
        return False, {}, REASON_FROZEN

    expires = _parse_iso(row["expires_at"])
    if expires is None or expires <= datetime.now(timezone.utc):
        return False, {}, REASON_EXPIRED

    quota = int(row["quota"])
    used = int(row["used"])
    return True, {
        "expires_at": row["expires_at"],
        "quota": quota,
        "used": used,
        "remaining": max(quota - used, 0),
        **_token_info(row),
    }, ""
