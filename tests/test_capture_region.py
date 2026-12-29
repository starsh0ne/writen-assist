"""截图区域自定义单测：配置校验、mss 区域抓取、DPI 换算、实时遮罩框选。

全程 mock mss，不依赖真实显示器。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import mss
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QWidget

from app import screenshot
from app.config import AppConfig, ConfigManager
from app.ui import main_window as mw_module
from app.ui import region_selector as rs_module
from app.ui.region_selector import RegionSelector, qt_rect_to_mss_region


# ---------- A1 配置校验 ----------
def test_from_dict_accepts_valid_region():
    region = {"left": 10, "top": 20, "width": 300, "height": 200}
    cfg = AppConfig.from_dict({"capture_region": region})
    assert cfg.capture_region == region
    assert cfg.to_dict()["capture_region"] == region


def test_from_dict_accepts_float_and_coerces_to_int():
    raw = {"left": 10.9, "top": 20.2, "width": 300.8, "height": 200.5}
    assert AppConfig.from_dict({"capture_region": raw}).capture_region == {
        "left": 10, "top": 20, "width": 300, "height": 200,
    }


@pytest.mark.parametrize("bad", [
    None, [], "x", 5, True,
    {"left": 1, "top": 2, "width": 3},          # 缺 height
    {"left": 1, "top": 2, "width": 0, "height": 10},
    {"left": 1, "top": 2, "width": 10, "height": -1},
    {"left": "1", "top": 2, "width": 3, "height": 4},
    {"left": 1, "top": 2, "width": None, "height": 4},
])
def test_from_dict_rejects_invalid_region(bad):
    assert AppConfig.from_dict({"capture_region": bad}).capture_region is None
    assert AppConfig().capture_region is None  # 默认全屏


# ---------- A2 截图区域 ----------
class _FakeImage:
    width = 640
    height = 480
    rgb = b"rgb"
    size = (640, 480)


class _FakeSct:
    def __init__(self):
        self.monitors = [
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
            {"left": 0, "top": 0, "width": 1280, "height": 720},
        ]
        self.grab_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def grab(self, monitor):
        self.grab_calls.append(monitor)
        return _FakeImage()


@pytest.fixture
def fake_mss(monkeypatch):
    fake = _FakeSct()
    monkeypatch.setattr(mss, "mss", lambda: fake)
    monkeypatch.setattr(mss.tools, "to_png", lambda *args, **kwargs: None)
    return fake


def test_grab_with_region_passes_exact_dict(tmp_path, fake_mss):
    region = {"left": 10, "top": 20, "width": 300, "height": 200}
    ok, reason, width, height = screenshot._grab_primary_png(tmp_path / "x.png", region)
    assert ok is True and reason == ""
    assert (width, height) == (640, 480)
    assert fake_mss.grab_calls == [region]


def test_grab_without_region_uses_monitor_1(tmp_path, fake_mss):
    ok, _, _, _ = screenshot._grab_primary_png(tmp_path / "x.png")
    assert ok is True
    assert fake_mss.grab_calls == [fake_mss.monitors[1]]


def test_grab_invalid_region_falls_back_to_fullscreen(tmp_path, fake_mss):
    ok, _, _, _ = screenshot._grab_primary_png(
        tmp_path / "x.png", {"left": 0, "top": 0, "width": 0, "height": 10}
    )
    assert ok is True
    assert fake_mss.grab_calls == [fake_mss.monitors[1]]


# ---------- A3 DPI 换算 ----------
def test_qt_rect_to_mss_region_same_scale():
    vg = QRect(0, 0, 1920, 1080)
    m0 = {"left": 0, "top": 0, "width": 1920, "height": 1080}
    assert qt_rect_to_mss_region(QRect(100, 200, 300, 150), vg, m0) == {
        "left": 100, "top": 200, "width": 300, "height": 150,
    }


def test_qt_rect_to_mss_region_negative_monitor_left():
    """多屏场景：物理宽 3840、逻辑宽 1920（2 倍），monitor0.left 为负。"""
    vg = QRect(0, 0, 1920, 1080)
    m0 = {"left": -1920, "top": 0, "width": 3840, "height": 1080}
    assert qt_rect_to_mss_region(QRect(100, 100, 200, 150), vg, m0) == {
        "left": -1720, "top": 100, "width": 400, "height": 150,
    }


def test_qt_rect_to_mss_region_nonzero_virtual_origin():
    """虚拟桌面逻辑原点非 (0,0) 时仍用相对偏移换算。"""
    vg = QRect(-100, -50, 2000, 1200)
    m0 = {"left": -1920, "top": -1080, "width": 4000, "height": 2160}
    result = qt_rect_to_mss_region(QRect(0, 0, 1000, 600), vg, m0)
    # scale=(2, 1.8)；left=-1920+100*2=-1720，top=-1080+50*1.8=-990
    assert result == {"left": -1720, "top": -990, "width": 2000, "height": 1080}


# ---------- C2 实时遮罩框选（替换已废弃的截图预览方案测试） ----------
@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_region_selector_covers_virtual_desktop(qapp):
    """__init__ 与 show() 后都必须铺满整个虚拟桌面，且不用全屏窗口状态。"""
    virtual_geometry = QGuiApplication.primaryScreen().virtualGeometry()
    selector = RegionSelector()
    assert selector.geometry() == virtual_geometry
    assert not (selector.windowState() & Qt.WindowFullScreen)
    selector.show()
    assert selector.geometry() == virtual_geometry
    assert not (selector.windowState() & Qt.WindowFullScreen)
    selector.close()


def test_region_selector_multi_screen_negative_origin(monkeypatch, qapp):
    """副屏在主屏左侧：局部 (0,0) 平移到全局后换算，left 保持负值。"""
    virtual_geometry = QRect(-1920, 0, 3840, 1080)
    monitor0 = {"left": -1920, "top": 0, "width": 3840, "height": 1080}

    class FakeScreen:
        def virtualGeometry(self):
            return virtual_geometry

    class FakeSct:
        monitors = [monitor0]

        def close(self):
            pass

    monkeypatch.setattr(
        rs_module.QGuiApplication, "primaryScreen", lambda: FakeScreen()
    )
    monkeypatch.setattr(mss, "mss", lambda: FakeSct())

    selector = RegionSelector()
    selector._logical_rect = QRect(0, 0, 100, 100)
    selector._on_confirm()
    assert selector.selected_region == {
        "left": -1920, "top": 0, "width": 100, "height": 100,
    }
    selector.close()


def test_region_selector_has_stays_on_top_and_translucent(qapp):
    selector = RegionSelector()
    flags = selector.windowFlags()
    assert flags & Qt.FramelessWindowHint
    assert flags & Qt.WindowStaysOnTopHint
    assert selector.testAttribute(Qt.WA_TranslucentBackground)
    selector.close()


def test_frame_area_is_demoted_while_selecting(monkeypatch, qapp):
    """置顶悬浮窗在框选期间去掉置顶标志，对话框关闭后恢复原标志。"""
    frame = QWidget()
    frame.setWindowFlags(frame.windowFlags() | Qt.WindowStaysOnTopHint)
    original_flags = frame.windowFlags()
    monkeypatch.setattr(
        QApplication, "topLevelWidgets", staticmethod(lambda: [frame])
    )

    selector = RegionSelector()
    assert not (frame.windowFlags() & Qt.WindowStaysOnTopHint)
    selector.close()
    assert frame.windowFlags() == original_flags
    frame.close()


# ---------- C3 main_window 直连流程（轻量 mock，隔离真实 config.json） ----------
def _make_window(tmp_path: Path, monkeypatch) -> mw_module.MainWindow:
    config_path = tmp_path / "config.json"
    monkeypatch.setattr(mw_module, "ConfigManager", lambda: ConfigManager(config_path))
    return mw_module.MainWindow()


def test_select_region_dialog_persists_without_minimize_or_timer(tmp_path, monkeypatch, qapp):
    """点框选 -> 直接弹实时遮罩 -> 写配置；不最小化、不倒计时。"""
    window = _make_window(tmp_path, monkeypatch)
    region = {"left": 10, "top": 20, "width": 300, "height": 200}
    created = []

    class FakeRegionSelector:
        def __init__(self, parent=None):
            created.append(parent)
            self.selected_region = region
            self.mss_unavailable = False

        def exec(self):
            return 1

    monkeypatch.setattr(mw_module, "RegionSelector", FakeRegionSelector)
    minimized = []
    window.showMinimized = lambda: minimized.append(True)

    window._on_select_region()
    assert created == [window]
    assert minimized == []
    assert not hasattr(mw_module, "_do_region_capture")
    assert window.region_label.text() == "10,20 300x200"
    assert ConfigManager(tmp_path / "config.json").load().capture_region == region
