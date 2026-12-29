"""单方面隐身单测：全程 mock，不访问真实 Win32 API / 显示器 / 网络。

覆盖 stealth.apply_stealth 的各条失败路径、状态文案常量，以及两个窗口
showEvent 的接入与重建场景。offscreen 下绝不实例化真实 QWebEngineView。
"""
from __future__ import annotations

import os
import sys
from ctypes import wintypes
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from app.config import ConfigManager, encrypt_api_key
from app.ui import answer_window as aw_module
from app.ui import main_window as mw_module
from app.ui import stealth
from app.ui.stealth import (
    STEALTH_FAIL_TEXT, STEALTH_OK_TEXT, STATUS_STYLE_FAIL, STATUS_STYLE_OK,
    WDA_EXCLUDEFROMCAPTURE,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


class _FakeUser32:
    """bound method 形态：不可写 argtypes，用于验证签名设置容错。"""

    def __init__(self, result=1):
        self.calls: list[tuple[object, int]] = []
        self.result = result

    def SetWindowDisplayAffinity(self, hwnd, affinity):
        self.calls.append((hwnd, affinity))
        return self.result


class _RaisingUser32:
    def SetWindowDisplayAffinity(self, hwnd, affinity):
        raise RuntimeError("win32 boom")


class _CallableFunc:
    """可写属性的函数替身，用于验证 argtypes/restype 声明。"""

    def __init__(self, result=1):
        self.calls: list[tuple[object, int]] = []
        self.result = result

    def __call__(self, hwnd, affinity):
        self.calls.append((hwnd, affinity))
        return self.result


class _AttrUser32:
    def __init__(self, result=1):
        self.SetWindowDisplayAffinity = _CallableFunc(result)


def _hwnd_value(hwnd) -> int:
    return int(hwnd.value) if hasattr(hwnd, "value") else int(hwnd)


# ---------- _user32 工厂 ----------
def test_user32_returns_none_on_non_windows(monkeypatch):
    monkeypatch.setattr(stealth.os, "name", "posix")
    assert stealth._user32() is None


def test_user32_returns_windll_on_windows(monkeypatch):
    class _Windll:
        user32 = object()

    monkeypatch.setattr(stealth.os, "name", "nt")
    monkeypatch.setattr(stealth.ctypes, "windll", _Windll(), raising=False)
    assert stealth._user32() is _Windll.user32


def test_user32_swallows_windll_error(monkeypatch):
    def _boom(self, name):
        raise OSError("no user32")

    monkeypatch.setattr(stealth.os, "name", "nt")
    monkeypatch.setattr(stealth.ctypes, "windll", _BoomWindll(), raising=False)
    assert stealth._user32() is None


class _BoomWindll:
    def __getattr__(self, name):
        raise OSError("no user32")


# ---------- apply_stealth ----------
def test_apply_stealth_success_with_wrapped_hwnd(monkeypatch):
    fake = _FakeUser32(1)
    monkeypatch.setattr(stealth, "_user32", lambda: fake)

    assert stealth.apply_stealth(12345) is True
    assert len(fake.calls) == 1
    hwnd_arg, affinity = fake.calls[0]
    assert affinity == 0x11 == WDA_EXCLUDEFROMCAPTURE
    assert _hwnd_value(hwnd_arg) == 12345


def test_apply_stealth_declares_ctypes_signature(monkeypatch):
    fake = _AttrUser32(1)
    monkeypatch.setattr(stealth, "_user32", lambda: fake)

    assert stealth.apply_stealth(0xABCD) is True
    func = fake.SetWindowDisplayAffinity
    assert func.argtypes == [wintypes.HWND, wintypes.DWORD]
    assert func.restype is wintypes.BOOL


@pytest.mark.parametrize("result", [0, False, None])
def test_apply_stealth_false_on_zero_result(monkeypatch, result):
    fake = _FakeUser32(result)
    monkeypatch.setattr(stealth, "_user32", lambda: fake)
    assert stealth.apply_stealth(123) is False


def test_apply_stealth_swallows_exception(monkeypatch):
    monkeypatch.setattr(stealth, "_user32", lambda: _RaisingUser32())
    assert stealth.apply_stealth(123) is False  # 不抛出


def test_apply_stealth_false_when_no_user32(monkeypatch):
    monkeypatch.setattr(stealth, "_user32", lambda: None)
    assert stealth.apply_stealth(123) is False


def test_apply_stealth_swallows_user32_factory_exception(monkeypatch):
    """_user32() 自身抛异常也必须吞掉返回 False，绝不外抛。"""
    def _boom():
        raise RuntimeError("user32 boom")

    monkeypatch.setattr(stealth, "_user32", _boom)
    assert stealth.apply_stealth(123) is False


def test_status_texts_are_exact():
    assert STEALTH_FAIL_TEXT == "⚠ 隐身不可用 · 共享时对方可见"
    assert STEALTH_OK_TEXT == "● 隐身中 · 仅本地可见"
    assert STATUS_STYLE_OK != STATUS_STYLE_FAIL  # 两态配色必须可区分


# ---------- 窗口接入 ----------
class _FakePage:
    def setBackgroundColor(self, color):
        self.color = color


class _FakeWebEngineView(QWidget):
    """offscreen 下替代真实 QWebEngineView：只需满足 AnswerWindow 调用面。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._page = _FakePage()
        self.html = ""

    def page(self):
        return self._page

    def setHtml(self, html, base_url=None):
        self.html = html


def _make_window(tmp_path, monkeypatch):
    """复用 test_ui_regression 的隔离配置思路，避免污染真实 config.json。"""
    config_path = tmp_path / "config.json"
    manager = ConfigManager(config_path)
    cfg = manager.load()
    cfg.api_key_encrypted = encrypt_api_key("sk-stealth-test-000000")
    manager.save(cfg)
    monkeypatch.setattr(mw_module, "ConfigManager", lambda: ConfigManager(config_path))
    return mw_module.MainWindow()


def _label(window) -> QLabel:
    label = window.findChild(QLabel, "stealth_label")
    assert label is not None, "状态标签必须带 objectName='stealth_label'"
    return label


def test_answer_window_show_event_applies_stealth(monkeypatch, qapp):
    monkeypatch.setattr(aw_module, "QWebEngineView", _FakeWebEngineView)
    calls: list[int] = []
    monkeypatch.setattr(aw_module, "apply_stealth", lambda hwnd: calls.append(hwnd) or True)

    window = aw_module.AnswerWindow(object())
    window.showEvent(QShowEvent())

    assert len(calls) == 1
    assert _label(window).text() == STEALTH_OK_TEXT
    assert _label(window).styleSheet() == STATUS_STYLE_OK


def test_answer_window_show_event_failure_is_degraded(monkeypatch, qapp):
    monkeypatch.setattr(aw_module, "QWebEngineView", _FakeWebEngineView)
    monkeypatch.setattr(aw_module, "apply_stealth", lambda hwnd: False)

    window = aw_module.AnswerWindow(object())
    window.showEvent(QShowEvent())

    assert _label(window).text() == STEALTH_FAIL_TEXT
    assert _label(window).styleSheet() == STATUS_STYLE_FAIL


def test_answer_window_reapply_on_res_shown(monkeypatch, qapp):
    """模拟 setWindowFlags 重建后再次 show：showEvent 必须重新应用隐身。"""
    monkeypatch.setattr(aw_module, "QWebEngineView", _FakeWebEngineView)
    calls: list[int] = []
    monkeypatch.setattr(aw_module, "apply_stealth", lambda hwnd: calls.append(hwnd) or True)

    window = aw_module.AnswerWindow(object())
    window.showEvent(QShowEvent())
    window.showEvent(QShowEvent())  # 重建后重 show

    assert len(calls) == 2


def test_main_window_show_event_applies_stealth(tmp_path, monkeypatch, qapp):
    window = _make_window(tmp_path, monkeypatch)
    calls: list[int] = []
    monkeypatch.setattr(mw_module, "apply_stealth", lambda hwnd: calls.append(hwnd) or False)

    window.showEvent(QShowEvent())

    assert len(calls) == 1
    assert _label(window).text() == STEALTH_FAIL_TEXT
    assert _label(window).styleSheet() == STATUS_STYLE_FAIL
    # 必须是 statusBar 的 permanent widget，不能被临时消息覆盖
    assert window.statusBar().children().count(_label(window)) == 1


def test_main_window_status_permanent_widget_survives_show_message(tmp_path, monkeypatch, qapp):
    window = _make_window(tmp_path, monkeypatch)
    monkeypatch.setattr(mw_module, "apply_stealth", lambda hwnd: True)
    window.showEvent(QShowEvent())
    window.statusBar().showMessage("任务状态：PROCESSING")

    assert _label(window).text() == STEALTH_OK_TEXT
    assert _label(window).styleSheet() == STATUS_STYLE_OK


def test_main_window_reapply_on_res_shown(tmp_path, monkeypatch, qapp):
    window = _make_window(tmp_path, monkeypatch)
    calls: list[int] = []
    monkeypatch.setattr(mw_module, "apply_stealth", lambda hwnd: calls.append(hwnd) or True)

    window.showEvent(QShowEvent())
    window.showEvent(QShowEvent())

    assert len(calls) == 2
