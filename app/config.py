"""配置持久化与 API Key 加密（Windows DPAPI）。

安全约定：
- config.json 中只保存密文，前缀 dp: 表示 DPAPI 加密，fb: 表示降级弱加密；
- 任何日志、stdout、stderr 均不输出 API Key 明文；
- DPAPI 不可用时明显提示用户降级，但绝不静默改变数据含义。
"""

from __future__ import annotations

import base64
import ctypes
import json
import math
import os
import re
import sys
import tempfile
from ctypes import wintypes
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .logging_conf import get_logger
from .prompts import DEFAULT_SYSTEM_PROMPT
from .service_client import DEFAULT_SERVICE_URL

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"

_FALLBACK_XOR = 0x5A  # 仅用于 DPAPI 不可用时的可逆混淆，安全性弱，必须提示用户

# C3 服务地址白名单口径：仅 https:// 或本机明文 http://；禁止局域网明文 HTTP。
_LOCAL_HTTP_HOSTS = frozenset(("127.0.0.1", "localhost", "[::1]"))
_HOST_RE = re.compile(r"^(?:\[::1\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)$")
_PORT_RE = re.compile(r"^[0-9]{1,5}$")
_INVALID_URL_CHARS = frozenset('"\'\\`<>{}|^')
# C4 first_wait_seconds 合法区间
MIN_FIRST_WAIT_SECONDS = 1.0
MAX_FIRST_WAIT_SECONDS = 3600.0
DEFAULT_FIRST_WAIT_SECONDS = 15.0


def validate_service_url(url: object) -> bool:
    """共享校验：仅允许 https:// 与本机明文 http://（127.0.0.1/localhost/[::1]）。

    原始 scheme 必须小写（urlsplit 会归一化大小写，避免 HTTPS:// 绕过 UI 二次确认）；
    拒绝任何 ? / #（含空 query / 空 fragment，否则拼接 /v1/analyze 会落到 query/fragment）、
    userinfo、空白/控制字符、非 ASCII、引号/反斜杠/尖括号等非法字符，
    拒绝路径与多余斜杠（调用方直接拼接 /v1/analyze 与 /v1/auth/verify），
    端口须为 1–65535（省略端口合法）。
    """
    if not isinstance(url, str) or not url:
        return False
    if not url.isascii():
        return False
    if not (url.startswith("https://") or url.startswith("http://")):
        return False
    if "?" in url or "#" in url:
        return False
    # 允许单个结尾斜杠（与调用方 rstrip("/") 兼容），其余路径一律拒绝
    candidate = url[:-1] if url.endswith("/") else url
    if any(ord(ch) <= 32 or ord(ch) >= 127 or ch in _INVALID_URL_CHARS for ch in candidate):
        return False
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return False
    if parts.scheme not in ("https", "http"):
        return False
    if parts.path or parts.query or parts.fragment:
        return False
    netloc = parts.netloc
    if not netloc or "@" in netloc:  # 禁止 userinfo
        return False
    if netloc.startswith("["):
        end = netloc.find("]")
        if end < 0:
            return False
        host, rest = netloc[:end + 1], netloc[end + 1:]
    else:
        if "[" in netloc or "]" in netloc:
            return False
        if ":" in netloc:
            host, sep, port_part = netloc.partition(":")
            rest = sep + port_part
        else:
            host, rest = netloc, ""
    if not _HOST_RE.match(host):
        return False
    if rest:
        if not rest.startswith(":"):
            return False
        port_text = rest[1:]
        if not _PORT_RE.match(port_text):
            return False
        port = int(port_text)
        if not 1 <= port <= 65535:
            return False
    if parts.scheme == "http" and host not in _LOCAL_HTTP_HOSTS:
        return False
    return True


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _get_advapi32():
    """返回配置了正确签名的 crypt32（DPAPI 导出所在 DLL），非 Windows 或失败返回 None。

    DPAPI 的 CryptProtectData / CryptUnprotectData 实际导出于 crypt32.dll；
    保留 _get_advapi32 / _ADVAPI32 符号名以兼容既有调用与测试注入。
    P2-1：失败时把异常类型与 WinError 打到 stderr，绝不输出任何密钥内容。
    """
    if os.name != "nt":
        print("[配置安全诊断] 非 Windows 平台，DPAPI 不可用", file=sys.stderr)
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(_DATA_BLOB),
            wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
        ]
        crypt32.CryptProtectData.restype = wintypes.BOOL
        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(_DATA_BLOB), wintypes.LPVOID, wintypes.LPVOID,
            wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
        ]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        kernel32 = ctypes.windll.kernel32
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL
        return crypt32
    except Exception as exc:
        print(
            f"[配置安全诊断] crypt32 加载/签名配置失败：{type(exc).__name__}: {exc}；"
            f"WinError={getattr(exc, 'winerror', None)}",
            file=sys.stderr,
        )
        return None


