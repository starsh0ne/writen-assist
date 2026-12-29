"""真机反馈 4 项修复的定向回归测试（F1 安装证书门禁 / F2 职责分离 / F3 防误触 / F4 仅键盘输入）。"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QCloseEvent, QKeyEvent, QWheelEvent
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QMessageBox

from app import service_client
from app.config import ConfigManager, encrypt_api_key
from app.ui import main_window as mw_module
from app.ui.main_window import MainWindow
from deploy import build_release

TEST_LICENSE = "LIC-SECRET-DO-NOT-ECHO-123456"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _make_window(tmp_path: Path, monkeypatch) -> MainWindow:
    config_path = tmp_path / "config.json"
    manager = ConfigManager(config_path)
    cfg = manager.load()
    cfg.service_url = "http://127.0.0.1:29371"
    cfg.api_key_encrypted = ""
    cfg.license_key_encrypted = encrypt_api_key(TEST_LICENSE)
    manager.save(cfg)
    monkeypatch.setattr(mw_module, "ConfigManager", lambda: ConfigManager(config_path))
    monkeypatch.setattr(mw_module, "confirm_external_service_url", lambda url, parent=None: True)
    return MainWindow()


class _FakeResponse:
    def __init__(self, status_code: int = 200):
        self.status_code = status_code


class _HealthClient:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.exc is not None:
            raise self.exc
        return self.response


def _patch_health_client(monkeypatch, client):
    client.init_kwargs = {}
    monkeypatch.setattr(
        service_client.httpx, "AsyncClient",
        lambda **kwargs: (client.init_kwargs.update(kwargs), client)[1],
    )
    return client


class _FakeTray:
    def __init__(self):
        self.messages: list[tuple] = []

    def showMessage(self, title, text, icon, msecs):
        self.messages.append((title, text, icon, msecs))


class _FakeSignal:
    def __init__(self):
        self.slots: list = []

    def connect(self, slot, *args):
        self.slots.append(slot)

    def emit(self, *args):
        for slot in self.slots:
            slot(*args)


class _SyncTestThread:
    """按 check_health 分流的同步线程桩；记录构造参数，便于断言职责分离。"""

    created: list[dict] = []

    def __init__(self, service_url, license_key, check_health=False, parent=None):
        self.service_url = service_url
        self.license_key = license_key
        self.check_health = check_health
        self.resultReady = _FakeSignal()
        self.finished = _FakeSignal()
        _SyncTestThread.created.append({
            "service_url": service_url,
            "license_key": license_key,
            "check_health": check_health,
            "parent": parent,
        })

    def deleteLater(self):
        pass

    def start(self):
        if self.check_health:
            ok, message = asyncio.run(service_client.check_service_health(self.service_url))
        else:
            ok, message = asyncio.run(service_client.verify_license(
                self.service_url, self.license_key
            ))
        self.resultReady.emit(ok, message)

    def isRunning(self):
        return False


# ---------- F1：安装包证书与构建门禁 ----------

def test_installer_excludes_keep_cacert_and_ascii_crlf():
    raw = (ROOT / "deploy" / "installer.iss").read_bytes()
    assert raw.isascii(), "installer.iss must stay pure ASCII"
    assert raw.count(b"\r\n") == raw.count(b"\n") > 0, "installer.iss must use CRLF"
    line = next(
        l for l in raw.decode("ascii").splitlines() if l.lstrip().startswith("Source:")
    )
    excludes = line.split('Excludes: "', 1)[1].split('"', 1)[0]
    patterns = [p.strip() for p in excludes.split(",")]
    assert "*.pem" not in patterns and "cacert.pem" not in patterns
    assert patterns == [
        "server.env", "config.json", "*.db", "*.log", "*.pyc", "*.pfx",
        "*.key", r"data\*", r"logs\*", r"tests\*", r"__pycache__\*",
    ]
    # 白名单逻辑不变：certifi 的公共 CA 证书不得被 staging 过滤
    assert build_release.block_reason(Path("_internal") / "certifi" / "cacert.pem") is None


@pytest.mark.parametrize("bad_pattern", ["*.pem", "cacert.pem"])
def test_build_gate_rejects_pem_in_installer_excludes(tmp_path, monkeypatch, bad_pattern):
    iss = tmp_path / "installer.iss"
    iss.write_text(
        '[Files]\nSource: "{#AppSource}\\*"; DestDir: "{app}"; '
        f'Excludes: "server.env,{bad_pattern},*.key"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(build_release, "INSTALLER_ISS", iss)
    with pytest.raises(build_release.BuildError, match="Excludes"):
        build_release.check_installer_excludes()


def test_build_gate_requires_nonempty_certifi_bundle(tmp_path):
    bundle = tmp_path / "_internal" / "certifi" / "cacert.pem"
    with pytest.raises(build_release.BuildError, match="missing"):
        build_release.check_certifi_bundle(tmp_path)
    bundle.parent.mkdir(parents=True)
    bundle.write_bytes(b"")
    with pytest.raises(build_release.BuildError, match="empty"):
        build_release.check_certifi_bundle(tmp_path)
    bundle.write_bytes(b"-----BEGIN CERTIFICATE-----\n")
    build_release.check_certifi_bundle(tmp_path)


def test_check_command_exposes_installer_gate(tmp_path, monkeypatch, capsys):
    assert build_release.main(["--check", "--service-url", "https://example.yourdomain.com"]) == 0
    assert "installer Excludes keep certifi/cacert.pem" in capsys.readouterr().out
    iss = tmp_path / "installer.iss"
    iss.write_text(
        '[Files]\nSource: "{#AppSource}\\*"; Excludes: "*.pem"\n', encoding="utf-8"
    )
    monkeypatch.setattr(build_release, "INSTALLER_ISS", iss)
    assert build_release.main(["--check", "--service-url", "https://example.yourdomain.com"]) == 1
    assert "*.pem" in capsys.readouterr().err


# ---------- F2：check_service_health ----------

def test_check_service_health_gets_health_without_secret(monkeypatch):
    client = _patch_health_client(monkeypatch, _HealthClient(_FakeResponse(200)))
    assert asyncio.run(service_client.check_service_health("https://svc.local/")) == (
        True, "服务连接正常"
    )
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["url"] == "https://svc.local/health"
    assert "headers" not in call
    assert "json" not in call
    assert "params" not in call
    assert client.init_kwargs["timeout"] == httpx.Timeout(service_client._VERIFY_TIMEOUT)


@pytest.mark.parametrize("status,expected", [
    (429, service_client.RATE_LIMIT_TEXT),
    (500, service_client.SERVER_BUSY_TEXT),
    (503, service_client.SERVER_BUSY_TEXT),
    (404, "服务不可用（HTTP 404）"),
    (401, "服务不可用（HTTP 401）"),
])
def test_check_service_health_status_mapping(monkeypatch, status, expected):
    client = _patch_health_client(monkeypatch, _HealthClient(_FakeResponse(status)))
    assert asyncio.run(service_client.check_service_health("https://svc.local")) == (
        False, expected
    )
    assert len(client.calls) == 1
    assert TEST_LICENSE not in expected


@pytest.mark.parametrize("exc,expected", [
    (httpx.TimeoutException("timed out"), service_client.SERVER_BUSY_TEXT),
    (httpx.ConnectError("connect failed"), service_client.SERVICE_UNREACHABLE_TEXT),
])
def test_check_service_health_network_failures(monkeypatch, exc, expected):
    _patch_health_client(monkeypatch, _HealthClient(exc=exc))
    assert asyncio.run(service_client.check_service_health("https://svc.local")) == (
        False, expected
    )


@pytest.mark.parametrize("invalid", ["http://192.168.1.10:29371", "not-a-url", "https://host?x=1"])
def test_check_service_health_invalid_url_sends_nothing(monkeypatch, invalid):
    client = _patch_health_client(monkeypatch, _HealthClient(_FakeResponse(200)))
    assert asyncio.run(service_client.check_service_health(invalid)) == (
        False, "服务地址无效"
    )
    assert client.calls == []


# ---------- F2：UI 职责分离与明确反馈 ----------

def test_test_connection_button_is_health_check_tooltip(tmp_path, monkeypatch, qapp):
    window = _make_window(tmp_path, monkeypatch)
    assert window.test_button.text() == "测试服务连接"
    assert "检查服务端是否在线" in window.test_button.toolTip()
    assert "不发送密钥" in window.test_button.toolTip()


def test_test_connection_and_license_separate_feedback(tmp_path, monkeypatch, qapp):
    window = _make_window(tmp_path, monkeypatch)
    _SyncTestThread.created.clear()

    health_calls: list[str] = []
    verify_calls: list[tuple[str, str]] = []

    async def fake_health(service_url):
        health_calls.append(service_url)
        return True, "服务连接正常"

    async def fake_verify(service_url, license_key):
        verify_calls.append((service_url, license_key))
        return True, "授权验证成功"

    monkeypatch.setattr(mw_module.service_client, "check_service_health", fake_health)
    monkeypatch.setattr(mw_module.service_client, "verify_license", fake_verify)
    monkeypatch.setattr(mw_module, "_TestLicenseThread", _SyncTestThread)
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(
            mw_module.QMessageBox, name,
            staticmethod(lambda *a, _n=name, **k: (_ for _ in ()).throw(
                AssertionError(f"测试按钮不得弹模态框：{_n}")
            )),
        )
    tray = _FakeTray()
    window.tray_icon = tray

    window.test_button.click()
    assert len(health_calls) == 1
    assert verify_calls == []
    assert _SyncTestThread.created[-1]["check_health"] is True
    assert _SyncTestThread.created[-1]["license_key"] == ""
    assert window.test_button.text() == "测试服务连接"
    assert window.statusBar().currentMessage() == "服务连接正常"
    assert tray.messages[-1][0] == "服务连接"
    assert tray.messages[-1][1] == window.statusBar().currentMessage()

    window.test_license_button.click()
    assert len(health_calls) == 1
    assert len(verify_calls) == 1
    assert verify_calls[0][1] == TEST_LICENSE
    assert _SyncTestThread.created[-1]["check_health"] is False
    assert window.test_license_button.text() == "测试授权"
    assert window.statusBar().currentMessage() == "授权有效：授权验证成功"
    assert tray.messages[-1][0] == "授权验证"
    assert tray.messages[-1][1] == window.statusBar().currentMessage()
    assert all(TEST_LICENSE not in msg[1] for msg in tray.messages)


@pytest.mark.parametrize("ok,message,title,expect_status", [
    (False, "服务不可用（HTTP 404）", "服务连接", "服务连接失败：服务不可用（HTTP 404）"),
    (True, "服务连接正常", "服务连接", "服务连接正常"),
    (False, "授权已过期", "授权验证", "授权无效：授权已过期"),
    (True, "授权验证成功", "授权验证", "授权有效：授权验证成功"),
])
def test_test_result_status_bar_timeout_and_tray_notification(
    tmp_path, monkeypatch, qapp, ok, message, title, expect_status
):
    window = _make_window(tmp_path, monkeypatch)
    tray = _FakeTray()
    window.tray_icon = tray
    timeouts: list[int] = []
    original = window.statusBar().showMessage

    def spy_show_message(text, timeout=0):
        timeouts.append(timeout)
        return original(text, timeout)

    monkeypatch.setattr(window.statusBar(), "showMessage", spy_show_message)
    if title == "服务连接":
        window._on_test_connection_done(ok, message)
    else:
        window._on_test_license_done(ok, message)
    assert window.statusBar().currentMessage() == expect_status
    assert timeouts == [15000]
    assert len(tray.messages) == 1
    assert tray.messages[0][0] == title
    assert tray.messages[0][1] == expect_status
    assert window.test_button.text() == "测试服务连接"
    assert window.test_license_button.text() == "测试授权"


def test_tray_unavailable_only_status_bar(tmp_path, monkeypatch, qapp):
    window = _make_window(tmp_path, monkeypatch)
    assert window.tray_icon is None
    window._on_test_connection_done(False, "服务连接失败")
    assert window.statusBar().currentMessage() == "服务连接失败：服务连接失败"
    window._on_test_license_done(True, "授权验证成功")
    assert window.statusBar().currentMessage() == "授权有效：授权验证成功"


# ---------- F3：保存配置与最小化到托盘分离 ----------

def test_save_config_never_hides_or_closes_window(tmp_path, monkeypatch, qapp):
    window = _make_window(tmp_path, monkeypatch)
    window.show()
    QApplication.instance().processEvents()
    assert window.isVisible() is True

    info_calls: list[tuple] = []
    monkeypatch.setattr(
        mw_module.QMessageBox, "information",
        staticmethod(lambda *a, **k: info_calls.append((a, k))),
    )
    close_events: list[object] = []
    original_close = mw_module.MainWindow.closeEvent

    def spy_close(self, event):
        close_events.append(event)
        return original_close(self, event)

    monkeypatch.setattr(mw_module.MainWindow, "closeEvent", spy_close)

    # 操作卡片中两个按钮之间有明显间距
    card_layout = window.save_button.parentWidget().layout()
    row = next(
        card_layout.itemAt(i).layout()
        for i in range(card_layout.count())
        if card_layout.itemAt(i).layout() is not None
        and any(card_layout.itemAt(i).layout().itemAt(j).widget() is window.save_button
                for j in range(card_layout.itemAt(i).layout().count()))
    )
    widgets = [row.itemAt(j).widget() for j in range(row.count())]
    save_idx, min_idx = widgets.index(window.save_button), widgets.index(window.minimize_button)
    gaps = [
        row.itemAt(j).spacerItem().sizeHint().width()
        for j in range(save_idx + 1, min_idx)
        if row.itemAt(j).spacerItem() is not None
    ]
    assert gaps and max(gaps) >= 32

    window.save_button.click()
    assert len(info_calls) == 1
    assert window.statusBar().currentMessage() == "配置已保存"
    assert window.isVisible() is True
    assert close_events == []

    window.minimize_button.click()
    assert window.isVisible() is False
    assert close_events == []


# ---------- F4：first_wait_spin / max_shots_spin 仅键盘输入 ----------

def test_spin_boxes_use_keyboard_only_subclasses(tmp_path, monkeypatch, qapp):
    window = _make_window(tmp_path, monkeypatch)
    assert isinstance(window.first_wait_spin, mw_module.KeyboardOnlyDoubleSpinBox)
    assert isinstance(window.max_shots_spin, mw_module.KeyboardOnlySpinBox)
    for spin in (window.first_wait_spin, window.max_shots_spin):
        assert spin.buttonSymbols() == QAbstractSpinBox.NoButtons
    assert window.first_wait_spin.minimum() == 1.0
    assert window.first_wait_spin.maximum() == 3600.0
    assert window.first_wait_spin.suffix() == " 秒"
    assert window.max_shots_spin.minimum() == 1
    assert window.max_shots_spin.maximum() == 100000
    assert window.max_shots_spin.suffix() == " 张"
    assert window.first_wait_spin.toolTip()
    assert window.max_shots_spin.toolTip()


@pytest.mark.parametrize("attr,initial,changed,step_key", [
    ("first_wait_spin", 10.0, 25.5, Qt.Key_Up),
    ("max_shots_spin", 20, 40, Qt.Key_Up),
])
def test_spin_wheel_ignored_but_keyboard_and_setvalue_work(
    tmp_path, monkeypatch, qapp, attr, initial, changed, step_key
):
    window = _make_window(tmp_path, monkeypatch)
    spin = getattr(window, attr)
    spin.setValue(initial)
    assert spin.value() == initial

    for delta in (120, -120):
        event = QWheelEvent(
            QPointF(1.0, 1.0), QPointF(1.0, 1.0), QPoint(0, 0), QPoint(0, delta),
            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
        )
        QApplication.sendEvent(spin, event)
        assert spin.value() == initial

    spin.setValue(changed)
    assert spin.value() == changed
    QApplication.sendEvent(
        spin, QKeyEvent(QEvent.KeyPress, step_key, Qt.NoModifier)
    )
    assert spin.value() > changed


# ---------- F3/F4/F2 回归：Qt 6.12 QSS 1px 冲突、模态框后隐藏、显式反馈 ----------

def test_spin_line_edit_not_collapsed_by_global_qss(tmp_path, monkeypatch, qapp):
    """全局 QSS 命中 QSpinBox/QDoubleSpinBox 会把内部 QLineEdit 压成 1px，导致默认值不可见且无光标。"""
    from app.ui.style import APP_QSS

    assert "QSpinBox" not in APP_QSS and "QDoubleSpinBox" not in APP_QSS
    QApplication.instance().setStyleSheet(APP_QSS)
    window = _make_window(tmp_path, monkeypatch)
    window.first_wait_spin.setValue(10.0)
    window.max_shots_spin.setValue(12502)
    window.show()
    QApplication.processEvents()
    for spin, expected in ((window.first_wait_spin, "10.0"),
                           (window.max_shots_spin, "12502")):
        assert spin.lineEdit().geometry().width() > 50
        assert spin.lineEdit().geometry().height() > 10
        assert expected in spin.lineEdit().text()
        assert spin.lineEdit().isEnabled()
        assert spin.lineEdit().focusPolicy() & Qt.StrongFocus


def test_modal_dialog_restores_tool_window_visibility(tmp_path, monkeypatch, qapp):
    """Windows 上 Qt.Tool 主窗关闭模态框后可能被系统隐藏，_modal 必须延迟恢复。"""
    window = _make_window(tmp_path, monkeypatch)
    window.show()
    QApplication.processEvents()
    assert window.isVisible() is True

    def fake_information(*args, **kwargs):
        window.hide()  # 模拟 Windows/Qt 关闭 QMessageBox 后隐藏工具窗
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(mw_module.QMessageBox, "information", staticmethod(fake_information))
    window._on_save_config()
    assert window.isVisible() is False
    QApplication.processEvents()
    assert window.isVisible() is True


def test_inline_test_result_label_matches_visible_feedback(tmp_path, monkeypatch, qapp):
    """两个测试按钮的结果在卡片内同步可见，且服务未连接文案不与繁忙/无效前缀叠加。"""
    window = _make_window(tmp_path, monkeypatch)
    unreachable = mw_module.service_client.SERVICE_UNREACHABLE_TEXT
    assert unreachable != mw_module.service_client.SERVER_BUSY_TEXT
    assert "繁忙" not in unreachable

    window._on_test_connection_done(False, unreachable)
    assert window.test_result_label.text() == unreachable
    assert window.test_result_label.property("result") == "fail"
    assert window.statusBar().currentMessage() == unreachable

    window._on_test_license_done(False, unreachable)
    assert window.test_result_label.text() == unreachable
    assert "授权无效" not in window.test_result_label.text()

    window._on_test_connection_done(True, "服务连接正常")
    assert window.test_result_label.text() == "服务连接正常"
    assert window.test_result_label.property("result") == "ok"

