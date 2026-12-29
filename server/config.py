"""服务端配置：全部来自环境变量，任何输出都不包含密钥明文。

环境变量：
    DEEPSEEK_API_KEY   必填，DeepSeek 上游密钥（只在内存中拼接请求头）
    DEEPSEEK_BASE_URL  默认 https://api.deepseek.com
    DEEPSEEK_MODEL     默认 deepseek-flash
    SERVER_DB_PATH     默认 <项目根>/data/server.db
    SERVER_TIMEOUT     默认 60.0（秒）
    SERVER_UPSTREAM_PROXY          可选，显式上游代理（如 http://host:port）；未设置时默认直连
    SERVER_UPSTREAM_MAX_CONNECTIONS 可选，上游连接池上限，默认 100
    SERVER_TENANT_MAX_CONCURRENCY  可选，每租户并发上限，默认 2
    SERVER_TENANT_RATE_PER_SEC     可选，每租户令牌补充速率，默认 1.0
    SERVER_TENANT_BURST            可选，每租户令牌桶容量，默认 2
    SERVER_GLOBAL_MAX_CONCURRENCY  可选，全局并发上限，默认 8
    SERVER_MAX_BODY_BYTES          可选，请求体总上限，默认 8 MiB
    SERVER_MAX_DATA_URL_BYTES      可选，单张 data URL 上限，默认 2 MiB
    SERVER_MAX_BASE64_BYTES        可选，图片总 base64 上限，默认 7 MiB
    SERVER_MAX_IMAGE_COUNT         可选，单请求图片数上限，默认 8
    SERVER_LOG_RETENTION_DAYS      可选，usage_logs/request_ledger 保留天数，默认 3，0 表示关闭
    SERVER_EXHAUSTED_KEY_RETENTION_DAYS 可选，额度用尽密钥保留天数，默认 30，非法/<=0 回落 30
    SERVER_CLEANUP_EVERY_N_WRITES  可选，写入计数达到该值触发后台清理，默认 100
    SERVER_CLEANUP_INTERVAL_MINUTES 可选，距上次清理超过该分钟数且有新写入时触发，默认 30
    SERVER_CLEANUP_STARTUP_GRACE    可选，启动全量清理宽限秒数，默认 0（即刻后台清理）
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

# <项目根>/data/server.db：server/ 的上一级即项目根
_DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "server.db"

# SQLite 并发策略（D-03：WAL + busy_timeout + _LOCK）与上游连接池默认值
DB_BUSY_TIMEOUT_MS = 30000
DEFAULT_UPSTREAM_MAX_CONNECTIONS = 100
DEFAULT_UPSTREAM_MAX_KEEPALIVE_CONNECTIONS = 20
DEFAULT_UPSTREAM_KEEPALIVE_EXPIRY = 30.0

# FR-03 限流建议初值（非已验证最优值）：每租户并发 2、约 1 req/s（突发 2）、全局并发 8
DEFAULT_TENANT_MAX_CONCURRENCY = 2
DEFAULT_TENANT_RATE_PER_SEC = 1.0
DEFAULT_TENANT_BURST = 2
DEFAULT_GLOBAL_MAX_CONCURRENCY = 8

# S2 请求体与图片边界默认值（实测单次正常 4 图请求约 2.2 MB，留约 3.5× 余量）
DEFAULT_MAX_BODY_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_DATA_URL_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_BASE64_BYTES = 7 * 1024 * 1024
DEFAULT_MAX_IMAGE_COUNT = 8

# S4 确定性清理默认值（保留期统一 3 天，0 表示关闭清理）
DEFAULT_LOG_RETENTION_DAYS = 3
DEFAULT_CLEANUP_EVERY_N_WRITES = 100
DEFAULT_CLEANUP_INTERVAL_MINUTES = 30
DEFAULT_CLEANUP_STARTUP_GRACE_SECONDS = 0.0

# 密钥生命周期：额度用尽后 30 天自动物理删除
DEFAULT_EXHAUSTED_KEY_RETENTION_DAYS = 30

# 授权查询（/v1/auth/verify）防滥用：每密钥每小时 10 次正常 + 3 次警告 → 冻结；
# 冻结后 3 次「请联系管理员解冻」→ 之后静默不响应该密钥的任何请求。
VERIFY_CHECK_WINDOW_SECONDS = 3600
VERIFY_CHECK_LIMIT_PER_HOUR = 10
VERIFY_WARNING_LIMIT = 3
FROZEN_NOTICE_LIMIT = 3


@dataclass(frozen=True)
class Settings:
    """一次读取的配置快照。api_key 用 repr=False 防止意外出现在日志/异常里。"""

    deepseek_api_key: str = field(repr=False)
    deepseek_base_url: str
    deepseek_model: str
    db_path: Path
    timeout: float

    def upstream_url(self) -> str:
        """返回 chat/completions 完整地址。"""
        return self.deepseek_base_url.rstrip("/") + "/chat/completions"


def get_db_path() -> Path:
    """只读取 DB 路径，不要求 DEEPSEEK_API_KEY，便于签发/测试独立使用。"""
    raw = os.environ.get("SERVER_DB_PATH", "").strip()
    return Path(raw) if raw else _DEFAULT_DB_PATH


def get_settings() -> Settings:
    """读取并校验配置；缺少 DEEPSEEK_API_KEY 时抛错，不打印任何密钥内容。"""
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("缺少必需环境变量 DEEPSEEK_API_KEY")

    base_url = os.environ.get("DEEPSEEK_BASE_URL", "").strip() or "https://api.deepseek.com"
    model = os.environ.get("DEEPSEEK_MODEL", "").strip() or "deepseek-flash"

    raw_timeout = os.environ.get("SERVER_TIMEOUT", "").strip()
    try:
        timeout = float(raw_timeout) if raw_timeout else 60.0
    except ValueError:
        timeout = 60.0
    if timeout <= 0:
        timeout = 60.0

    return Settings(
        deepseek_api_key=api_key,
        deepseek_base_url=base_url,
        deepseek_model=model,
        db_path=get_db_path(),
        timeout=timeout,
    )


def get_upstream_proxy() -> str | None:
    """显式上游代理；未设置返回 None（默认直连，忽略系统代理）。"""
    raw = os.environ.get("SERVER_UPSTREAM_PROXY", "").strip()
    if not raw:
        return None
    return raw if "://" in raw else f"http://{raw}"


def get_upstream_max_connections() -> int:
    """上游连接池上限；非法值回落默认值 100。"""
    raw = os.environ.get("SERVER_UPSTREAM_MAX_CONNECTIONS", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_UPSTREAM_MAX_CONNECTIONS
    except ValueError:
        value = DEFAULT_UPSTREAM_MAX_CONNECTIONS
    return value if value > 0 else DEFAULT_UPSTREAM_MAX_CONNECTIONS


def _positive_int_env(name: str, default: int) -> int:
    """读取正整数环境变量；空值、非法值或 <=0 均回落默认，不抛错。"""
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    return value if value > 0 else default


def _positive_float_env(name: str, default: float) -> float:
    """读取有限正浮点环境变量；空值、非法值、NaN/Inf 或 <=0 均回落默认，不抛错。"""
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = default
    return value if math.isfinite(value) and value > 0 else default


def get_tenant_max_concurrency() -> int:
    """每租户并发上限；默认 2，<=0 回落 2。"""
    return _positive_int_env("SERVER_TENANT_MAX_CONCURRENCY", DEFAULT_TENANT_MAX_CONCURRENCY)


def get_tenant_rate_per_sec() -> float:
    """每租户令牌补充速率（token/s）；默认 1.0，<=0 回落 1.0。"""
    return _positive_float_env("SERVER_TENANT_RATE_PER_SEC", DEFAULT_TENANT_RATE_PER_SEC)


def get_tenant_burst() -> int:
    """每租户令牌桶容量；默认 2，<=0 回落 2。"""
    return _positive_int_env("SERVER_TENANT_BURST", DEFAULT_TENANT_BURST)


def get_global_max_concurrency() -> int:
    """全局并发上限；默认 8，<=0 回落 8。"""
    return _positive_int_env("SERVER_GLOBAL_MAX_CONCURRENCY", DEFAULT_GLOBAL_MAX_CONCURRENCY)


def get_max_body_bytes() -> int:
    """请求体总字节上限；默认 8 MiB，非法值或 <=0 回落默认。"""
    return _positive_int_env("SERVER_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES)


def get_max_data_url_bytes() -> int:
    """单张 data URL 字节上限；默认 2 MiB，非法值或 <=0 回落默认。"""
    return _positive_int_env("SERVER_MAX_DATA_URL_BYTES", DEFAULT_MAX_DATA_URL_BYTES)


def get_max_base64_bytes() -> int:
    """图片总 base64 字节上限；默认 7 MiB，非法值或 <=0 回落默认。"""
    return _positive_int_env("SERVER_MAX_BASE64_BYTES", DEFAULT_MAX_BASE64_BYTES)


def get_max_image_count() -> int:
    """单请求图片数上限；默认 8，非法值或 <=0 回落默认。"""
    return _positive_int_env("SERVER_MAX_IMAGE_COUNT", DEFAULT_MAX_IMAGE_COUNT)


def get_log_retention_days() -> int:
    """服务端 usage_logs / request_ledger 统一保留天数；默认 3，0 表示关闭清理。"""
    raw = os.environ.get("SERVER_LOG_RETENTION_DAYS", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_LOG_RETENTION_DAYS
    except ValueError:
        value = DEFAULT_LOG_RETENTION_DAYS
    return value if value >= 0 else DEFAULT_LOG_RETENTION_DAYS


def get_exhausted_key_retention_days() -> int:
    """额度用尽密钥的保留天数；默认 30，非法值或 <=0 均回落 30。"""
    return _positive_int_env(
        "SERVER_EXHAUSTED_KEY_RETENTION_DAYS", DEFAULT_EXHAUSTED_KEY_RETENTION_DAYS
    )


def get_cleanup_every_n_writes() -> int:
    """每满 N 次写入触发一次后台清理；默认 100，非法值或 <=0 回落默认。"""
    return _positive_int_env("SERVER_CLEANUP_EVERY_N_WRITES", DEFAULT_CLEANUP_EVERY_N_WRITES)


def get_cleanup_interval_minutes() -> int:
    """距上次清理超过该分钟数且有新写入时触发后台清理；默认 30。"""
    return _positive_int_env("SERVER_CLEANUP_INTERVAL_MINUTES", DEFAULT_CLEANUP_INTERVAL_MINUTES)


def get_cleanup_startup_grace_seconds() -> float:
    """启动全量清理的后台宽限秒数；默认 0（即刻后台清理），非法或负值回落 0。"""
    raw = os.environ.get("SERVER_CLEANUP_STARTUP_GRACE", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_CLEANUP_STARTUP_GRACE_SECONDS
    except ValueError:
        value = DEFAULT_CLEANUP_STARTUP_GRACE_SECONDS
    return value if math.isfinite(value) and value >= 0 else DEFAULT_CLEANUP_STARTUP_GRACE_SECONDS
