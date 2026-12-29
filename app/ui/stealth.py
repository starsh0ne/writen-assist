"""单方面隐身：让本窗口不被屏幕共享/截图软件捕获，但本机仍可见。

底层调用 Win32 ``SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)``。
与截图模块的自遮挡规避（临时 ShowWindow/SW_HIDE）是两回事，互不影响。

本模块只用标准库 ctypes/os，零第三方依赖；任何失败都吞掉并返回 False，
绝不把异常抛给 GUI 调用方（隐身失败时界面仍可用，只是状态降级提示）。
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

from ..logging_conf import get_logger

# SetWindowDisplayAffinity 的 affinity 取值（winuser.h）
WDA_NONE = 0x0
WDA_MONITOR = 0x1
WDA_EXCLUDEFROMCAPTURE = 0x11

# 两个窗口共用的状态文案与配色，避免文案/颜色漂移
STEALTH_OK_TEXT = "● 隐身中 · 仅本地可见"
STEALTH_FAIL_TEXT = "⚠ 隐身不可用 · 共享时对方可见"
STATUS_STYLE_OK = "color: #2e7d32; font-weight: bold;"
STATUS_STYLE_FAIL = "color: #d84315; font-weight: bold;"


def _user32():
    """获取 user32；非 Windows 返回 None。

    单独抽出工厂是为了单测注入伪对象（参照 screenshot.py 的 _user32()）。
    异常在此吞掉，避免 DLL 缺失等环境问题在导入/调用期崩溃。
    """
    if os.name != "nt":
        return None
    try:
        return ctypes.windll.user32
    except Exception:  # 含 AttributeError / OSError（user32 不可用）
        return None


def _log_result(ok: bool, reason: str) -> None:
    """按项目日志约定记录一条结果；reason 只含固定枚举或异常类型名，无敏感信息。"""
    get_logger().info(
        "ui", "stealth.apply_stealth",
        "窗口隐身已应用" if ok else "窗口隐身不可用",
        module="ui", status="ok" if ok else "fail",
        extra={"reason": reason},
    )


def apply_stealth(hwnd: int) -> bool:
    """对指定原生窗口句柄应用 WDA_EXCLUDEFROMCAPTURE。

    Args:
        hwnd: 窗口原生句柄（调用方用 ``int(self.winId())`` 取得）。

    Returns:
        True 表示系统已确认隐身生效；任何其它情况返回 False，且不抛异常。
    """
    try:
        user32 = _user32()
    except Exception as exc:
        # 工厂本身也可能抛异常（如注入的伪对象/环境异常），同样吞掉并降级
        _log_result(False, f"exception:{type(exc).__name__}")
        return False
    if user32 is None:
        _log_result(False, "no_user32")
        return False

    try:
        func = user32.SetWindowDisplayAffinity
        # 真实 ctypes 函数指针必须显式声明签名；64 位 HWND 不能当 int 直接传，
        # 否则会被截断。伪对象多为不可写属性的 bound method，故单独 try 容错。
        try:
            func.argtypes = [wintypes.HWND, wintypes.DWORD]
            func.restype = wintypes.BOOL
        except Exception:
            pass
        # 兼容 int 与带 .value 的句柄对象（如 sip.voidptr / HWND）
        hwnd_value = int(hwnd.value) if hasattr(hwnd, "value") else int(hwnd)
        result = func(wintypes.HWND(hwnd_value), WDA_EXCLUDEFROMCAPTURE)
        ok = bool(result)
    except Exception as exc:
        # 不把异常详情写入日志，避免误带敏感信息；只保留异常类型名便于定位
        _log_result(False, f"exception:{type(exc).__name__}")
        return False

    _log_result(ok, "ok" if ok else "call_failed")
    return ok
