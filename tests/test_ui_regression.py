"""UI 回归测试：信号连接、API Key 回填、空 Key 拒绝。

背景：曾因日志埋点把 controller->UI 信号连接误缩进进 _log_control()，
导致任务在后台运行但状态栏/悬浮窗无反应；同时空 Key 曾静默沿用旧 Key。
本文件用 offscreen 模式直接验证这三类行为，不访问真实网络。
"""
from __future__ import annotations

import asyncio
import ctypes
import os
import sys
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication

from app import global_hotkey as gh
from app.config import ConfigManager, encrypt_api_key
from app.controller import MODE_AUTO, MODE_MANUAL, STATE_PROCESSING, STATE_QUOTA_PAUSED, STATE_WAITING
from app.models import AnswerView, ErrorRecord, Question, Run, Screenshot
from app.storage import Storage
from app.ui import answer_window as aw_module
from app.ui import main_window as mw_module
from app.ui.main_window import MainWindow

TEST_KEY = "sk-ui-regression-test-000000"
TEST_LICENSE = "license-from-server"


class _FakeSignal:
    """同步信号桩：start() 触发时直接调用槽，offscreen 下无需事件循环。"""

    def __init__(self):
        self.slots: list = []
        self.connection_types: list = []

    def connect(self, slot, connection_type=None):
        self.slots.append(slot)
        self.connection_types.append(connection_type)

    def disconnect(self):
        self.slots.clear()
        self.connection_types.clear()

    def emit(self, *args):
        for slot in self.slots:
            slot(*args)


class _SyncLicenseThread:
    """同步假线程：start() 按 check_health 分流健康检查/授权验证并立即发射结果。"""

    def __init__(self, service_url, license_key, check_health=False, parent=None):
        self.service_url = service_url
        self.license_key = license_key
        self.check_health = check_health
        self.resultReady = _FakeSignal()
        self.finished = _FakeSignal()

    def deleteLater(self):
        pass

    def start(self):
        if self.check_health:
            ok, message = asyncio.run(mw_module.service_client.check_service_health(
                self.service_url
            ))
        else:
            ok, message = asyncio.run(mw_module.service_client.verify_license(
                self.service_url, self.license_key
            ))
        self.resultReady.emit(ok, message)

    def isRunning(self):
        return False

    def wait(self, ms=0):
        return True


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _make_window(tmp_path: Path, monkeypatch, key: str = TEST_KEY) -> MainWindow:
    config_path = tmp_path / "config.json"
    manager = ConfigManager(config_path)
    cfg = manager.load()
    cfg.api_key_encrypted = encrypt_api_key(key)
    manager.save(cfg)
    # 隔离真实 config.json，避免测试污染用户配置
    monkeypatch.setattr(mw_module, "ConfigManager", lambda: ConfigManager(config_path))
    return MainWindow()


def test_api_key_auto_filled(tmp_path, monkeypatch, qapp):
    """启动时把已保存密钥回填到密码框（掩码显示），下次无需手填。"""
    window = _make_window(tmp_path, monkeypatch)
    assert window.api_key_edit.text() == TEST_KEY
    assert window.api_key_edit.echoMode() == mw_module.QLineEdit.Password


def test_controller_signals_connected(tmp_path, monkeypatch, qapp):
    """状态与答案信号必须在构造阶段连到 UI，否则点了开始界面毫无反应。"""
    window = _make_window(tmp_path, monkeypatch)
    window.controller.stateChanged.emit("WAITING")
    assert window.state_label.text() == "WAITING"

    window.controller.statusUpdated.emit({"number": 3, "success": 2, "failure": 1})
    assert window.number_label.text() == "003"
    assert window.success_label.text() == "2"
    assert window.failure_label.text() == "1"

    # 用伪对象替代 AnswerWindow：全量测试时前序用例已加载 WebEngine，
    # 再实例化真实 QWebEngineView 会在 offscreen 下崩溃，与信号连接本身无关
    created: list[object] = []

    class FakeAnswerWindow:
        def __init__(self, storage, parent=None):
            self.view = None
            created.append(self)

        def show_answer(self, view):
            self.view = view

    monkeypatch.setattr(mw_module, "AnswerWindow", FakeAnswerWindow)
    window.controller.answerReady.emit(AnswerView(
        number=1, question_type="choice", answer="A", explanation="",
        status="success", screenshot_time="", ai_complete_time="",
    ))
    assert len(created) == 1 and created[0].view.number == 1


def test_empty_api_key_rejected(tmp_path, monkeypatch, qapp):
    """强制服务模式：测试连接只看服务在线，隐藏的 API Key 不参与判定。"""
    window = _make_window(tmp_path, monkeypatch)
    warnings: list[str] = []
    monkeypatch.setattr(
        mw_module.QMessageBox, "warning",
        staticmethod(lambda parent, title, text, *a, **k: warnings.append(text)),
    )
    health_calls: list[str] = []
    verify_calls: list[tuple[str, str]] = []

    async def fake_health(service_url):
        health_calls.append(service_url)
        return True, "服务连接正常"

    async def fake_verify(service_url, license_key):
        verify_calls.append((service_url, license_key))
        return True, "授权验证成功"

    async def forbidden_direct(**kwargs):
        raise AssertionError("测试连接不得直连 DeepSeek")

    monkeypatch.setattr(mw_module.service_client, "check_service_health", fake_health)
    monkeypatch.setattr(mw_module.service_client, "verify_license", fake_verify)
    monkeypatch.setattr(mw_module.ai_client, "test_connection", forbidden_direct)
    monkeypatch.setattr(mw_module, "_TestLicenseThread", _SyncLicenseThread)

    # 无授权密钥：/health 检查不发送密钥，仍可探测服务在线，绝不直连 DeepSeek
    window.api_key_edit.setText("")
    window.license_key_edit.setText("")
    window._on_test_connection()
    assert len(health_calls) == 1
    assert verify_calls == []
    assert "服务连接正常" in window.statusBar().currentMessage()

    # 强制服务模式：缺 API Key 不再作为启动前置条件；本用例未配置授权密钥，
    # 因此启动应提示补授权密钥，而不再提示填写 API Key。
    monkeypatch.setattr(window.controller, "start_run", lambda *a, **k: None)
    window._on_start()
    assert not any("API Key" in text for text in warnings)
    assert any("授权密钥" in text for text in warnings)

    # 有授权密钥（即使 API Key 为空）：「测试授权」才走 verify_license
    window.license_key_edit.setText(TEST_LICENSE)
    window._on_test_license()
    assert len(verify_calls) == 1
    assert verify_calls[0][1] == TEST_LICENSE


