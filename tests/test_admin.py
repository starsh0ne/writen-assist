"""管理端测试：页面、令牌鉴权、签发/列表脱敏、参数校验、自动弹窗开关、删除/续费。"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid

import pytest
from fastapi.testclient import TestClient

from server import app as app_module
from server import auth, store

# 让整个 pytest 会话跳过自动弹浏览器：test_server.py 的 fixture 未设该变量，
# 若不设置，其 23 个用例的 startup 会各创建一个 Timer 并真的打开浏览器窗口。
os.environ.setdefault("SERVER_NO_BROWSER", "1")

ADMIN_TOKEN = "test-admin-token"
ADMIN_HEADERS = {"X-Admin-Token": ADMIN_TOKEN}


@pytest.fixture
def client(tmp_path, monkeypatch):
    """每个用例独立临时 DB；先关弹窗再进 TestClient context。"""
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    monkeypatch.setenv("SERVER_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app_module.app, base_url="http://127.0.0.1:29371") as c:
        yield c


def test_admin_page(client):
    resp = client.get("/admin")
    assert resp.status_code == 200
    assert "签发" in resp.text or "密钥" in resp.text


def test_admin_page_needs_no_token(client, monkeypatch):
    """GET /admin 仅返回静态 HTML，免鉴权（页面本身不含密钥数据）。"""
    monkeypatch.delenv("SERVER_ADMIN_TOKEN", raising=False)
    assert client.get("/admin").status_code == 200
    assert client.get("/admin", headers={"X-Admin-Token": "wrong"}).status_code == 200


def test_admin_html_uses_session_storage(client):
    """管理页提供令牌输入入口，令牌仅存 sessionStorage，禁止 localStorage。"""
    html = client.get("/admin").text
    assert 'id="adminToken"' in html
    assert "sessionStorage" in html
    assert "localStorage" not in html
    assert "X-Admin-Token" in html


def test_admin_data_endpoints_require_token(client):
    """所有 /admin/keys* 读写端点均校验 X-Admin-Token；错误响应不回显令牌。"""
    calls = [
        ("GET", "/admin/keys", None),
        ("POST", "/admin/keys", {"label": "t", "days": 7, "quota": 10, "token_quota": 0}),
        ("POST", "/admin/keys/delete", {"key_prefix": "00000000"}),
        ("POST", "/admin/keys/renew", {"key_prefix": "00000000", "add_quota": 1}),
    ]
    for method, url, payload in calls:
        for headers in ({}, {"X-Admin-Token": "wrong-token"}):
            resp = client.request(method, url, headers=headers, json=payload)
            assert resp.status_code == 401
            assert resp.json() == {"detail": "invalid_admin_token"}
            assert ADMIN_TOKEN not in resp.text


def test_admin_token_not_configured(tmp_path, monkeypatch, caplog):
    """SERVER_ADMIN_TOKEN 未配置时数据端点一律 401 admin_auth_not_configured，并打印告警。"""
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    monkeypatch.delenv("SERVER_ADMIN_TOKEN", raising=False)
    with caplog.at_level(logging.WARNING, logger="server.app"):
        with TestClient(app_module.app, base_url="http://127.0.0.1:29371") as c:
            assert c.get("/admin").status_code == 200
            assert c.get("/admin/keys", headers=ADMIN_HEADERS).json() == {
                "detail": "admin_auth_not_configured"
            }
            assert c.get("/admin/keys", headers=ADMIN_HEADERS).status_code == 401
            assert c.post(
                "/admin/keys",
                headers=ADMIN_HEADERS,
                json={"label": "t", "days": 7, "quota": 10, "token_quota": 0},
            ).status_code == 401
            assert c.post(
                "/admin/keys/delete",
                headers=ADMIN_HEADERS,
                json={"key_prefix": "00000000"},
            ).status_code == 401
            assert c.post(
                "/admin/keys/renew",
                headers=ADMIN_HEADERS,
                json={"key_prefix": "00000000", "add_quota": 1},
            ).status_code == 401
            assert ADMIN_TOKEN not in c.get("/admin/keys", headers=ADMIN_HEADERS).text
    assert "SERVER_ADMIN_TOKEN 未配置" in caplog.text
    assert ADMIN_TOKEN not in caplog.text


def test_issue_and_list(client):
    label = "admin-" + uuid.uuid4().hex[:8]
    resp = client.post(
        "/admin/keys",
        headers=ADMIN_HEADERS,
        json={"label": label, "days": 7, "quota": 100, "token_quota": 500},
    )
    assert resp.status_code == 200
    body = resp.json()
    plain = body["license_key"]
    assert plain.startswith("sk-")
    assert body["expires_at"]
    assert body["label"] == label
    assert body["quota"] == 100
    assert body["token_quota"] == 500
    assert len(body["key_prefix"]) == 8

    listed = client.get("/admin/keys", headers=ADMIN_HEADERS)
    assert listed.status_code == 200
    text = listed.text
    items = listed.json()["keys"]
    match = [k for k in items if k["label"] == label]
    assert len(match) == 1
    item = match[0]
    assert len(item["key_prefix"]) == 8
    assert item["key_prefix"] == body["key_prefix"]
    assert item["status"] == "active"
    assert item["remaining"] == 100
    assert item["token_remaining"] == 500
    assert item["revoked"] is False

    # 安全铁律：整个响应文本不出现完整明文，也不出现完整 64 位 hash。
    assert plain not in text
    assert not re.search(r"[0-9a-f]{64}", text)


def test_invalid_params(client):
    assert client.post(
        "/admin/keys",
        headers=ADMIN_HEADERS,
        json={"label": "bad-days", "days": 0, "quota": 10, "token_quota": 0},
    ).status_code == 400
    assert client.post(
        "/admin/keys",
        headers=ADMIN_HEADERS,
        json={"label": "bad-quota", "days": 7, "quota": 0, "token_quota": 0},
    ).status_code == 400
    assert client.post(
        "/admin/keys",
        headers=ADMIN_HEADERS,
        json={"label": "bad-token", "days": 7, "quota": 10, "token_quota": -1},
    ).status_code == 400


def test_no_browser_when_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("SERVER_NO_BROWSER", "1")
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    monkeypatch.setenv("SERVER_ADMIN_TOKEN", ADMIN_TOKEN)
    calls: list = []
    monkeypatch.setattr(
        app_module.webbrowser, "open", lambda *a, **k: calls.append((a, k))
    )
    with TestClient(app_module.app, base_url="http://127.0.0.1:29371"):
        pass
    assert calls == []


def test_delete_by_prefix(client):
    label = "delete-" + uuid.uuid4().hex[:8]
    issued = client.post(
        "/admin/keys",
        headers=ADMIN_HEADERS,
        json={"label": label, "days": 7, "quota": 10, "token_quota": 0},
    ).json()
    prefix = issued["key_prefix"]
    plain = issued["license_key"]

    resp = client.post("/admin/keys/delete", headers=ADMIN_HEADERS, json={"key_prefix": prefix})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}

    # 物理删除：列表不再含该前缀，身份与严格校验均返回 invalid_key
    items = client.get("/admin/keys", headers=ADMIN_HEADERS).json()["keys"]
    assert all(k["key_prefix"] != prefix for k in items)
    assert store.find_by_hash(auth.hash_key(plain)) is None
    assert auth.verify_key(plain) == (False, {}, auth.REASON_INVALID_KEY)
    assert auth.verify_identity(plain) == (False, {}, auth.REASON_INVALID_KEY)

    # 撤销接口已彻底移除 -> 404
    assert (
        client.post(
            "/admin/keys/revoke", headers=ADMIN_HEADERS, json={"key_prefix": prefix}
        ).status_code
        == 404
    )

    # 不存在的（且长度足够的）前缀 -> 404；过短前缀 -> 400
    assert (
        client.post(
            "/admin/keys/delete", headers=ADMIN_HEADERS, json={"key_prefix": "00000000"}
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/admin/keys/delete", headers=ADMIN_HEADERS, json={"key_prefix": "abc"}
        ).status_code
        == 400
    )


def test_admin_blocked_when_forwarded_by_public_edge(client):
    """纵深防御：经 Cloudflare 边缘（必带 Cf-Ray）的 /admin* 请求一律 404，即使带正确令牌。"""
    edge_headers = {**ADMIN_HEADERS, "Cf-Ray": "8f1a2b3c4d5e6f70-SIN"}
    assert client.get("/admin", headers={"Cf-Ray": "8f1a2b3c4d5e6f70-SIN"}).status_code == 404
    assert client.get("/admin/keys", headers=edge_headers).status_code == 404
    assert (
        client.post(
            "/admin/keys",
            headers=edge_headers,
            json={"label": "edge", "days": 7, "quota": 10, "token_quota": 0},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/admin/keys/delete", headers=edge_headers, json={"key_prefix": "00000000"}
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/admin/keys/renew",
            headers=edge_headers,
            json={"key_prefix": "00000000", "add_quota": 1},
        ).status_code
        == 404
    )
    # 本机回环访问不受影响，业务健康检查也不受 Cf-Ray 影响
    assert client.get("/admin", headers=ADMIN_HEADERS).status_code == 200
    assert client.get("/health", headers={"Cf-Ray": "8f1a2b3c4d5e6f70-SIN"}).status_code == 200


# ---------------------------------------------------------------------------
# C6：管理参数上限与 key_prefix 精确匹配
# ---------------------------------------------------------------------------


def test_issue_key_param_upper_and_lower_bounds(client):
    """C6：label 1..64（去控制字符）、days 1..3650、quota 1..10^7、token_quota 0..10^12。"""
    base = {"label": "bounds", "days": 7, "quota": 10, "token_quota": 0}
    invalid = [
        {**base, "label": ""},
        {**base, "label": "a" * 65},
        {**base, "label": "\x00\n\r\t"},
        {**base, "days": 0},
        {**base, "days": 3651},
        {**base, "quota": 0},
        {**base, "quota": 10**7 + 1},
        {**base, "token_quota": -1},
        {**base, "token_quota": 10**12 + 1},
        {**base, "days": "abc"},
    ]
    for payload in invalid:
        assert client.post("/admin/keys", headers=ADMIN_HEADERS, json=payload).status_code == 400

    # 控制字符被剥离，落库与返回的 label 均干净
    cleaned = client.post(
        "/admin/keys",
        headers=ADMIN_HEADERS,
        json={**base, "label": "a\x00b\n\tc\x7f"},
    )
    assert cleaned.status_code == 200
    assert cleaned.json()["label"] == "abc"
    assert store.find_by_hash(auth.hash_key(cleaned.json()["license_key"]))["label"] == "abc"

    for payload in (
        {**base, "label": "a" * 64, "days": 1, "quota": 1, "token_quota": 0},
        {**base, "label": "max", "days": 3650, "quota": 10**7, "token_quota": 10**12},
    ):
        resp = client.post("/admin/keys", headers=ADMIN_HEADERS, json=payload)
        assert resp.status_code == 200
        assert resp.json()["quota"] == payload["quota"]
        assert resp.json()["token_quota"] == payload["token_quota"]


def test_delete_key_prefix_strict_hex(client):
    """C6：key_prefix 必须严格 ^[0-9a-f]{8}$，大小写/长度/非 hex 均 400。"""
    for bad in ("ABCDEF12", "Abcdef12", "abcdef1", "abcdef123", "abcd_123", "abcd%123", "zzzzzzzz", ""):
        resp = client.post(
            "/admin/keys/delete", headers=ADMIN_HEADERS, json={"key_prefix": bad}
        )
        assert resp.status_code == 400, bad
        assert resp.json() == {"detail": "invalid_key_prefix"}
    assert (
        client.post(
            "/admin/keys/delete", headers=ADMIN_HEADERS, json={"key_prefix": "00000000"}
        ).status_code
        == 404
    )


def test_delete_by_prefix_exact_match_no_wildcard(client):
    """C6：delete_by_prefix 使用 substr 精确匹配，% / _ 等 SQL 通配不误删其它密钥。"""
    hashes = [
        "abcd1234" + "0" * 56,
        "abcd5678" + "1" * 56,
        "abce1234" + "2" * 56,
    ]
    for i, digest in enumerate(hashes):
        store.create_key(digest, f"exact-{i}", "2099-01-01T00:00:00+00:00", 10)

    assert store.delete_by_prefix("abcd%") is False
    assert store.delete_by_prefix("abcd_234") is False
    assert store.delete_by_prefix("%") is False
    assert all(store.find_by_hash(h) is not None for h in hashes)

    assert store.delete_by_prefix("abcd1234") is True
    assert store.find_by_hash(hashes[0]) is None
    assert store.find_by_hash(hashes[1]) is not None
    assert store.find_by_hash(hashes[2]) is not None


# ---------------------------------------------------------------------------
# C7：/admin* Host 白名单 + no-store
# ---------------------------------------------------------------------------

ALLOWED_HOSTS = (
    "127.0.0.1",
    "127.0.0.1:29371",
    "localhost",
    "localhost:29371",
    "[::1]",
    "[::1]:29371",
)
DENIED_HOSTS = (
    "evil.com",
    "evil.com:29371",
    "testserver",
    "custom.local:29371",
    "LOCALHOST",
    "Localhost:29371",
    "127.0.0.2",
    "127.0.0.1:abc",
    "[::1]:99999",
    "[::1]evil",
)


@pytest.mark.parametrize("host", ALLOWED_HOSTS)
def test_admin_host_whitelist_allows_loopback(client, host):
    """C7：带/不带端口的 IPv4、localhost、IPv6 回环 Host 放行，响应统一 no-store。"""
    resp = client.get("/admin", headers={"Host": host})
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert "签发" in resp.text or "密钥" in resp.text

    resp = client.get("/admin/keys", headers={**ADMIN_HEADERS, "Host": host})
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert "keys" in resp.json()

    # 401 与 404 响应同样携带 no-store
    unauth = client.get("/admin/keys", headers={"Host": host})
    assert unauth.status_code == 401
    assert unauth.headers["cache-control"] == "no-store"
    missing = client.get("/admin/no-such-page", headers={"Host": host})
    assert missing.status_code == 404
    assert missing.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("host", DENIED_HOSTS)
def test_admin_host_whitelist_rejects_non_loopback(client, host):
    """C7：公网/自定义 hosts/大小写变体/畸形 Host 一律 404，不泄露管理页与密钥数据。"""
    issued = client.post(
        "/admin/keys",
        headers=ADMIN_HEADERS,
        json={"label": "host-secret", "days": 7, "quota": 10, "token_quota": 0},
    )
    assert issued.status_code == 200
    plain = issued.json()["license_key"]

    for path, headers in (
        ("/admin", {"Host": host}),
        ("/admin/keys", {**ADMIN_HEADERS, "Host": host}),
        ("/admin/keys/delete", {**ADMIN_HEADERS, "Host": host}),
        ("/admin/keys/renew", {**ADMIN_HEADERS, "Host": host}),
        ("/admin/keys/freeze", {**ADMIN_HEADERS, "Host": host}),
        ("/admin/keys/unfreeze", {**ADMIN_HEADERS, "Host": host}),
        ("/admin/no-such-page", {"Host": host}),
    ):
        resp = client.get(path, headers=headers)
        assert resp.status_code == 404, (host, path)
        assert resp.json() == {"detail": "not_found"}
        assert resp.headers["cache-control"] == "no-store"
        assert "签发" not in resp.text
        assert "adminToken" not in resp.text
        assert plain not in resp.text


def test_admin_missing_host_header_rejected():
    """C7：缺失 Host 头直接 404；直调 ASGI 中间件验证不泄露下游密钥数据。"""
    events: list[dict] = []

    async def downstream(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"keys":["SECRET"]}'})

    guard = app_module._AdminHostGuardASGIMiddleware(downstream)

    async def _send(message):
        events.append(message)

    async def _run():
        await guard(
            {
                "type": "http",
                "path": "/admin/keys",
                "headers": [(b"x-admin-token", b"test-admin-token")],
            },
            lambda: None,
            _send,
        )

    asyncio.run(_run())
    assert events[0]["status"] == 404
    assert (b"cache-control", b"no-store") in events[0]["headers"]
    assert b"SECRET" not in b"".join(e.get("body", b"") for e in events)


def test_admin_middleware_order_and_cf_ray_no_store(client):
    """C7：BodyLimit 最外层、C7 守卫其次；Cf-Ray 404 也带 no-store，/health 不受影响。"""
    assert app_module.app.user_middleware[0].cls is app_module.BodyLimitASGIMiddleware
    assert app_module.app.user_middleware[1].cls is app_module._AdminHostGuardASGIMiddleware

    edge = client.get("/admin", headers={"Cf-Ray": "8f1a2b3c4d5e6f70-SIN"})
    assert edge.status_code == 404
    assert edge.headers["cache-control"] == "no-store"
    health = client.get("/health", headers={"Cf-Ray": "8f1a2b3c4d5e6f70-SIN"})
    assert health.status_code == 200
    assert "cache-control" not in health.headers
