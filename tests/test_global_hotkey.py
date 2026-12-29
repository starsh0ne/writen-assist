"""全局热键模块单测：常量、纯判断逻辑、nativeEventFilter、注册/注销降级。

全程 offscreen/纯 Python 语义，不依赖真实 Windows 消息队列；
用 monkeypatch 替换平台开关与 user32，保证在任何平台可跑。
"""
from __future__ import annotations

import ctypes
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from app import global_hotkey as gh


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeFunc:
    """替代 ctypes 函数对象：可写 argtypes/restype，记录调用参数。"""

    def __init__(self, result):
        self.result = result
        self.argtypes = None
        self.restype = None
        self.calls: list = []

    def __call__(self, *args):
        self.calls.append(args)
        return self.result


class _FakeUser32:
    def __init__(self, register_ok=1):
        self.RegisterHotKey = _FakeFunc(register_ok)
        self.UnregisterHotKey = _FakeFunc(1)


def _make_msg(message: int, wparam: int):
    """构造 MSG 结构；调用方须保持返回对象存活，再取 addressof。"""
    msg = gh._MSG()
    msg.message = message
    msg.wParam = wparam
    return msg


def _fake_user32(monkeypatch, register_ok=1) -> _FakeUser32:
    fake = _FakeUser32(register_ok)
    monkeypatch.setattr(gh, "_IS_WINDOWS", True)
    monkeypatch.setattr(gh.ctypes, "WinDLL", lambda name, **kwargs: fake, raising=False)
    return fake


class _FakeClock:
    """可控假时钟：替换 gh.time.monotonic，不真的 sleep。"""

    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _fake_clock(monkeypatch, now: float = 1000.0) -> _FakeClock:
    clock = _FakeClock(now)
    monkeypatch.setattr(gh.time, "monotonic", clock)
    return clock


# ---------- 1. 常量 ----------
def test_modifier_and_vk_constants():
    assert gh.MOD_ALT == 0x0001
    assert gh.MOD_CONTROL == 0x0002
    assert gh.MOD_NOREPEAT == 0x4000
    assert gh.VK_K == 0x4B
    assert gh.WM_HOTKEY == 0x0312
    assert gh.HOTKEY_MODIFIERS == gh.MOD_ALT | gh.MOD_CONTROL | gh.MOD_NOREPEAT
    assert gh.HOTKEY_MODIFIERS == 0x4003


# ---------- 2. 纯判断逻辑 ----------
def test_hotkey_matches_pure_function():
    assert gh.hotkey_matches(gh.WM_HOTKEY, gh.HOTKEY_ID) is True
    assert gh.hotkey_matches(gh.WM_HOTKEY, gh.HOTKEY_ID + 1) is False
    assert gh.hotkey_matches(gh.WM_HOTKEY + 1, gh.HOTKEY_ID) is False
    assert gh.hotkey_matches(gh.WM_HOTKEY, 7, 7) is True
    assert gh.hotkey_matches(gh.WM_HOTKEY, 7, 8) is False


# ---------- 3. nativeEventFilter ----------
def test_native_event_filter_calls_callback_only_on_target_hotkey(monkeypatch):
    clock = _fake_clock(monkeypatch)
    monkeypatch.setattr(gh, "_IS_WINDOWS", True)
    calls = []
    hotkey = gh.GlobalHotkey(lambda: calls.append(1), hwnd=12345)

    good = _make_msg(gh.WM_HOTKEY, gh.HOTKEY_ID)
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(good)) is True
    assert calls == [1]

    wrong_id = _make_msg(gh.WM_HOTKEY, gh.HOTKEY_ID + 1)
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(wrong_id)) is False

    wrong_msg = _make_msg(gh.WM_HOTKEY + 1, gh.HOTKEY_ID)
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(wrong_msg)) is False

    # 其它 eventType 不读指针：即使指向正确消息也忽略
    assert hotkey.nativeEventFilter(b"some_other_event", ctypes.addressof(good)) is False
    assert calls == [1]  # 全程只命中一次

    # 兼容旧签名：显式传 result 参数；先推进假时钟越过去重窗口，模拟两次独立按键
    clock.advance(gh.HOTKEY_DEBOUNCE_SECONDS + 0.01)
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(good), 0) is True
    assert calls == [1, 1]


def test_native_event_filter_non_windows_and_bad_pointer(monkeypatch):
    monkeypatch.setattr(gh, "_IS_WINDOWS", False)
    calls = []
    hotkey = gh.GlobalHotkey(lambda: calls.append(1), hwnd=1)
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", 0) is False
    assert calls == []

    # 恢复 Windows 语义但指针为 0 / 非法：不能抛异常
    monkeypatch.setattr(gh, "_IS_WINDOWS", True)
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", 0) is False
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", 1) is False
    assert calls == []


# ---------- 4. register / unregister 降级 ----------
def test_register_fails_on_non_windows_or_zero_hwnd(monkeypatch):
    monkeypatch.setattr(gh, "_IS_WINDOWS", False)
    assert gh.GlobalHotkey(lambda: None, hwnd=12345).register() is False

    monkeypatch.setattr(gh, "_IS_WINDOWS", True)
    zero = gh.GlobalHotkey(lambda: None, hwnd=0)
    assert zero.register() is False
    assert zero.is_registered is False


