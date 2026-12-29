"""截图自遮挡规避单测：抓图前后隐藏/恢复本进程窗口，异常也必须恢复。

全程 mock，不依赖真实显示器或窗口，也不访问网络。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import screenshot


class _FakeUser32:
    """记录 ShowWindow 调用，模拟隐藏/恢复。"""

    def __init__(self):
        self.calls: list[tuple[int, int]] = []
        self.visible = {101: True, 102: True, 103: False, 104: True}  # 103 本就不可见
        self.iconic = {104: True}  # 104 已最小化

    def IsWindowVisible(self, hwnd):
        return self.visible.get(self._hwnd_value(hwnd), True)

    def IsIconic(self, hwnd):
        return self.iconic.get(self._hwnd_value(hwnd), False)

    @staticmethod
    def _hwnd_value(hwnd):
        # Windows 上 HWND 是指针类型，必须取 .value
        return int(hwnd.value) if hasattr(hwnd, "value") else int(hwnd)

    def GetWindowThreadProcessId(self, hwnd, out):
        out._obj.value = 1000 if self._hwnd_value(hwnd) in (101, 102, 103, 104) else 9999
        return 0

    def EnumWindows(self, callback, _lparam):
        from ctypes import wintypes
        for hwnd in (101, 102, 103, 104, 999):
            callback(wintypes.HWND(hwnd), 0)
        return 1

    def ShowWindow(self, hwnd, cmd):
        h = self._hwnd_value(hwnd)
        self.calls.append((h, cmd))
        # 模拟真实语义：SW_HIDE 立即生效、SW_SHOW 恢复可见
        if cmd == 0:  # SW_HIDE
            self.visible[h] = False
        elif cmd == 5:  # SW_SHOW
            self.visible[h] = True
        return 1


@pytest.fixture
def fake_win32(monkeypatch):
    fake = _FakeUser32()
    monkeypatch.setattr(screenshot.os, "name", "nt")
    # 直接替换模块内的 _user32() 工厂，避免 patch 全局 ctypes.windll 引发的共享状态问题
    monkeypatch.setattr(screenshot, "_user32", lambda: fake)
    monkeypatch.setattr(screenshot, "_REPAINT_SETTLE_SECONDS", 0)
    monkeypatch.setattr(screenshot.os, "getpid", lambda: 1000)
    return fake


def test_only_own_visible_non_minimized_windows_are_hidden(fake_win32):
    """只隐藏本进程可见且未最小化的窗口；其他进程/不可见/最小化窗口不动。"""
    hidden = screenshot.hide_own_windows()
    assert hidden == [101, 102]
    assert fake_win32.calls == [(101, screenshot._SW_HIDE), (102, screenshot._SW_HIDE)]


def test_restore_reverses_hide(fake_win32):
    hidden = screenshot.hide_own_windows()
    screenshot.restore_windows(hidden)
    assert fake_win32.calls == [
        (101, screenshot._SW_HIDE), (102, screenshot._SW_HIDE),
        (101, screenshot._SW_SHOW), (102, screenshot._SW_SHOW),
    ]


def test_windows_restored_on_grab_exception(tmp_path, monkeypatch, fake_win32):
    """抓图过程抛异常时，finally 必须恢复窗口，否则面板会凭空消失。"""
    def _boom(_target):
        raise RuntimeError("grab failed")

    monkeypatch.setattr(screenshot, "_grab_primary_png", _boom)
    ok, reason = screenshot.capture_primary_png(tmp_path / "shot.png")
    assert ok is False and "grab failed" in reason
    assert any(cmd == screenshot._SW_SHOW for _, cmd in fake_win32.calls), "异常后未恢复窗口"


def test_windows_restored_on_normal_capture(tmp_path, monkeypatch, fake_win32):
    """正常截图后窗口也恢复，且隐藏发生在抓图之前。"""
    order: list[str] = []

    def _fake_grab(target):
        order.append("grab")
        assert any(cmd == screenshot._SW_HIDE for _, cmd in fake_win32.calls), "抓图时窗口尚未隐藏"
        target.write_bytes(b"png-data")
        return True, "", 100, 100

    monkeypatch.setattr(screenshot, "_grab_primary_png", _fake_grab)
    ok, reason = screenshot.capture_primary_png(tmp_path / "shot.png")
    assert ok is True and reason == ""
    assert order == ["grab"]
    assert (101, screenshot._SW_SHOW) in fake_win32.calls
    assert (102, screenshot._SW_SHOW) in fake_win32.calls


def test_stuck_window_rehidden_before_grab(tmp_path, monkeypatch):
    """GUI 线程繁忙时第一次 SW_HIDE 可能未生效：确认阶段必须重发隐藏，
    确保抓图那一刻窗口真的不在画面里（回归：截图拍到助手面板）。"""

    class _StubbornUser32(_FakeUser32):
        """每个窗口的第一次 SW_HIDE 都不生效，第二次才真正隐藏。"""

        def __init__(self):
            super().__init__()
            self._hide_attempts: dict[int, int] = {}

        def ShowWindow(self, hwnd, cmd):
            h = self._hwnd_value(hwnd)
            self.calls.append((h, cmd))
            if cmd == screenshot._SW_HIDE:
                self._hide_attempts[h] = self._hide_attempts.get(h, 0) + 1
                if self._hide_attempts[h] >= 2:
                    self.visible[h] = False
            elif cmd == screenshot._SW_SHOW:
                self.visible[h] = True
            return 1

    fake = _StubbornUser32()
    monkeypatch.setattr(screenshot.os, "name", "nt")
    monkeypatch.setattr(screenshot, "_user32", lambda: fake)
    monkeypatch.setattr(screenshot.os, "getpid", lambda: 1000)
    monkeypatch.setattr(screenshot, "_REPAINT_SETTLE_SECONDS", 0)
    monkeypatch.setattr(screenshot, "_HIDE_CONFIRM_STEP_SECONDS", 0)

    def _fake_grab(target):
        # 抓图时刻所有可见窗口必须已经不在画面里
        assert not any(fake.visible[h] for h in (101, 102)), "抓图时窗口仍可见"
        target.write_bytes(b"png-data")
        return True, "", 100, 100

    monkeypatch.setattr(screenshot, "_grab_primary_png", _fake_grab)
    ok, reason = screenshot.capture_primary_png(tmp_path / "shot.png")
    assert ok is True and reason == ""
    # 101/102 都被重发了第二次 SW_HIDE
    assert fake._hide_attempts.get(101) == 2
    assert fake._hide_attempts.get(102) == 2


def test_repaint_settle_seconds_is_one_second():
    """隐藏确认后、截图前保持约 1 秒，防止悬浮窗消失时长被回退。"""
    assert screenshot._REPAINT_SETTLE_SECONDS == 1.0


# ---------- P2-2：截图读取上限 ----------

def test_read_png_base64_over_limit_returns_empty_and_warns(tmp_path, monkeypatch):
    """超过 10 MiB 的截图绝不整文件读入，返回空串并记 WARN。"""
    assert screenshot.MAX_PNG_BYTES == 10 * 1024 * 1024
    warns: list[tuple] = []

    class _SpyLogger:
        def warn(self, *args, **kwargs):
            warns.append((args, kwargs))

    monkeypatch.setattr(screenshot, "get_logger", lambda: _SpyLogger())
    big = tmp_path / "big.png"
    big.write_bytes(b"\x89PNG" + b"0" * screenshot.MAX_PNG_BYTES)
    # 超限文件连打开都不应发生，更不会整文件读入后 base64 编码
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: (_ for _ in ()).throw(
        AssertionError("oversized PNG must not be opened")
    ))
    assert screenshot.read_png_base64(big) == ""
    assert len(warns) == 1
    assert warns[0][0][:3] == (
        "screenshot", "screenshot.read_png_base64", "截图文件超过读取上限，已跳过"
    )
    assert warns[0][1]["extra"]["limit"] == screenshot.MAX_PNG_BYTES


def test_read_png_base64_empty_missing_and_normal(tmp_path):
    """空文件与不存在文件保持原语义；正常小文件按 base64 返回。"""
    assert screenshot.read_png_base64(tmp_path / "missing.png") == ""
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    assert screenshot.read_png_base64(empty) == ""
    small = tmp_path / "small.png"
    small.write_bytes(b"ABC")
    assert screenshot.read_png_base64(small) == "QUJD"