_ADVAPI32 = _get_advapi32()


def _dpapi_encrypt(plain: str) -> bytes:
    if _ADVAPI32 is None:
        raise RuntimeError("DPAPI 不可用")
    raw = plain.encode("utf-8")
    buf = ctypes.create_string_buffer(raw)
    blob_in = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    blob_out = _DATA_BLOB()
    if not _ADVAPI32.CryptProtectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _dpapi_decrypt(encrypted: bytes) -> str:
    if _ADVAPI32 is None:
        raise RuntimeError("DPAPI 不可用")
    buf = ctypes.create_string_buffer(encrypted)
    blob_in = _DATA_BLOB(len(encrypted), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    blob_out = _DATA_BLOB()
    if not _ADVAPI32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData).decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def is_dpapi_available() -> bool:
    """通过一次加解密往返探测 DPAPI 是否可用；失败时打印异常类型与 WinError。"""
    if _ADVAPI32 is None:
        return False
    try:
        return _dpapi_decrypt(_dpapi_encrypt("probe")) == "probe"
    except Exception as exc:
        print(
            f"[配置安全诊断] DPAPI 往返探测失败：{type(exc).__name__}；"
            f"WinError={getattr(exc, 'winerror', None)}",
            file=sys.stderr,
        )
        return False


DPAPI_AVAILABLE = is_dpapi_available()

if not DPAPI_AVAILABLE:
    # 明确提示降级，不输出任何密钥内容
    print("[配置安全警告] Windows DPAPI 不可用，API Key 将使用弱加密存储，"
          "请勿在多用户共享环境中保存敏感密钥。", file=sys.stderr)


def _fallback_encrypt(plain: str) -> bytes:
    raw = plain.encode("utf-8")
    return bytes(b ^ _FALLBACK_XOR for b in raw)


def _fallback_decrypt(encrypted: bytes) -> str:
    return bytes(b ^ _FALLBACK_XOR for b in encrypted).decode("utf-8")


def encrypt_api_key(plain: str) -> str:
    """加密 API Key，返回可持久化字符串（不含明文）。"""
    if not plain:
        return ""
    try:
        if DPAPI_AVAILABLE:
            return "dp:" + base64.b64encode(_dpapi_encrypt(plain)).decode("ascii")
    except Exception as exc:
        print(f"[配置安全警告] DPAPI 加密失败，已降级为弱加密：{type(exc).__name__}",
              file=sys.stderr)
    return "fb:" + base64.b64encode(_fallback_encrypt(plain)).decode("ascii")


def decrypt_api_key(stored: str) -> str:
    """解密 API Key；兼容空值与损坏数据，失败时返回空字符串。"""
    if not stored:
        return ""
    try:
        if stored.startswith("dp:"):
            return _dpapi_decrypt(base64.b64decode(stored[3:].encode("ascii")))
        if stored.startswith("fb:"):
            return _fallback_decrypt(base64.b64decode(stored[3:].encode("ascii")))
        # 早期明文格式：按降级密文尽力解析，绝不回显
        return _fallback_decrypt(base64.b64decode(stored.encode("ascii")))
    except Exception as exc:
        print(f"[配置安全警告] API Key 解密失败，请重新填写：{type(exc).__name__}",
              file=sys.stderr)
        return ""