def test_test_connection_uses_service_mode(tmp_path, monkeypatch, qapp):
    """职责分离：测试连接走 /health 不发密钥；测试授权走 verify_license；绝不直连。"""
    config_path = tmp_path / "config.json"
    manager = ConfigManager(config_path)
    cfg = manager.load()
    cfg.license_key_encrypted = encrypt_api_key(TEST_LICENSE)
    cfg.api_key_encrypted = ""  # 无 DeepSeek 密钥
    manager.save(cfg)
    monkeypatch.setattr(mw_module, "ConfigManager", lambda: ConfigManager(config_path))

    health_calls: list[str] = []
    verify_calls: list[tuple[str, str]] = []

    async def fake_health(service_url):
        health_calls.append(service_url)
        return True, "服务连接正常"

    async def fake_verify(service_url, license_key):
        verify_calls.append((service_url, license_key))
        return True, "授权验证成功"

    direct_calls: list[object] = []

    async def fake_direct(**kwargs):
        direct_calls.append(kwargs)
        return True, "直连不应发生"

    monkeypatch.setattr(mw_module.service_client, "check_service_health", fake_health)
    monkeypatch.setattr(mw_module.service_client, "verify_license", fake_verify)
    monkeypatch.setattr(mw_module.ai_client, "test_connection", fake_direct)
    monkeypatch.setattr(mw_module, "_TestLicenseThread", _SyncLicenseThread)

    window = MainWindow()
    assert window.api_key_edit.text() == ""  # 隐藏输入框为空，符合新语义

    window._on_test_connection()

    assert direct_calls == []                       # 绝不直连 DeepSeek
    assert verify_calls == []                       # 健康检查不调授权接口
    assert len(health_calls) == 1
    assert "服务连接正常" in window.statusBar().currentMessage()
    assert window.test_button.text() == "测试服务连接"
    assert window.test_button.isEnabled()

    window._on_test_license()
    assert direct_calls == []
    assert len(verify_calls) == 1
    assert verify_calls[0][1] == TEST_LICENSE       # 用的是服务端授权密钥
    assert "授权验证成功" in window.statusBar().currentMessage()


def test_test_connection_rejects_without_license(tmp_path, monkeypatch, qapp):
    """无授权密钥时授权验证被拒：不启动线程、不校验、提示授权密钥。"""
    config_path = tmp_path / "config.json"
    manager = ConfigManager(config_path)
    cfg = manager.load()
    cfg.api_key_encrypted = encrypt_api_key(TEST_KEY)  # 旧 Key 残留也不放行
    cfg.license_key_encrypted = ""
    manager.save(cfg)
    monkeypatch.setattr(mw_module, "ConfigManager", lambda: ConfigManager(config_path))

    started: list[object] = []

    class NoStartThread(_SyncLicenseThread):
        def start(self):
            started.append(self)

    async def forbidden_verify(*args, **kwargs):
        raise AssertionError("无授权密钥时不应发起 verify_license")

    async def forbidden_health(*args, **kwargs):
        raise AssertionError("授权验证路径不应发起健康检查")

    monkeypatch.setattr(mw_module, "_TestLicenseThread", NoStartThread)
    monkeypatch.setattr(mw_module.service_client, "verify_license", forbidden_verify)
    monkeypatch.setattr(mw_module.service_client, "check_service_health", forbidden_health)

    window = MainWindow()
    window._on_test_license()

    assert started == []                       # 没有启动任何线程
    assert window._license_thread is None
    assert "授权密钥" in window.statusBar().currentMessage()


def test_typed_key_is_only_source(tmp_path, monkeypatch, qapp):
    """输入框非空时以其为唯一密钥来源并加密落盘；不再静默回退旧 Key。"""
    window = _make_window(tmp_path, monkeypatch)
    window.api_key_edit.setText("sk-new-key-999999")
    cfg, api_key = window._persist_config()
    assert api_key == "sk-new-key-999999"
    assert cfg.api_key_encrypted.startswith(("dp:", "fb:"))
    assert ConfigManager(tmp_path / "config.json").get_api_key() == "sk-new-key-999999"


# ---------- 窗口行为改造回归：不进任务栏 / 最小化独立 / 托盘隔离 ----------

def test_answer_window_not_child_and_has_tool_flag(tmp_path, monkeypatch, qapp):
    """答案窗必须 parent=None（否则最小化联动），且源码保留 Frameless+置顶+Tool 标志。

    offscreen 下实例化真实 QWebEngineView 会崩溃（见 test_controller_signals_connected
    注释），因此用假类验证构造参数，并静态读取源码确认 flag，不构造真实答案窗。
    """
    captured: dict[str, object] = {}

    class FakeAnswerWindow:
        def __init__(self, storage, parent=None):
            captured["storage"] = storage
            captured["parent"] = parent
            self.visible = False

        def show(self):
            self.visible = True

        def hide(self):
            self.visible = False

        def isVisible(self):
            return self.visible

        def close(self):
            self.visible = False

    window = _make_window(tmp_path, monkeypatch)
    monkeypatch.setattr(mw_module, "AnswerWindow", FakeAnswerWindow)
    win = window._ensure_answer_window()
    assert captured["parent"] is None
    assert captured["storage"] is window.storage
    assert window._ensure_answer_window() is win  # 复用同一实例，不重复造窗

    source = Path(aw_module.__file__).read_text(encoding="utf-8")
    assert "Qt.FramelessWindowHint | Qt.Tool" in source
    assert "Qt.WA_TranslucentBackground" in source


