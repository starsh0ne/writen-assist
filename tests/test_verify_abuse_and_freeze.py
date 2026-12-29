"""授权查询限频、自动冻结、静默拒绝、管理员解冻与测试按钮实时查额度回归。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest
from fastapi.testclient import TestClient
from PySide6.QtWidgets import QApplication

from app import service_client
from app.config import ConfigManager, encrypt_api_key
from app.ui import main_window as mw_module
from app.ui.main_window import MainWindow
from server import app as app_module
from server import auth, store

ADMIN_TOKEN = "freeze-test-admin-token"
ADMIN_HEADERS = {"X-Admin-Token": ADMIN_TOKEN}
TEST_LICENSE = "LIC-FREEZE-TEST-DO-NOT-ECHO-9911"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    monkeypatch.setenv("SERVER_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app_module.app, base_url="http://127.0.0.1:29371") as c:
        yield c


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _issue(client, quota=100):
    resp = client.post(
        "/admin/keys",
        headers=ADMIN_HEADERS,
        json={"label": "abuse-test", "days": 7, "quota": quota, "token_quota": 0},
    )
    assert resp.status_code == 200
    body = resp.json()
    return body["license_key"], body["key_prefix"]


def _asgi_call(app, path, headers, body=b"", method="POST"):
    """直接驱动 ASGI 应用，捕获是否发送了任何 HTTP 响应事件。"""
    events = []
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [(k.lower(), v) for k, v in headers],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 29371),
    }
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        events.append(message)

    asyncio.run(app(scope, receive, send))
    return events


def test_verify_returns_fresh_remaining_without_caching(client):
    """每次点击测试授权都实时读库，不缓存上一次查询的剩余额度。"""
    plain, _ = _issue(client, quota=100)
    assert client.post("/v1/auth/verify", json={"license_key": plain}).json()["remaining"] == 100
    assert store.consume_quota(auth.hash_key(plain))
    assert client.post("/v1/auth/verify", json={"license_key": plain}).json()["remaining"] == 99
    assert store.consume_quota(auth.hash_key(plain))
    assert client.post("/v1/auth/verify", json={"license_key": plain}).json()["remaining"] == 98


def test_verify_abuse_10_normal_3_warnings_then_freeze_3_notices_then_silence(client):
    """前 10 次正常；11~13 次警告并冻结；14~16 次冻结提示；17 次起静默无响应。"""
    plain, prefix = _issue(client, quota=100)
    key_hash = auth.hash_key(plain)
    for i in range(1, 11):
        resp = client.post("/v1/auth/verify", json={"license_key": plain})
        assert resp.status_code == 200, (i, resp.text)
        assert resp.json()["valid"] is True

    for i, expected_warnings in ((11, 1), (12, 2), (13, 3)):
        resp = client.post("/v1/auth/verify", json={"license_key": plain})
        assert resp.status_code == 429
        data = resp.json()
        assert data == {
            "valid": False,
            "reason": auth.REASON_VERIFY_ABUSE_WARNING,
            "message": auth.VERIFY_ABUSE_WARNING_TEXT,
            "warnings": expected_warnings,
        }
        assert store.is_frozen(key_hash) is (i == 13)

    listed = client.get("/admin/keys", headers=ADMIN_HEADERS).json()["keys"]
    item = next(k for k in listed if k["key_prefix"] == prefix)
    assert item["frozen"] is True and item["status"] == "frozen"

    for _ in range(3):
        resp = client.post("/v1/auth/verify", json={"license_key": plain})
        assert resp.status_code == 401
        assert resp.json() == {
            "valid": False,
            "reason": auth.REASON_FROZEN,
            "message": auth.FROZEN_TEXT,
        }
    assert store.is_silenced(key_hash) is False

    # 第 17 次：不发送任何响应事件，置静默标记
    events = _asgi_call(
        app_module.app, "/v1/auth/verify",
        [(b"content-type", b"application/json")],
        json.dumps({"license_key": plain}).encode("utf-8"),
    )
    assert events == []
    assert store.is_silenced(key_hash) is True

    # 静默后：授权查询、配额查询、答题接口全部无响应
    assert _asgi_call(
        app_module.app, "/v1/auth/verify",
        [(b"content-type", b"application/json")],
        json.dumps({"license_key": plain}).encode("utf-8"),
    ) == []
    assert _asgi_call(
        app_module.app, "/v1/quota", [(b"x-license-key", plain.encode())],
        method="GET",
    ) == []
    assert _asgi_call(
        app_module.app, "/v1/analyze",
        [(b"x-license-key", plain.encode()), (b"content-type", b"application/json")],
        json.dumps({"messages": []}).encode("utf-8"),
    ) == []


def test_frozen_key_rejects_analyze_and_quota_without_charging(client):
    """冻结密钥走 /v1/analyze 与 /v1/quota 也提示冻结，且不扣配额。"""
    plain, prefix = _issue(client, quota=100)
    key_hash = auth.hash_key(plain)
    assert client.post("/admin/keys/freeze", headers=ADMIN_HEADERS,
                       json={"key_prefix": prefix}).json() == {"ok": True}

    resp = client.post("/v1/auth/verify", json={"license_key": plain})
    assert resp.status_code == 401 and resp.json()["message"] == auth.FROZEN_TEXT
    resp = client.get("/v1/quota", headers={"X-License-Key": plain})
    assert resp.status_code == 401 and resp.json() == {"detail": auth.REASON_FROZEN}
    resp = client.post(
        "/v1/analyze",
        headers={"X-License-Key": plain, "X-Request-Id": "freeze-reject-rid"},
        json={"messages": []},
    )
    assert resp.status_code == 401 and resp.json() == {"detail": auth.REASON_FROZEN}
    row = store.find_by_hash(key_hash)
    assert int(row["used"]) == 0 and int(row["tokens_used"]) == 0

    # 上面已累计 3 次冻结提示，第 4 次起静默
    events = _asgi_call(
        app_module.app, "/v1/quota", [(b"x-license-key", plain.encode())],
        method="GET",
    )
    assert events == [] and store.is_silenced(key_hash) is True


def test_admin_unfreeze_resets_abuse_state_and_restores_access(client):
    """管理员解冻后计数清零，授权查询与额度使用恢复正常。"""
    plain, prefix = _issue(client, quota=100)
    key_hash = auth.hash_key(plain)
    for _ in range(13):
        client.post("/v1/auth/verify", json={"license_key": plain})
    assert store.is_frozen(key_hash)
    assert client.post("/admin/keys/unfreeze", headers=ADMIN_HEADERS,
                       json={"key_prefix": prefix}).json() == {"ok": True}
    assert store.get_abuse_state(key_hash) is None
    resp = client.post("/v1/auth/verify", json={"license_key": plain})
    assert resp.status_code == 200 and resp.json()["remaining"] == 100


def test_admin_freeze_endpoints_auth_and_prefix_validation(client):
    plain, prefix = _issue(client)
    for path in ("/admin/keys/freeze", "/admin/keys/unfreeze"):
        assert client.post(path, json={"key_prefix": prefix}).status_code == 401
        assert client.post(path, headers=ADMIN_HEADERS,
                           json={"key_prefix": "bad"}).status_code == 400
        assert client.post(path, headers=ADMIN_HEADERS,
                           json={"key_prefix": "deadbeef"}).status_code == 404
    assert client.post("/admin/keys/freeze", headers={**ADMIN_HEADERS, "Host": "evil.example.com"},
                       json={"key_prefix": prefix}).status_code == 404
    assert not store.is_frozen(auth.hash_key(plain))


def test_verify_window_resets_after_one_hour(tmp_path, monkeypatch):
    """小时窗口滚动：超过 1 小时重新计数，不永久封禁正常用户。"""
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    store.init_db()
    key_hash = "a" * 64
    store.create_key(key_hash, "window-test", (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), 100)
    t0 = datetime.now(timezone.utc)
    for i in range(1, 11):
        state = store.record_verify_check(key_hash, (t0 + timedelta(seconds=i)).isoformat())
    assert state["check_count"] == 10
    state = store.record_verify_check(key_hash, (t0 + timedelta(seconds=3601)).isoformat())
    assert state["check_count"] == 1
    assert state["hour_start"] == (t0 + timedelta(seconds=3601)).isoformat()


@pytest.mark.parametrize("status_code,body,expected", [
    (429, {"valid": False, "reason": "verify_abuse_warning", "message": auth.VERIFY_ABUSE_WARNING_TEXT},
     service_client.VERIFY_ABUSE_WARNING_TEXT),
    (401, {"valid": False, "reason": "frozen", "message": auth.FROZEN_TEXT},
     service_client.FROZEN_TEXT),
])
def test_client_verify_license_maps_warning_and_frozen_text(monkeypatch, status_code, body, expected):
    class _Response:
        def json(self):
            return body

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            resp = _Response()
            resp.status_code = status_code
            return resp

    monkeypatch.setattr(service_client.httpx, "AsyncClient", lambda *a, **k: _Client())
    ok, message = asyncio.run(service_client.verify_license("https://api.wta-t01.loc.cc", TEST_LICENSE))
    assert ok is False and message == expected


def test_client_reason_map_covers_frozen():
    assert service_client._reason_text("frozen") == "请联系管理员解冻"
    assert service_client._reason_text("verify_abuse_warning") == "请不要恶意查询，有封号风险"


def test_test_license_button_reuses_saved_url_without_modal_or_disk_write(tmp_path, monkeypatch, qapp):
    """已保存的公网 HTTPS 地址：反复点测试授权不再弹确认框、不写配置，每次都实时查。"""
    config_path = tmp_path / "config.json"
    manager = ConfigManager(config_path)
    cfg = manager.load()
    cfg.service_url = "https://api.wta-t01.loc.cc"
    cfg.license_key_encrypted = encrypt_api_key(TEST_LICENSE)
    manager.save(cfg)
    before = config_path.read_bytes()

    monkeypatch.setattr(mw_module, "ConfigManager", lambda: ConfigManager(config_path))
    confirm_calls = []
    monkeypatch.setattr(
        mw_module, "confirm_external_service_url",
        lambda url, parent=None: (confirm_calls.append(url), True)[1],
    )

    verify_calls = []
    results = iter([(True, "授权验证成功，剩余额度 1000"), (True, "授权验证成功，剩余额度 993")])

    class _Signal:
        def connect(self, fn, conn):
            self.fn = fn

    class _SyncThread:
        def __init__(self, service_url, license_key, check_health=False, parent=None):
            self.service_url = service_url
            self.license_key = license_key
            self.check_health = check_health
            self.resultReady = _Signal()
            self.finished = _Signal()

        def deleteLater(self):
            pass

        def isRunning(self):
            return False

        def start(self):
            verify_calls.append((self.service_url, self.license_key))
            ok, message = next(results)
            self.resultReady.fn(ok, message)

    monkeypatch.setattr(mw_module, "_TestLicenseThread", _SyncThread)
    window = MainWindow()
    window.test_license_button.click()
    assert window.test_result_label.text() == "授权有效：授权验证成功，剩余额度 1000"
    window.test_license_button.click()
    assert window.test_result_label.text() == "授权有效：授权验证成功，剩余额度 993"
    assert len(verify_calls) == 2
    assert all(u == "https://api.wta-t01.loc.cc" and k == TEST_LICENSE for u, k in verify_calls)
    assert confirm_calls == []
    assert config_path.read_bytes() == before


def test_test_license_button_still_confirms_new_external_url(tmp_path, monkeypatch, qapp):
    """C3 保留：界面新填入且与已保存不同的外部 HTTPS 地址仍需确认，拒绝则不发请求。"""
    config_path = tmp_path / "config.json"
    manager = ConfigManager(config_path)
    cfg = manager.load()
    cfg.service_url = "http://127.0.0.1:29371"
    cfg.license_key_encrypted = encrypt_api_key(TEST_LICENSE)
    manager.save(cfg)
    monkeypatch.setattr(mw_module, "ConfigManager", lambda: ConfigManager(config_path))
    confirm_calls = []
    monkeypatch.setattr(
        mw_module, "confirm_external_service_url",
        lambda url, parent=None: (confirm_calls.append(url), False)[1],
    )
    started = []

    class _NoStartThread:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            started.append(True)

    monkeypatch.setattr(mw_module, "_TestLicenseThread", _NoStartThread)
    window = MainWindow()
    window.service_url_edit.setText("https://new-unconfirmed.example.com")
    window._on_test_license()
    assert confirm_calls == ["https://new-unconfirmed.example.com"]
    assert started == []
    assert "未确认" in window.statusBar().currentMessage()