def test_register_failure_when_user32_returns_failure(monkeypatch):
    fake = _fake_user32(monkeypatch, register_ok=0)
    hotkey = gh.GlobalHotkey(lambda: None, hwnd=999)
    assert hotkey.register() is False
    assert hotkey.is_registered is False
    assert len(fake.RegisterHotKey.calls) == 1


def test_register_success_with_fake_user32(monkeypatch, qapp):
    fake = _fake_user32(monkeypatch, register_ok=1)
    hotkey = gh.GlobalHotkey(lambda: None, hwnd=999)
    assert hotkey.register() is True
    assert hotkey.is_registered is True
    assert hotkey.hwnd == 999
    args = fake.RegisterHotKey.calls[0]
    assert args[0].value == 999
    assert int(args[1]) == gh.HOTKEY_ID
    assert int(args[2]) == gh.HOTKEY_MODIFIERS
    assert int(args[3]) == gh.VK_K
    assert hotkey._filter_installed is True


def test_unregister_is_idempotent(monkeypatch, qapp):
    fake = _fake_user32(monkeypatch, register_ok=1)
    hotkey = gh.GlobalHotkey(lambda: None, hwnd=999)
    assert hotkey.register() is True
    hotkey.unregister()
    hotkey.unregister()
    hotkey.unregister()
    assert len(fake.UnregisterHotKey.calls) == 1
    assert hotkey.is_registered is False
    assert hotkey._filter_installed is False

    # 从未注册的实例也可安全重复 unregister
    never = gh.GlobalHotkey(lambda: None, hwnd=0)
    never.unregister()
    never.unregister()


# ---------- 5. 双热键：Ctrl+Alt+S 切换模式 ----------
def test_new_mode_hotkey_constants():
    assert gh.VK_S == 0x53
    assert gh.HOTKEY_ID_MODE == 0x5353
    assert gh.HOTKEY_ID_MODE != gh.HOTKEY_ID
    assert gh.VK_S != gh.VK_K


def test_custom_vk_and_id_register(monkeypatch, qapp):
    """自定义 vk/id 实例：注册参数正确，nativeEventFilter 只认自己的 id。"""
    fake = _fake_user32(monkeypatch, register_ok=1)
    calls: list[str] = []
    hotkey = gh.GlobalHotkey(
        lambda: calls.append("mode"), hwnd=999,
        vk=gh.VK_S, hotkey_id=gh.HOTKEY_ID_MODE,
    )
    assert hotkey.register() is True

    args = fake.RegisterHotKey.calls[0]
    assert args[0].value == 999
    assert int(args[1]) == gh.HOTKEY_ID_MODE
    assert int(args[2]) == gh.HOTKEY_MODIFIERS
    assert int(args[3]) == gh.VK_S

    # 自己的 id 命中回调；旧 K 的 id 不命中，两个实例互不干扰
    good = _make_msg(gh.WM_HOTKEY, gh.HOTKEY_ID_MODE)
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(good)) is True
    assert calls == ["mode"]
    old = _make_msg(gh.WM_HOTKEY, gh.HOTKEY_ID)
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(old)) is False
    assert calls == ["mode"]

    # 注销也用自定义 id
    hotkey.unregister()
    uargs = fake.UnregisterHotKey.calls[0]
    assert int(uargs[1]) == gh.HOTKEY_ID_MODE


# ---------- 6. 真机 bug 回归：同一物理按键重复消息去重 ----------
def test_duplicate_hotkey_fires_once(monkeypatch, qapp):
    """2-4ms 内重复 WM_HOTKEY 只回调一次；超过去重窗口的独立按键再次触发。"""
    clock = _fake_clock(monkeypatch)
    fake = _fake_user32(monkeypatch, register_ok=1)
    calls: list[str] = []
    hotkey = gh.GlobalHotkey(lambda: calls.append("fire"), hwnd=999)
    assert hotkey.register() is True
    assert len(fake.RegisterHotKey.calls) == 1  # 单键只注册一次

    good = _make_msg(gh.WM_HOTKEY, gh.HOTKEY_ID)
    ptr = ctypes.addressof(good)
    assert gh.HOTKEY_DEBOUNCE_SECONDS == 0.15

    # 第一次命中：立即回调
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", ptr) is True
    assert calls == ["fire"]

    # 模拟真机 3ms 后的重复投递：消费消息但不回调
    clock.advance(0.003)
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", ptr) is True
    assert calls == ["fire"]

    # 仍在窗口内（149ms）：继续抑制
    clock.advance(0.146)
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", ptr) is True
    assert calls == ["fire"]

    # 超过去重窗口（151ms）：独立按键正常触发
    clock.advance(0.002)
    assert hotkey.nativeEventFilter(b"windows_generic_MSG", ptr) is True
    assert calls == ["fire", "fire"]

    hotkey.unregister()
