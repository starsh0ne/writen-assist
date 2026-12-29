"""配置校验单测：capture_mode、C3 service_url、C4 first_wait_seconds。"""
from __future__ import annotations

import base64
import json
import math

import pytest

import app.config as config_mod
from app.config import AppConfig, validate_service_url


def test_capture_mode_defaults_to_auto():
    assert AppConfig().capture_mode == "auto"
    assert AppConfig.from_dict({}).capture_mode == "auto"


def test_capture_mode_from_dict_accepts_only_valid_values():
    assert AppConfig.from_dict({"capture_mode": "auto"}).capture_mode == "auto"
    assert AppConfig.from_dict({"capture_mode": "manual"}).capture_mode == "manual"

    for invalid in ("", "AUTO", "Manual", "bogus", None, 0, [], {}):
        assert AppConfig.from_dict({"capture_mode": invalid}).capture_mode == "auto"


def test_capture_mode_round_trips_via_to_dict():
    cfg = AppConfig(capture_mode="manual")
    assert cfg.to_dict()["capture_mode"] == "manual"
    assert AppConfig.from_dict(cfg.to_dict()).capture_mode == "manual"


# ---------- C3：共享 validate_service_url ----------

@pytest.mark.parametrize("url", [
    "https://api.wta-t01.loc.cc",
    "https://example.com:8443",
    "https://example.com/",
    "http://127.0.0.1:29371",
    "http://localhost",
    "http://[::1]:29371",
])
def test_validate_service_url_accepts_allowed(url):
    assert validate_service_url(url) is True


@pytest.mark.parametrize("url", [
    "http://192.168.1.10:29371",
    "http://example.com",
    "http://localhost.localdomain:29371",
    "ftp://example.com",
    "file:///etc/passwd",
    "https://user@host",
    "https://user:pwd@example.com",
    "https://host:99999",
    "https://host:0",
    "https://host:65536",
    "https://host:",
    "https://host:abc",
    "https://host/path?x=1",
    "https://host?x=1",
    "https://host#frag",
    "https://host?",
    "https://host#",
    "https://host/?",
    "https://host/#",
    "HTTPS://evil.example.com",
    "Https://evil.example.com",
    "Http://127.0.0.1:29371",
    "HTTP://LOCALHOST",
    "https://exa mple.com",
    "https://example.com\n",
    "https://example.com\t",
    "https://example.com\r\nX-Injected: 1",
    "https://例え.com",
    "https://example.com\x00",
    "https://example.com\x1f",
    'https://example.com"',
    "https://example.com'",
    "https://example.com\\",
    "https://example.com<>",
    "https://example.com`",
    "https://example.com|",
    "https://[::1]:0",
    "https://[::2]",
    "",
    None,
    123,
    b"https://example.com",
])
def test_validate_service_url_rejects_invalid(url):
    assert validate_service_url(url) is False


def test_from_dict_invalid_service_url_falls_back_and_warns(monkeypatch):
    """非法地址回落 DEFAULT_SERVICE_URL 并记 WARN；日志中不出现密钥明文。"""
    warns: list[tuple] = []

    class _SpyLogger:
        def warn(self, *args, **kwargs):
            warns.append((args, kwargs))

    monkeypatch.setattr(config_mod, "get_logger", lambda: _SpyLogger())
    cfg = AppConfig.from_dict({
        "service_url": "http://192.168.1.10:29371",
        "license_key_encrypted": "fb:SUPER-SECRET-SHOULD-NOT-LEAK",
    })
    assert cfg.service_url == config_mod.DEFAULT_SERVICE_URL
    assert len(warns) == 1
    assert warns[0][0][:3] == (
        "config", "AppConfig.from_dict", "service_url 非法，已回落默认服务地址"
    )
    assert "SUPER-SECRET" not in str(warns)


def test_from_dict_accepts_current_local_and_injected_https():
    assert AppConfig.from_dict({"service_url": "http://127.0.0.1:29371"}).service_url == (
        "http://127.0.0.1:29371"
    )
    assert AppConfig.from_dict({"service_url": "https://api.wta-t01.loc.cc"}).service_url == (
        "https://api.wta-t01.loc.cc"
    )
    assert AppConfig.from_dict({"service_url": ""}).service_url == config_mod.DEFAULT_SERVICE_URL


