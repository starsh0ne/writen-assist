"""Windows 全局热键：Ctrl+Alt+K 跳过截图等待倒计时 / Ctrl+Alt+S 切换截图模式。

设计要点：
- 用 ctypes 调 user32.RegisterHotKey/UnregisterHotKey，默认注册 Ctrl+Alt+K；
  构造参数 vk / hotkey_id 可定制，供第二个实例注册 Ctrl+Alt+S；
- 通过 QAbstractNativeEventFilter 接收 WM_HOTKEY，在 GUI 线程回调 controller；
  两个实例各自安装过滤器，各自只认自己的 hotkey_id；
- 同一物理按键的 WM_HOTKEY 可能在一次事件循环里被重复投递/多个 filter 捕获，
  因此每个实例按时间窗去重，确保一次按键只回调一次；
- 非 Windows / hwnd 无效 / 注册失败一律静默返回 False，不弹窗、不抛异常；
- 纯判断逻辑（hotkey_matches）与消息指针解耦，便于 offscreen 单测。
"""
from __future__ import annotations

import ctypes
import sys
import time

from PySide6.QtCore import QAbstractNativeEventFilter
from PySide6.QtWidgets import QApplication

# Windows API 常量（固定写死，不做配置）
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000  # Vista+，防止长按连发
VK_K = 0x4B
VK_S = 0x53
WM_HOTKEY = 0x0312

HOTKEY_MODIFIERS = MOD_ALT | MOD_CONTROL | MOD_NOREPEAT
HOTKEY_ID = 0x4B4B  # Ctrl+Alt+K 跳过等待，本应用固定热键 id，便于 nativeEventFilter 校验
HOTKEY_ID_MODE = 0x5353  # Ctrl+Alt+S 切换截图模式，独立 id 避免与 K 互相干扰

# 同一物理按键去重窗口（秒）：真机一度出现 2-4ms 内两次 WM_HOTKEY 导致 toggle 相互抵消，
# 150ms 足以吃掉重复投递，又远短于人手连按间隔（通常 >200ms）；模块级常量便于测试调整。
HOTKEY_DEBOUNCE_SECONDS = 0.15

# 模块级开关，便于测试 monkeypatch（不直接读 sys.platform）
_IS_WINDOWS = sys.platform == "win32"

# Qt 在 Windows 上以 MSG* 传递这两种原生事件；其它事件不读指针，避免误读
_NATIVE_MSG_TYPES = {"windows_generic_MSG", "windows_dispatcher_MSG"}
# 低于此地址的指针必定非法；直接 from_address 会触发 Windows 访问违例（Python 无法捕获）
_MIN_VALID_POINTER = 0x10000


class _MSG(ctypes.Structure):
    """与 Windows MSG 内存布局一致的纯 ctypes 结构（跨平台可导入）。"""

    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", ctypes.c_ulong),
        ("pt_x", ctypes.c_long),
        ("pt_y", ctypes.c_long),
        ("lPrivate", ctypes.c_ulong),
    ]


def hotkey_matches(message_id: int, received_id: int, expected_id: int = HOTKEY_ID) -> bool:
    """纯函数：判断一条 native 消息是否为目标 WM_HOTKEY（不碰真实消息指针）。"""
    return int(message_id) == WM_HOTKEY and int(received_id) == int(expected_id)


def _event_type_text(eventType) -> str:
    """把 PySide6 的 eventType（QByteArray/bytes/str/None）统一成文本。"""
    if eventType is None:
        return ""
    if isinstance(eventType, str):
        return eventType
    try:
        raw = eventType.data() if hasattr(eventType, "data") else bytes(eventType)
        return (raw if isinstance(raw, str) else bytes(raw).decode("ascii", "ignore"))
    except Exception:
        return ""


def _read_message(message_ptr: int) -> tuple[int, int]:
    """从 native 消息指针读取 (message, wParam)；仅供 Windows 真实事件使用。"""
    if not message_ptr or int(message_ptr) < _MIN_VALID_POINTER:
        raise ValueError("invalid message pointer")
    msg = _MSG.from_address(int(message_ptr))
    return int(msg.message), int(msg.wParam)


class GlobalHotkey(QAbstractNativeEventFilter):
    """注册/注销 Ctrl+Alt+K，并在 Qt 事件循环中把它转成 callback。"""

    def __init__(self, callback, hwnd: int = 0, vk: int = VK_K, hotkey_id: int = HOTKEY_ID):
        super().__init__()
        self._callback = callback
        self._hwnd = int(hwnd or 0)
        # 默认 VK_K / HOTKEY_ID 时行为与旧版完全一致；双热键实例各自传 vk/hotkey_id
        self._vk = int(vk)
        self._hotkey_id = int(hotkey_id)
        self._registered = False
        self._filter_installed = False
        self._user32 = None
        # 上次真正触发 callback 的单调时间戳；None 表示尚未触发过
        self._last_fire_monotonic: float | None = None

    @property
    def is_registered(self) -> bool:
        return self._registered

    @property
    def hwnd(self) -> int:
        return self._hwnd

    def register(self) -> bool:
        """注册全局热键；失败（被占用/非 Windows/hwnd 无效）返回 False，不抛异常。"""
        if not _IS_WINDOWS or not self._hwnd:
            return False
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.RegisterHotKey.argtypes = [
                ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
            ]
            user32.RegisterHotKey.restype = ctypes.c_int
            ok = user32.RegisterHotKey(
                ctypes.c_void_p(self._hwnd), self._hotkey_id,
                HOTKEY_MODIFIERS, self._vk,
            )
            if not ok:
                return False
            self._user32 = user32
            self._registered = True
            app = QApplication.instance()
            if app is not None:
                app.installNativeEventFilter(self)
                self._filter_installed = True
            return True
        except Exception:
            # 非 Windows 没有 WinDLL；或 ctypes/Qt 状态异常，统一静默降级
            return False

    def unregister(self) -> None:
        """注销热键并移除事件过滤器；幂等，可重复调用。"""
        if not self._registered and not self._filter_installed:
            return
        self._registered = False
        if self._filter_installed:
            self._filter_installed = False
            app = QApplication.instance()
            if app is not None:
                try:
                    app.removeNativeEventFilter(self)
                except Exception:
                    pass
        if self._user32 is not None:
            try:
                self._user32.UnregisterHotKey(
                    ctypes.c_void_p(self._hwnd), self._hotkey_id,
                )
            except Exception:
                pass
            self._user32 = None

    def nativeEventFilter(self, eventType, message, result=None):
        """处理原生事件：命中 WM_HOTKEY + 正确 id 且不在去重窗口内时回调并返回 True。

        PySide6 6.12 的签名为 (self, eventType, message)；保留 result=None
        默认值以兼容旧版 Qt 的 (self, eventType, message, result) 调用。
        窗口内重复消息仍返回 True（消费掉，不再传给其它过滤器），但不触发 callback。
        """
        if not _IS_WINDOWS:
            return False
        et = _event_type_text(eventType)
        if et and et not in _NATIVE_MSG_TYPES:
            return False
        try:
            message_id, received_id = _read_message(int(message))
        except Exception:
            return False
        if not hotkey_matches(message_id, received_id, self._hotkey_id):
            return False
        now = time.monotonic()
        if (
            self._last_fire_monotonic is not None
            and (now - self._last_fire_monotonic) < HOTKEY_DEBOUNCE_SECONDS
        ):
            return True
        self._last_fire_monotonic = now
        try:
            self._callback()
        except Exception:
            # 回调异常不能冒泡进 Qt 原生事件循环
            pass
        return True