def test_main_window_has_tool_flag(tmp_path, monkeypatch, qapp):
    """设置面板加 Qt.Tool 去任务栏，但保留系统标题栏（不加 Frameless）。"""
    window = _make_window(tmp_path, monkeypatch)
    flags = window.windowFlags()
    assert flags & Qt.Tool
    assert not (flags & Qt.FramelessWindowHint)


def test_minimize_independent(tmp_path, monkeypatch, qapp):
    """隐藏设置面板不得连带隐藏答案窗（需求2 核心验收点）。"""
    class FakeAnswerWindow:
        def __init__(self):
            self.visible = True
            self.hide_calls = 0

        def show(self):
            self.visible = True

        def hide(self):
            self.hide_calls += 1
            self.visible = False

        def isVisible(self):
            return self.visible

        def close(self):
            self.visible = False

    window = _make_window(tmp_path, monkeypatch)
    fake = FakeAnswerWindow()
    window.answer_window = fake
    window.hide()  # 模拟点「最小化到托盘」
    assert fake.hide_calls == 0
    assert fake.isVisible()


def test_tray_setup_isolated_from_init(tmp_path, monkeypatch, qapp):
    """托盘只能由 main.py 显式创建；__init__ 不碰托盘，offscreen 测试不被污染。"""
    window = _make_window(tmp_path, monkeypatch)
    assert getattr(window, "tray_icon", None) is None


def test_setup_tray_defensive(tmp_path, monkeypatch, qapp):
    """无系统托盘时 setup_tray 静默降级：不抛异常，tray_icon 保持 None。

    真实托盘弹窗无法在 offscreen 下验证（没有系统托盘），这里只验证防御性边界。
    """
    def boom(*args, **kwargs):
        raise RuntimeError("tray unavailable")

    monkeypatch.setattr(mw_module, "QSystemTrayIcon", boom)
    window = _make_window(tmp_path, monkeypatch)
    window.setup_tray()
    assert getattr(window, "tray_icon", None) is None


def test_setup_tray_success_path_uses_window_as_menu_parent(tmp_path, monkeypatch, qapp):
    """托盘成功路径必须跑通：QMenu 的 parent 须是 QWidget(self)，不是 QSystemTrayIcon。

    真机 bug：QMenu(tray) 抛 TypeError，被 setup_tray 的 try/except 吞掉后静默降级，
    tray_icon 变 None，托盘整体失效；旧用例只测异常降级，覆盖不到成功路径。
    本例保留真实 QMenu（非法 parent 会真的抛 TypeError），仅用假 QSystemTrayIcon
    替代系统托盘，因此 offscreen 下也能稳定捕获这一回归。
    """
    class FakeSignal:
        def __init__(self):
            self.slots = []

        def connect(self, slot):
            self.slots.append(slot)

    class FakeTray:
        def __init__(self, icon, parent=None):
            self.icon = icon
            self.parent = parent
            self.tool_tip = None
            self.context_menu = None
            self.context_menu_calls = 0
            self.shown = False
            self.activated = FakeSignal()

        def setToolTip(self, text):
            self.tool_tip = text

        def setContextMenu(self, menu):
            self.context_menu_calls += 1
            self.context_menu = menu

        def show(self):
            self.shown = True

    monkeypatch.setattr(mw_module, "QSystemTrayIcon", FakeTray)
    window = _make_window(tmp_path, monkeypatch)
    window.setup_tray()

    tray = window.tray_icon
    assert isinstance(tray, FakeTray)  # 未走降级分支（降级会把 tray_icon 置 None）
    assert tray.parent is window
    assert tray.shown is True
    assert tray.context_menu_calls == 1
    menu = tray.context_menu
    assert menu is not None
    assert menu.parent() is window  # 核心断言：parent 是主窗口 QWidget，不是托盘对象
    assert [action.text() for action in menu.actions()] == [
        "显示设置面板", "显示/隐藏答案窗", "退出程序",
    ]
    assert len(tray.activated.slots) == 1


# ---------- 点 X 隐藏到托盘 / 托盘退出真关闭 ----------

def test_close_button_hides_instead_of_quitting(tmp_path, monkeypatch, qapp):
    """点设置面板叉号：隐藏到托盘、任务后台继续，不停控制器、不真退出。"""
    window = _make_window(tmp_path, monkeypatch)
    window.show()

    stop_calls: list[int] = []
    hide_calls: list[int] = []
    monkeypatch.setattr(window.controller, "stop", lambda: stop_calls.append(1))
    monkeypatch.setattr(window, "hide", lambda: hide_calls.append(1))

    event = QCloseEvent()
    window.closeEvent(event)

    assert event.isAccepted() is False  # ignore：不关闭
    assert len(hide_calls) == 1          # 隐藏到托盘
    assert stop_calls == []              # 核心：不停控制器，答题任务继续
    assert window._quitting is False


def test_tray_quit_closes_for_real(tmp_path, monkeypatch, qapp):
    """_quitting=True（托盘退出路径）：closeEvent 走真关闭分支，event 被接受。"""
    window = _make_window(tmp_path, monkeypatch)
    window._quitting = True
    event = QCloseEvent()
    window.closeEvent(event)
    assert event.isAccepted() is True


def test_request_quit_sets_flag(tmp_path, monkeypatch, qapp):
    """request_quit 须先置 _quitting=True 再 app.quit()，避免 closeEvent 隐藏死循环。"""
    quit_calls: list[int] = []

    class FakeApp:
        def quit(self):
            quit_calls.append(1)

    class FakeQApplication:
        @staticmethod
        def instance():
            return FakeApp()

    window = _make_window(tmp_path, monkeypatch)
    monkeypatch.setattr(mw_module, "QApplication", FakeQApplication)

    window.request_quit()

    assert window._quitting is True
    assert len(quit_calls) == 1


def test_busy_license_message_has_no_invalid_prefix(tmp_path, monkeypatch, qapp):
    """服务端繁忙提示不与「授权无效」前缀叠加，避免语意冲突。"""
    window = _make_window(tmp_path, monkeypatch)
    busy = mw_module.service_client.SERVER_BUSY_TEXT

    window._on_test_license_done(False, busy)
    assert window.statusBar().currentMessage() == busy
    assert "授权无效" not in window.statusBar().currentMessage()

    window._on_test_license_done(False, "授权已过期")
    assert window.statusBar().currentMessage() == "授权无效：授权已过期"