# ---------- C4：first_wait_seconds 区间 [1.0, 3600.0] ----------

@pytest.mark.parametrize("value", [0, -1, 0.5, 3601, float("nan"), float("inf"),
                                   float("-inf"), None, "bogus"])
def test_first_wait_invalid_falls_back_to_15(value):
    assert AppConfig.from_dict({"first_wait_seconds": value}).first_wait_seconds == 15.0


@pytest.mark.parametrize("value, expected", [(1.0, 1.0), (5.0, 5.0), (15.0, 15.0), (3600.0, 3600.0)])
def test_first_wait_valid_boundaries(value, expected):
    assert AppConfig.from_dict({"first_wait_seconds": value}).first_wait_seconds == expected
    assert math.isfinite(AppConfig.from_dict({"first_wait_seconds": value}).first_wait_seconds)


# ---------- P2-1：DPAPI 诊断与弱加密迁移 ----------

def test_get_advapi32_diagnostic_prints_exception_and_winerror(monkeypatch, capsys):
    """_get_advapi32 捕获异常时打印异常类型与 WinError，绝不输出密钥内容。"""
    class _FakeWinError(OSError):
        def __init__(self):
            super().__init__("symbol not found")
            self.winerror = 87

    class _BadWindll:
        @property
        def crypt32(self):
            raise _FakeWinError()

    monkeypatch.setattr(config_mod.os, "name", "nt")
    monkeypatch.setattr(config_mod.ctypes, "windll", _BadWindll(), raising=False)
    assert config_mod._get_advapi32() is None
    err = capsys.readouterr().err
    assert "crypt32" in err and "_FakeWinError" in err and "WinError=87" in err
    assert "sk-" not in err


@pytest.mark.skipif(config_mod.os.name != "nt", reason="仅 Windows 提供 DPAPI")
def test_get_advapi32_prefers_crypt32_and_dpapi_roundtrip():
    """DPAPI 从 crypt32 加载，往返探测与实际加解密均成功。"""
    assert config_mod._get_advapi32() is config_mod.ctypes.windll.crypt32
    assert config_mod._ADVAPI32 is config_mod.ctypes.windll.crypt32
    assert config_mod.is_dpapi_available() is True
    assert config_mod.DPAPI_AVAILABLE is True
    secret = "sk-crypt32-roundtrip-secret"
    stored = config_mod.encrypt_api_key(secret)
    assert stored.startswith("dp:")
    assert config_mod.decrypt_api_key(stored) == secret


def test_fallback_encryption_compatible_and_diagnostics_have_no_secret(capsys):
    """fb:/dp: 加解密兼容语义不变，诊断输出不含任何密钥内容。"""
    secret = "sk-diagnostic-secret-never-print"
    stored = config_mod.encrypt_api_key(secret)
    assert stored.startswith(("fb:", "dp:"))
    assert config_mod.decrypt_api_key(stored) == secret
    assert secret not in capsys.readouterr().err