def migrate_weak_encryption(config_path: str | Path | None = None) -> dict[str, int]:
    """P2-1：DPAPI 可用时把 config.json 中的 fb: 密文用 DPAPI 重加密写回。

    仅当 DPAPI 可用且解密成功才写回；任一失败保留原值并告警，绝不输出密钥内容。
    DPAPI 不可用时返回全 0，保持 fb: 降级，不声称已加密。
    """
    result = {"migrated": 0, "failed": 0}
    if not DPAPI_AVAILABLE:
        return result
    path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    if not path.exists():
        return result
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("配置文件顶层必须是 JSON 对象")
    except Exception as exc:
        print(f"[配置安全警告] 读取配置失败，跳过 DPAPI 迁移：{type(exc).__name__}",
              file=sys.stderr)
        return result
    changed = False
    for field in ("api_key_encrypted", "license_key_encrypted"):
        stored = data.get(field)
        if not isinstance(stored, str) or not stored.startswith("fb:"):
            continue
        plain = decrypt_api_key(stored)
        if not plain:
            result["failed"] += 1
            print(f"[配置安全警告] {field} 弱加密密文解密失败，保留原值", file=sys.stderr)
            continue
        try:
            data[field] = "dp:" + base64.b64encode(_dpapi_encrypt(plain)).decode("ascii")
        except Exception as exc:
            result["failed"] += 1
            print(
                f"[配置安全警告] {field} DPAPI 重加密失败，保留原值：{type(exc).__name__}；"
                f"WinError={getattr(exc, 'winerror', None)}",
                file=sys.stderr,
            )
            continue
        result["migrated"] += 1
        changed = True
    if changed:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(data, ensure_ascii=False, indent=2)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".config-", suffix=".tmp", dir=str(path.parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(payload)
                os.replace(tmp_name, path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except Exception as exc:
            result["failed"] += result["migrated"]
            result["migrated"] = 0
            print(f"[配置安全警告] 迁移后配置写回失败，保留原配置：{type(exc).__name__}",
                  file=sys.stderr)
    return result


@dataclass
class AppConfig:
    """永久配置。timeout 固定 60 秒，仅展示用。"""

    api_key_encrypted: str = ""
    api_base_url: str = "https://api.deepseek.com"
    # 强制服务模式：service_url 默认为本地服务地址；授权密钥复用现有 DPAPI 加解密，不新建加密逻辑
    service_url: str = DEFAULT_SERVICE_URL
    license_key_encrypted: str = ""
    model: str = "deepseek-flash"
    timeout: int = 60
    first_wait_seconds: float = 15.0
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    max_screenshots_per_run: int = 500
    # 自定义截图区域（物理像素）；None = 保持原有全屏行为
    capture_region: dict[str, int] | None = None
    # 截图模式：auto=自动倒计时触发（默认）；manual=仅 Ctrl+Alt+K 手动触发
    capture_mode: str = "auto"

    @staticmethod
    def _valid_region(raw: Any) -> dict[str, int] | None:
        """校验并归一化 capture_region；非法值一律返回 None，绝不抛异常。"""
        if not isinstance(raw, dict):
            return None
        keys = ("left", "top", "width", "height")
        try:
            if not all(k in raw for k in keys):
                return None
            # bool 是 int 子类，但不应被当作合法坐标
            if any(isinstance(raw[k], bool) or not isinstance(raw[k], (int, float)) for k in keys):
                return None
            width, height = float(raw["width"]), float(raw["height"])
            if width <= 0 or height <= 0:
                return None
            return {k: int(raw[k]) for k in keys}
        except (TypeError, ValueError, OverflowError):
            return None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        # 截图模式只接受 "auto" / "manual"；空值、非法值一律回落默认自动模式
        raw_mode = data.get("capture_mode")
        capture_mode = raw_mode if raw_mode in ("auto", "manual") else "auto"
        # 老配置里 service_url='' 也必须强制走服务模式：空/空白回落到默认地址；
        # 非法地址回落默认并记录 WARN，绝不回显密钥
        service_url = str(data.get("service_url") or "").strip() or DEFAULT_SERVICE_URL
        if not validate_service_url(service_url):
            get_logger().warn(
                "config", "AppConfig.from_dict",
                "service_url 非法，已回落默认服务地址",
                extra={"field": "service_url"},
            )
            service_url = DEFAULT_SERVICE_URL
        # first_wait_seconds 限制 [1.0, 3600.0]，NaN/Inf/非法值一律回落 15.0
        try:
            first_wait = float(data.get("first_wait_seconds", DEFAULT_FIRST_WAIT_SECONDS))
        except (TypeError, ValueError, OverflowError):
            first_wait = DEFAULT_FIRST_WAIT_SECONDS
        if (not math.isfinite(first_wait)
                or not MIN_FIRST_WAIT_SECONDS <= first_wait <= MAX_FIRST_WAIT_SECONDS):
            first_wait = DEFAULT_FIRST_WAIT_SECONDS
        return cls(
            api_key_encrypted=str(data.get("api_key_encrypted", "") or ""),
            api_base_url=str(data.get("api_base_url") or "https://api.deepseek.com"),
            service_url=service_url,
            license_key_encrypted=str(data.get("license_key_encrypted", "") or ""),
            model=str(data.get("model") or "deepseek-flash"),
            timeout=60,  # 固定 60，不信任外部修改
            first_wait_seconds=first_wait,
            system_prompt=str(data.get("system_prompt") or DEFAULT_SYSTEM_PROMPT),
            max_screenshots_per_run=int(data.get("max_screenshots_per_run", 500) or 500),
            capture_region=cls._valid_region(data.get("capture_region")),
            capture_mode=capture_mode,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ConfigManager:
    """config.json 的读写管理；路径可注入以便测试。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else DEFAULT_CONFIG_PATH

    def load(self) -> AppConfig:
        try:
            if not self.path.exists():
                return AppConfig()
            with self.path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("配置文件顶层必须是 JSON 对象")
            return AppConfig.from_dict(data)
        except Exception as exc:
            print(f"[配置错误] 读取配置失败，已使用默认值：{type(exc).__name__}",
                  file=sys.stderr)
            return AppConfig()

    def save(self, config: AppConfig) -> None:
        """原子写入，避免中途崩溃产生半截 JSON。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(config.to_dict(), ensure_ascii=False, indent=2)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".config-", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def set_api_key(self, plain: str) -> None:
        """读取当前配置、加密密钥并保存；不输出明文。"""
        config = self.load()
        config.api_key_encrypted = encrypt_api_key(plain)
        self.save(config)

    def get_api_key(self) -> str:
        """在内存中返回明文，调用方不得打印或落日志。"""
        return decrypt_api_key(self.load().api_key_encrypted)

    def set_license_key(self, plain: str) -> None:
        """服务模式授权密钥：复用与 API Key 相同的 DPAPI 加密落盘。"""
        config = self.load()
        config.license_key_encrypted = encrypt_api_key(plain)
        self.save(config)

    def get_license_key(self) -> str:
        """在内存中返回授权密钥明文，调用方不得打印或落日志。"""
        return decrypt_api_key(self.load().license_key_encrypted)

    def migrate_weak_encryption(self) -> dict[str, int]:
        """对本配置路径执行一次 P2-1 弱加密迁移；不可用时保持 fb: 降级。"""
        return migrate_weak_encryption(self.path)