# ---------- 客户端强制服务模式 ----------
def test_api_key_and_model_fields_hidden(tmp_path, monkeypatch, qapp):
    """强制服务模式：API Key、API Base URL 与 Model 输入框隐藏或禁用，用户不应填写 DeepSeek 配置。"""
    window = _make_window(tmp_path, monkeypatch)
    assert window.api_key_edit.isHidden() or not window.api_key_edit.isEnabled()
    assert window.base_url_edit.isHidden() or not window.base_url_edit.isEnabled()
    assert window.model_edit.isHidden() or not window.model_edit.isEnabled()


def test_service_mode_start_without_api_key(tmp_path, monkeypatch, qapp):
    """强制服务模式：无 DeepSeek API Key 也能启动，_on_start 不再因缺 api_key 拦截。"""
    config_path = tmp_path / "config.json"
    manager = ConfigManager(config_path)
    cfg = manager.load()
    cfg.license_key_encrypted = encrypt_api_key("license-from-server")
    manager.save(cfg)
    monkeypatch.setattr(mw_module, "ConfigManager", lambda: ConfigManager(config_path))

    window = MainWindow()
    window.api_key_edit.setText("")  # 无 DeepSeek API Key
    warnings: list[str] = []
    monkeypatch.setattr(
        mw_module.QMessageBox, "warning",
        staticmethod(lambda parent, title, text, *a, **k: warnings.append(text)),
    )
    monkeypatch.setattr(window.controller, "start", lambda: None)  # 不启动真实 QThread

    window._on_start()

    assert not any("API Key" in text for text in warnings)
    assert not any("授权密钥" in text for text in warnings)
    assert window.controller._api_key == "license-from-server"


# ---------- 额度耗尽暂停态的全局热键文案 ----------
def test_skip_wait_reactivate_message(tmp_path, monkeypatch, qapp):
    """暂停态 Ctrl+Alt+K 显示「重新激活」，WAITING 态保留「跳过」原文案。"""
    window = _make_window(tmp_path, monkeypatch)
    logs: list[dict] = []

    class FakeLogger:
        def info(self, *args, **kwargs):
            logs.append(kwargs.get("extra") or {})

    monkeypatch.setattr(mw_module, "get_logger", lambda: FakeLogger())
    monkeypatch.setattr(window.controller, "trigger_skip_wait", lambda: True)

    monkeypatch.setattr(window.controller, "current_state", lambda: STATE_QUOTA_PAUSED)
    window._on_global_skip_wait()
    message = window.statusBar().currentMessage()
    assert "重新激活" in message and "3 秒后恢复自动流程" in message
    assert logs[-1].get("reason") == "reactivate"

    monkeypatch.setattr(window.controller, "current_state", lambda: STATE_WAITING)
    window._on_global_skip_wait()
    assert window.statusBar().currentMessage() == "已触发跳过，3 秒后截图"
    assert logs[-1].get("reason") == "skip"


def test_skip_wait_reserve_message(tmp_path, monkeypatch, qapp):
    """PROCESSING 态显示「已预约」；WAITING / QUOTA_PAUSED 原文案不破坏。"""
    window = _make_window(tmp_path, monkeypatch)
    logs: list[dict] = []

    class FakeLogger:
        def info(self, *args, **kwargs):
            logs.append(kwargs.get("extra") or {})

    monkeypatch.setattr(mw_module, "get_logger", lambda: FakeLogger())
    monkeypatch.setattr(window.controller, "trigger_skip_wait", lambda: True)

    monkeypatch.setattr(window.controller, "current_state", lambda: STATE_PROCESSING)
    window._on_global_skip_wait()
    message = window.statusBar().currentMessage()
    assert "预约" in message and "3 秒" in message
    assert logs[-1].get("reason") == "reserve"

    monkeypatch.setattr(window.controller, "current_state", lambda: STATE_WAITING)
    window._on_global_skip_wait()
    assert window.statusBar().currentMessage() == "已触发跳过，3 秒后截图"
    assert logs[-1].get("reason") == "skip"

    monkeypatch.setattr(window.controller, "current_state", lambda: STATE_QUOTA_PAUSED)
    window._on_global_skip_wait()
    assert "重新激活" in window.statusBar().currentMessage()
    assert logs[-1].get("reason") == "reactivate"


def test_template_maps_quota_exhausted_status():
    """悬浮窗模板必须把额度耗尽映射成醒目状态，而不是普通失败。"""
    source = Path(aw_module.TEMPLATE_PATH).read_text(encoding="utf-8")
    assert 'quota_exhausted: "额度耗尽"' in source
    assert ".badge.quota_exhausted" in source


# ---------- 截图模式选择 UI 与双全局热键联动 ----------
def test_mode_combo_default_auto(tmp_path, monkeypatch, qapp):
    """默认自动模式、两项模式齐全，且红字提示覆盖模式区别与两个快捷键。"""
    window = _make_window(tmp_path, monkeypatch)
    assert window.mode_combo.count() == 2
    assert [window.mode_combo.itemData(i) for i in range(window.mode_combo.count())] == [
        MODE_AUTO, MODE_MANUAL,
    ]
    assert window.mode_combo.currentData() == MODE_AUTO

    red_labels = [
        label for label in window.findChildren(mw_module.QLabel)
        if "#d32f2f" in label.styleSheet()
    ]
    assert red_labels
    assert all(label.wordWrap() for label in red_labels)
    hint = "\n".join(label.text() for label in red_labels)
    for keyword in ("自动模式", "按键模式", "Ctrl+Alt+K", "Ctrl+Alt+S", "不自动触发"):
        assert keyword in hint