def test_migrate_weak_encryption_noop_when_dpapi_unavailable(tmp_path, monkeypatch):
    """DPAPI 不可用时保持 fb: 降级，不声称已加密、不改写 config.json。"""
    monkeypatch.setattr(config_mod, "DPAPI_AVAILABLE", False)
    path = tmp_path / "config.json"
    stored = config_mod.encrypt_api_key("sk-keep-fallback")
    data = {"api_key_encrypted": stored, "service_url": "http://127.0.0.1:29371"}
    path.write_text(json.dumps(data), encoding="utf-8")
    assert config_mod.migrate_weak_encryption(path) == {"migrated": 0, "failed": 0}
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_migrate_weak_encryption_rewrites_fb_when_dpapi_available(tmp_path, monkeypatch):
    """DPAPI 可用时仅把 fb: 密文解密后重加密为 dp:，其余字段原样保留。"""
    monkeypatch.setattr(config_mod, "DPAPI_AVAILABLE", True)
    monkeypatch.setattr(config_mod, "_dpapi_encrypt",
                        lambda plain: b"DPAPI:" + plain.encode("utf-8"))
    monkeypatch.setattr(config_mod, "_dpapi_decrypt",
                        lambda blob: blob.decode("utf-8").removeprefix("DPAPI:"))
    path = tmp_path / "config.json"
    key, lic = "sk-migrate-me", "license-migrate-me"
    data = {
        "api_key_encrypted": "fb:" + base64.b64encode(
            config_mod._fallback_encrypt(key)
        ).decode("ascii"),
        "license_key_encrypted": "fb:" + base64.b64encode(
            config_mod._fallback_encrypt(lic)
        ).decode("ascii"),
        "service_url": "http://127.0.0.1:29371",
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    assert config_mod.migrate_weak_encryption(path) == {"migrated": 2, "failed": 0}
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["api_key_encrypted"].startswith("dp:")
    assert after["license_key_encrypted"].startswith("dp:")
    assert after["service_url"] == data["service_url"]
    assert config_mod.decrypt_api_key(after["api_key_encrypted"]) == key
    assert config_mod.decrypt_api_key(after["license_key_encrypted"]) == lic


def test_migrate_weak_encryption_keeps_original_on_dpapi_error(tmp_path, monkeypatch, capsys):
    """DPAPI 重加密失败时保留 fb: 原值并告警，不泄露密钥。"""
    monkeypatch.setattr(config_mod, "DPAPI_AVAILABLE", True)

    def _fail(plain):
        raise OSError("dpapi unavailable")

    monkeypatch.setattr(config_mod, "_dpapi_encrypt", _fail)
    path = tmp_path / "config.json"
    secret = "sk-fail-migrate-secret"
    stored = config_mod.encrypt_api_key(secret)
    path.write_text(json.dumps({"api_key_encrypted": stored}), encoding="utf-8")
    assert config_mod.migrate_weak_encryption(path) == {"migrated": 0, "failed": 1}
    assert json.loads(path.read_text(encoding="utf-8"))["api_key_encrypted"] == stored
    err = capsys.readouterr().err
    assert "WinError=" in err and secret not in err


@pytest.mark.skipif(config_mod.os.name != "nt" or not config_mod.DPAPI_AVAILABLE,
                    reason="仅 Windows DPAPI 可用时验证真实迁移")
def test_migrate_fb_to_dpapi_real_roundtrip_and_idempotent(tmp_path):
    """真实 DPAPI：fb: -> dp: 后解密值不变，重复调用幂等且不改写已为 dp: 的值。"""
    path = tmp_path / "config.json"
    key, lic = "sk-real-migration-key", "license-real-migration-key"
    data = {
        "api_key_encrypted": "fb:" + base64.b64encode(
            config_mod._fallback_encrypt(key)
        ).decode("ascii"),
        "license_key_encrypted": "fb:" + base64.b64encode(
            config_mod._fallback_encrypt(lic)
        ).decode("ascii"),
        "service_url": "http://127.0.0.1:29371",
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    before_plain = {k: config_mod.decrypt_api_key(v) for k, v in data.items()
                    if k.endswith("_encrypted")}
    assert config_mod.migrate_weak_encryption(path) == {"migrated": 2, "failed": 0}
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["api_key_encrypted"].startswith("dp:")
    assert after["license_key_encrypted"].startswith("dp:")
    assert after["service_url"] == data["service_url"]
    assert {k: config_mod.decrypt_api_key(after[k]) for k in before_plain} == before_plain
    assert config_mod.migrate_weak_encryption(path) == {"migrated": 0, "failed": 0}
    assert json.loads(path.read_text(encoding="utf-8")) == after


def test_dpapi_encrypt_failure_falls_back_to_fb_and_stays_compatible(monkeypatch, capsys):
    """DPAPI 加密失败时 encrypt_api_key 降级为 fb:，decrypt_api_key 仍可还原。"""
    monkeypatch.setattr(config_mod, "DPAPI_AVAILABLE", True)

    def _fail(plain):
        raise OSError("dpapi encrypt failed")

    monkeypatch.setattr(config_mod, "_dpapi_encrypt", _fail)
    secret = "sk-fallback-still-readable"
    stored = config_mod.encrypt_api_key(secret)
    assert stored.startswith("fb:")
    assert config_mod.decrypt_api_key(stored) == secret
    assert secret not in capsys.readouterr().err