def test_mode_persisted(tmp_path, monkeypatch, qapp):
    """模式随配置落盘；重新加载 UI 时正确回填。"""
    window = _make_window(tmp_path, monkeypatch)
    window.mode_combo.setCurrentIndex(window.mode_combo.findData(MODE_MANUAL))
    window._persist_config()
    assert ConfigManager(tmp_path / "config.json").load().capture_mode == MODE_MANUAL

    reloaded = MainWindow()
    assert reloaded.mode_combo.currentData() == MODE_MANUAL
    assert "按键模式" in reloaded.mode_state_label.text()


def test_mode_combo_changed_runtime(tmp_path, monkeypatch, qapp):
    """运行时切下拉立即调用 controller.set_capture_mode 并提示等待重置。"""
    window = _make_window(tmp_path, monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(window.controller, "isRunning", lambda: True)
    monkeypatch.setattr(window.controller, "set_capture_mode", lambda mode: calls.append(mode) or True)

    window.mode_combo.setCurrentIndex(window.mode_combo.findData(MODE_MANUAL))
    assert calls == [MODE_MANUAL]
    assert "按键模式" in window.statusBar().currentMessage()
    assert "等待时间已重置为初始值" in window.statusBar().currentMessage()

    window.mode_combo.setCurrentIndex(window.mode_combo.findData(MODE_AUTO))
    assert calls == [MODE_MANUAL, MODE_AUTO]
    assert "自动模式" in window.statusBar().currentMessage()


def test_global_toggle_mode_hotkey(tmp_path, monkeypatch, qapp):
    """Ctrl+Alt+S 回调同步 combo/状态栏且不递归触发 combo 槽；日志带 hotkey_toggle。"""
    combo_changes: list[int] = []
    original = mw_module.MainWindow._on_mode_combo_changed

    def counted(self):
        combo_changes.append(1)
        return original(self)

    monkeypatch.setattr(mw_module.MainWindow, "_on_mode_combo_changed", counted)
    window = _make_window(tmp_path, monkeypatch)
    logs: list[dict] = []

    class FakeLogger:
        def info(self, *args, **kwargs):
            logs.append(kwargs.get("extra") or {})

    monkeypatch.setattr(mw_module, "get_logger", lambda: FakeLogger())

    window._on_global_toggle_mode()

    assert window.controller.current_capture_mode() == MODE_MANUAL
    assert window.mode_combo.currentData() == MODE_MANUAL
    assert "按键模式" in window.statusBar().currentMessage()
    assert "当前：按键模式" in window.statusBar().currentMessage()
    assert combo_changes == []
    assert logs[-1].get("reason") == "hotkey_toggle"
    assert logs[-1].get("mode") == MODE_MANUAL
    assert ConfigManager(tmp_path / "config.json").load().capture_mode == MODE_MANUAL


def test_manual_wait_status(tmp_path, monkeypatch, qapp):
    """手动模式挂起显示等待按键提示，清除旧倒计时但保留 number/success 等字段。"""
    window = _make_window(tmp_path, monkeypatch)
    window.countdown_label.setText("12.3 秒")
    window.progress.setValue(70)

    window.controller.statusUpdated.emit({"manual_wait": True})
    assert "手动触发" in window.countdown_label.text()
    assert "Ctrl+Alt+K" in window.countdown_label.text()
    assert window.progress.value() == 0

    window.controller.statusUpdated.emit({"manual_wait": True, "number": 4, "success": 2})
    assert "手动触发" in window.countdown_label.text()
    assert window.number_label.text() == "004"
    assert window.success_label.text() == "2"


def test_two_hotkeys_registered(tmp_path, monkeypatch, qapp):
    """__init__ 同时注册 Ctrl+Alt+K 与 Ctrl+Alt+S 两个独立热键，退出时均注销。"""
    created: list[object] = []

    class FakeGlobalHotkey:
        def __init__(self, callback, hwnd=0, vk=gh.VK_K, hotkey_id=gh.HOTKEY_ID):
            self.callback = callback
            self.hwnd = hwnd
            self.vk = vk
            self.hotkey_id = hotkey_id
            self.unregistered = False
            created.append(self)

        def register(self):
            return True

        def unregister(self):
            self.unregistered = True

    monkeypatch.setattr(mw_module, "GlobalHotkey", FakeGlobalHotkey)
    window = _make_window(tmp_path, monkeypatch)

    assert len(created) == 2
    assert created[0].vk == gh.VK_K and created[0].hotkey_id == gh.HOTKEY_ID
    assert created[1].vk == gh.VK_S and created[1].hotkey_id == gh.HOTKEY_ID_MODE
    assert window.global_hotkey is created[0]
    assert window.mode_hotkey is created[1]

    window._unregister_global_hotkey()
    assert window.global_hotkey is None and window.mode_hotkey is None
    assert all(h.unregistered for h in created)
    window._unregister_global_hotkey()  # 幂等


# ---------- 真机 bug 回归：双 GlobalHotkey 实例去重互不干扰 ----------
class _FakeFunc:
    def __init__(self, result=1):
        self.result = result
        self.argtypes = None
        self.restype = None
        self.calls: list = []

    def __call__(self, *args):
        self.calls.append(args)
        return self.result


class _FakeUser32:
    def __init__(self):
        self.RegisterHotKey = _FakeFunc(1)
        self.UnregisterHotKey = _FakeFunc(1)


class _FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _setup_fake_hotkey_env(monkeypatch):
    fake = _FakeUser32()
    clock = _FakeClock()
    monkeypatch.setattr(gh, "_IS_WINDOWS", True)
    monkeypatch.setattr(gh.ctypes, "WinDLL", lambda name, **kwargs: fake, raising=False)
    monkeypatch.setattr(gh.time, "monotonic", clock)
    return fake, clock


def _make_hotkey_msg(message_id: int, wparam: int):
    """返回 MSG 对象（调用方须保持存活，再取 addressof，避免悬空指针）。"""
    msg = gh._MSG()
    msg.message = message_id
    msg.wParam = wparam
    return msg


def test_toggle_mode_debounced(tmp_path, monkeypatch, qapp):
    """K 与 S 两个真 GlobalHotkey 各自独立去重：同键 3ms 重复只触发一次，互不干扰。

    UI 层不做去重（_on_global_toggle_mode 每次调用都应真实 toggle），
    去重完全由 GlobalHotkey 层负责；本例直接驱动两个实例的 nativeEventFilter。
    """
    fake, clock = _setup_fake_hotkey_env(monkeypatch)
    k_calls: list[str] = []
    s_calls: list[str] = []
    k = gh.GlobalHotkey(lambda: k_calls.append("K"), hwnd=999, vk=gh.VK_K, hotkey_id=gh.HOTKEY_ID)
    s = gh.GlobalHotkey(lambda: s_calls.append("S"), hwnd=999, vk=gh.VK_S,
                        hotkey_id=gh.HOTKEY_ID_MODE)
    assert k.register() is True and s.register() is True
    assert len(fake.RegisterHotKey.calls) == 2

    k_msg = _make_hotkey_msg(gh.WM_HOTKEY, gh.HOTKEY_ID)
    s_msg = _make_hotkey_msg(gh.WM_HOTKEY, gh.HOTKEY_ID_MODE)
    k_ptr, s_ptr = ctypes.addressof(k_msg), ctypes.addressof(s_msg)

    # 同一物理 S 键 3ms 内重复投递：只回调一次
    assert s.nativeEventFilter(b"windows_generic_MSG", s_ptr) is True
    clock.advance(0.003)
    assert s.nativeEventFilter(b"windows_generic_MSG", s_ptr) is True
    assert s_calls == ["S"]

    # S 的去重状态不得影响 K；K 同样对自身重复消息去重
    assert k.nativeEventFilter(b"windows_generic_MSG", k_ptr) is True
    clock.advance(0.002)
    assert k.nativeEventFilter(b"windows_generic_MSG", k_ptr) is True
    assert k_calls == ["K"]

    # 越过窗口后，两个按键各自都能再次独立触发
    clock.advance(gh.HOTKEY_DEBOUNCE_SECONDS + 0.01)
    assert s.nativeEventFilter(b"windows_generic_MSG", s_ptr) is True
    assert k.nativeEventFilter(b"windows_generic_MSG", k_ptr) is True
    assert s_calls == ["S", "S"]
    assert k_calls == ["K", "K"]

    k.unregister()
    s.unregister()


def test_toggle_mode_duplicate_native_message_toggles_once(tmp_path, monkeypatch, qapp):
    """真机复现路径：窗口的 mode_hotkey 收到 3ms 重复消息时只切换一次模式。"""
    _, clock = _setup_fake_hotkey_env(monkeypatch)
    window = _make_window(tmp_path, monkeypatch)
    assert window.mode_hotkey is not None
    assert window.controller.current_capture_mode() == MODE_AUTO

    s_msg = _make_hotkey_msg(gh.WM_HOTKEY, gh.HOTKEY_ID_MODE)
    s_ptr = ctypes.addressof(s_msg)
    assert window.mode_hotkey.nativeEventFilter(b"windows_generic_MSG", s_ptr) is True
    clock.advance(0.003)
    assert window.mode_hotkey.nativeEventFilter(b"windows_generic_MSG", s_ptr) is True

    assert window.controller.current_capture_mode() == MODE_MANUAL
    assert window.mode_combo.currentData() == MODE_MANUAL
    assert "当前：按键模式" in window.statusBar().currentMessage()
    assert ConfigManager(tmp_path / "config.json").load().capture_mode == MODE_MANUAL
    window._unregister_global_hotkey()


# ---------- C3 / C4：服务地址校验、二次确认与首次等待下限 ----------

def test_first_wait_spin_minimum_is_one_second(tmp_path, monkeypatch, qapp):
    window = _make_window(tmp_path, monkeypatch)
    assert window.first_wait_spin.minimum() == 1.0
    assert window.first_wait_spin.maximum() == 3600.0


def test_ui_rejects_invalid_service_url_and_never_tests(tmp_path, monkeypatch, qapp):
    """非法地址：拒绝保存并提示，_on_test_connection/_on_test_license 均不发请求。"""
    window = _make_window(tmp_path, monkeypatch)
    saved_before = ConfigManager(tmp_path / "config.json").load().service_url
    warnings: list[str] = []
    monkeypatch.setattr(
        mw_module.QMessageBox, "warning",
        staticmethod(lambda parent, title, text, *a, **k: warnings.append(text)),
    )

    window.service_url_edit.setText("http://192.168.1.10:29371")
    window.license_key_edit.setText(TEST_LICENSE)
    window._on_save_config()
    assert warnings and "服务地址无效" in warnings[-1]
    assert window.service_url_edit.text() == "http://192.168.1.10:29371"  # 不静默改写
    assert ConfigManager(tmp_path / "config.json").load().service_url == saved_before

    async def forbidden_verify(*args, **kwargs):
        raise AssertionError("非法地址不得发起 verify_license")

    class NoStartThread(_SyncLicenseThread):
        def start(self):
            raise AssertionError("非法地址不得启动测试线程")

    monkeypatch.setattr(mw_module.service_client, "verify_license", forbidden_verify)
    monkeypatch.setattr(mw_module, "_TestLicenseThread", NoStartThread)
    window._on_test_connection()
    assert window._test_thread is None
    assert "服务地址无效" in window.statusBar().currentMessage()
    window._on_test_license()
    assert window._license_thread is None
    assert "服务地址无效" in window.statusBar().currentMessage()


def test_external_url_confirmation_prompt_text(monkeypatch, qapp):
    """确认弹窗文案必须包含完整 URL 与可信域名提示。"""
    prompts: list[tuple] = []

    def fake_question(parent, title, text, *args, **kwargs):
        prompts.append((title, text))
        return mw_module.QMessageBox.Yes

    monkeypatch.setattr(mw_module.QMessageBox, "question", staticmethod(fake_question))
    assert mw_module.confirm_external_service_url("https://other.example.com", None) is True
    assert len(prompts) == 1
    assert prompts[0][1] == (
        "授权密钥将发送至该服务器，请确认该域名可信：\nhttps://other.example.com"
    )


def test_ui_external_url_confirmation_yes_no_and_default(tmp_path, monkeypatch, qapp):
    """默认域名不弹；非默认公网域名 Yes 才保存/测试，No 不保存且不测试。"""
    window = _make_window(tmp_path, monkeypatch)
    confirm_calls: list[str] = []
    answer = {"value": mw_module.QMessageBox.Yes}

    def fake_confirm(url, parent=None):
        confirm_calls.append(url)
        return answer["value"] == mw_module.QMessageBox.Yes

    monkeypatch.setattr(mw_module, "confirm_external_service_url", fake_confirm)
    monkeypatch.setattr(
        mw_module.QMessageBox, "information",
        staticmethod(lambda *a, **k: None),
    )
    monkeypatch.setattr(
        mw_module.QMessageBox, "warning",
        staticmethod(lambda *a, **k: None),
    )
    monkeypatch.setattr(
        mw_module.QMessageBox, "critical",
        staticmethod(lambda *a, **k: None),
    )
    async def forbidden_verify(*args, **kwargs):
        raise AssertionError("未确认的外部域名不得发起 verify_license")

    class NoStartThread(_SyncLicenseThread):
        def start(self):
            raise AssertionError("未确认的外部域名不得启动测试线程")

    monkeypatch.setattr(mw_module.service_client, "verify_license", forbidden_verify)
    monkeypatch.setattr(mw_module, "_TestLicenseThread", NoStartThread)
    window.license_key_edit.setText(TEST_LICENSE)

    # 本机默认 HTTP 地址：不弹确认
    window.service_url_edit.setText(mw_module.service_client.DEFAULT_SERVICE_URL)
    cfg, _ = window._persist_config()
    assert cfg.service_url == mw_module.service_client.DEFAULT_SERVICE_URL
    assert confirm_calls == []

    # 发布包注入的默认 HTTPS 域名：不弹确认
    monkeypatch.setattr(mw_module.service_client, "DEFAULT_SERVICE_URL", "https://api.wta-t01.loc.cc")
    window.service_url_edit.setText("https://api.wta-t01.loc.cc")
    cfg, _ = window._persist_config()
    assert cfg.service_url == "https://api.wta-t01.loc.cc"
    assert confirm_calls == []

    # 非默认公网域名 + No：拒绝保存，测试连接不发起请求
    answer["value"] = mw_module.QMessageBox.No
    window.service_url_edit.setText("https://untrusted.example.com")
    with pytest.raises(mw_module.InvalidServiceUrlError):
        window._persist_config()
    assert confirm_calls == ["https://untrusted.example.com"]
    assert ConfigManager(tmp_path / "config.json").load().service_url == "https://api.wta-t01.loc.cc"
    window._on_test_connection()
    assert window._test_thread is None
    assert "未确认" in window.statusBar().currentMessage()

    # 非默认公网域名 + Yes：保存并允许测试
    answer["value"] = mw_module.QMessageBox.Yes
    cfg, _ = window._persist_config()
    assert cfg.service_url == "https://untrusted.example.com"
    # No 路径在 _persist_config 与 _on_test_connection 各触发一次确认；Yes 再触发一次
    assert confirm_calls == ["https://untrusted.example.com"] * 3
    assert ConfigManager(tmp_path / "config.json").load().service_url == "https://untrusted.example.com"


@pytest.mark.parametrize("url", [
    "HTTPS://evil.example.com",
    "Https://evil.example.com",
    "https://host?",
    "https://host#",
    "https://host/?",
    "https://host/#",
])
def test_ui_rejects_mixed_case_scheme_and_empty_query_fragment(
    tmp_path, monkeypatch, qapp, url
):
    """回归：大小写混写 scheme 或空 query/fragment 不得绕过校验、确认与请求拦截。"""
    window = _make_window(tmp_path, monkeypatch)
    saved_before = ConfigManager(tmp_path / "config.json").load().service_url
    warnings: list[str] = []
    confirm_prompts: list[str] = []
    verify_calls: list[tuple] = []
    started_runs: list = []

    monkeypatch.setattr(
        mw_module.QMessageBox, "warning",
        staticmethod(lambda parent, title, text, *a, **k: warnings.append(text)),
    )
    monkeypatch.setattr(
        mw_module, "confirm_external_service_url",
        lambda u, parent=None: (confirm_prompts.append(u), True)[1],
    )

    async def forbidden_verify(service_url, license_key):
        verify_calls.append((service_url, license_key))
        return True, "不应发出"

    class NoStartThread(_SyncLicenseThread):
        def start(self):
            raise AssertionError("非法 URL 不得启动测试线程")

    monkeypatch.setattr(mw_module.service_client, "verify_license", forbidden_verify)
    monkeypatch.setattr(mw_module, "_TestLicenseThread", NoStartThread)
    monkeypatch.setattr(window.controller, "start_run", lambda *a, **k: started_runs.append(a))

    window.service_url_edit.setText(url)
    window.license_key_edit.setText(TEST_LICENSE)
    window._on_save_config()
    assert warnings and "服务地址无效" in warnings[-1]
    assert window.service_url_edit.text() == url            # 不静默改写用户输入
    assert ConfigManager(tmp_path / "config.json").load().service_url == saved_before
    assert confirm_prompts == []

    window._on_test_connection()
    window._on_test_license()
    window._on_start()
    assert verify_calls == []                               # 绝不发带密钥请求
    assert window._test_thread is None and window._license_thread is None
    assert started_runs == []


# ---------- C8：历史页批量查询与默认展开 ----------

def test_refresh_history_batches_queries_and_expands_only_latest_run(tmp_path, monkeypatch, qapp):
    """C8：一次批量取 questions/screenshots/errors，不逐 run 调 get_screenshots，
    重建期间关闭刷新，默认只展开最近 1 个 run。
    """
    data_dir = tmp_path / "data"
    monkeypatch.setattr(mw_module, "Storage", lambda: Storage(
        db_path=data_dir / "assistant.db", data_dir=data_dir
    ))
    window = _make_window(tmp_path, monkeypatch)
    storage = window.storage
    storage.create_run(Run(run_id="r-old", start_time="2026-01-01 00:00:00",
                           status="stopped", question_count=1))
    storage.create_run(Run(run_id="r-new", start_time="2026-12-26 00:00:00",
                           status="running", question_count=1))
    storage.insert_question(Question(run_id="r-old", number=1, content="旧题",
                                     question_type="choice", status="success"))
    storage.insert_question(Question(run_id="r-new", number=1, content="新题",
                                     question_type="judgment", status="failed"))
    storage.insert_screenshot(Screenshot(run_id="r-old", round=1, question_number=1,
                                         screenshot_time="t1", file_path="a.png"))
    storage.insert_screenshot(Screenshot(run_id="r-new", round=2, question_number=1,
                                         screenshot_time="t2", file_path="b.png"))
    storage.insert_error(ErrorRecord(error_id="e1", occur_time="t3", run_id="r-new",
                                     round=1, question_number=1, error_type="timeout"))

    per_run_calls: list[str] = []
    monkeypatch.setattr(storage, "get_screenshots", lambda rid: (
        per_run_calls.append(rid) or []
    ))
    batch_calls: list[str] = []
    for name in ("get_questions_by_run_ids", "get_screenshots_by_run_ids",
                 "get_errors_by_run_ids"):
        original = getattr(storage, name)

        def _wrap(*args, _name=name, _original=original, **kwargs):
            batch_calls.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(storage, name, _wrap)

    updates: list[bool] = []
    orig_set_updates = mw_module.QTreeWidget.setUpdatesEnabled

    def _spy_set_updates(self, enabled):
        updates.append(enabled)
        return orig_set_updates(self, enabled)

    monkeypatch.setattr(mw_module.QTreeWidget, "setUpdatesEnabled", _spy_set_updates)

    window.refresh_history()

    assert per_run_calls == []                        # 绝不逐 run 调用 get_screenshots
    assert batch_calls == [
        "get_questions_by_run_ids", "get_screenshots_by_run_ids", "get_errors_by_run_ids"
    ]
    assert updates == [False, True]                   # 重建包裹且 finally 恢复
    assert window.history_tree.updatesEnabled() is True
    assert window.history_tree.topLevelItemCount() == 2
    assert window.history_tree.topLevelItem(0).text(0) == "r-new"
    assert window.history_tree.topLevelItem(0).isExpanded() is True
    assert window.history_tree.topLevelItem(1).isExpanded() is False
    new_run = window.history_tree.topLevelItem(0)
    assert new_run.childCount() == 2                  # 1 题 + 1 错误
    assert new_run.child(0).childCount() == 1
    assert "第 2 轮截图" in new_run.child(0).child(0).text(0)
    assert "错误：timeout" in new_run.child(1).text(0)


# ---------- C9：_TestLicenseThread 生命周期 ----------

def test_test_license_thread_has_no_parent_and_queued_delivery(tmp_path, monkeypatch, qapp):
    """C9：线程无 parent；resultReady 用 QueuedConnection 投递到主线程。"""
    window = _make_window(tmp_path, monkeypatch)
    window.license_key_edit.setText(TEST_LICENSE)
    release = threading.Event()
    entered = threading.Event()

    async def slow_health(service_url):
        entered.set()
        await asyncio.to_thread(release.wait, 3)
        return True, "服务连接正常"

    monkeypatch.setattr(mw_module.service_client, "check_service_health", slow_health)
    window._on_test_connection()
    thread = window._test_thread
    assert isinstance(thread, mw_module._TestLicenseThread)
    assert thread.parent() is None
    assert entered.wait(2)
    assert thread.isRunning()

    slot_threads: list = []
    thread.resultReady.connect(
        lambda ok, msg: slot_threads.append(mw_module.QThread.currentThread())
    )
    release.set()
    assert thread.wait(2000)
    QApplication.instance().processEvents()
    assert slot_threads and slot_threads[0] is QApplication.instance().thread()


def test_close_event_stops_thread_within_200ms_and_warns(tmp_path, monkeypatch, qapp):
    """C9：运行中关闭主窗先 disconnect + requestInterruption，wait(200) 超时记 WARN。"""
    window = _make_window(tmp_path, monkeypatch)
    window.license_key_edit.setText(TEST_LICENSE)
    events: list = []

    class _HangingThread:
        def __init__(self, service_url, license_key, check_health=False, parent=None):
            assert parent is None
            self.resultReady = _FakeSignal()
            self.finished = _FakeSignal()
            self._running = False

            def _on_disconnect():
                events.append("disconnect")
                self.resultReady.slots.clear()

            self.resultReady.disconnect = _on_disconnect

        def start(self):
            self._running = True
            events.append("start")

        def isRunning(self):
            return self._running

        def requestInterruption(self):
            events.append("interrupt")

        def wait(self, ms=0):
            events.append(("wait", ms))
            return False

        def deleteLater(self):
            events.append("deleteLater")

    monkeypatch.setattr(mw_module, "_TestLicenseThread", _HangingThread)
    warns: list[tuple] = []

    class _SpyLogger:
        def warn(self, *args, **kwargs):
            warns.append((args, kwargs))

    monkeypatch.setattr(mw_module, "get_logger", lambda: _SpyLogger())

    window._on_test_connection()
    assert isinstance(window._test_thread, _HangingThread)
    window._quitting = True
    event = QCloseEvent()
    started = time.monotonic()
    window.closeEvent(event)
    elapsed = time.monotonic() - started

    assert event.isAccepted() is True
    assert elapsed < 0.5                                # 绝不 2 秒或无限等待
    assert events == ["start", "disconnect", "interrupt", ("wait", 200)]
    assert len(warns) == 1 and "200ms" in warns[0][0][2]


def test_result_slots_guard_deleted_window(tmp_path, monkeypatch, qapp):
    """C9：槽入口对已销毁 C++ 主窗直接返回，不触碰控件。"""
    window = _make_window(tmp_path, monkeypatch)
    import shiboken6

    shiboken6.delete(window)
    assert mw_module._is_window_alive(window) is False
    mw_module.MainWindow._on_test_license_done(window, True, "ok")
    mw_module.MainWindow._on_test_connection_done(window, True, "ok")


