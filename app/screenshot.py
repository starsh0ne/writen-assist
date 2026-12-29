"""主显示器截图模块：仅抓取 monitors[1]，PNG 落盘。

自遮挡规避：抓图前用 Win32 ShowWindow 临时隐藏本进程的可见顶层窗口
（设置面板 + 悬浮答案窗），轮询确认窗口真的不可见后保持约 1 秒再抓图，抓完恢复。
这样 AI 拿到的是纯净题目画面，避免助手面板被当成题干导致识别失败、白耗 token。

与「对屏幕共享/截图软件隐身」有本质区别：
- 本模块只在自己抓图期间隐藏自己的窗口（确认隐藏后约保持 1 秒再恢复）；
- 不使用 SetWindowDisplayAffinity，不改变窗口对外部软件的可捕获性。
"""

from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes
from pathlib import Path

from .logging_conf import get_logger

_SW_HIDE = 0
_SW_SHOW = 5
# SW_HIDE 对其它线程创建的窗口是异步生效的：请求发给窗口所属的 GUI 线程，
# GUI 线程空闲时才能处理，DWM 还要完成一次合成。盲等固定毫秒在 GUI 忙或
# 机器慢时会把还没消失的助手窗口拍进截图，所以必须「确认已不可见」再抓图。
_HIDE_CONFIRM_TIMEOUT_SECONDS = 0.40  # 确认隐藏的最长等待，超时放弃避免卡死任务线程
_HIDE_CONFIRM_STEP_SECONDS = 0.02     # 轮询间隔
_REPAINT_SETTLE_SECONDS = 1.0         # 全部确认隐藏后、截图前的等待，即悬浮窗"消失"的可见时长（约 1 秒）
# P2-2：截图读取上限，超过则跳过并记 WARN，绝不整文件读入再 base64 编码
MAX_PNG_BYTES = 10 * 1024 * 1024


def _hwnd_value(hwnd) -> int:
    """兼容 EnumWindows 回调的两种句柄形态：int 或带 .value 的指针对象。"""
    return int(hwnd.value) if hasattr(hwnd, "value") else int(hwnd)


def _user32():
    """获取 user32；单独抽出便于单测注入伪对象。"""
    return ctypes.windll.user32


def _own_visible_top_level_hwnds() -> list[int]:
    """枚举本进程可见且未最小化的顶层窗口句柄（含主面板与悬浮窗）。"""
    if os.name != "nt":
        return []
    user32 = _user32()
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    current_pid = os.getpid()
    found: list[int] = []

    def _visit(hwnd, _lparam):
        proc_id = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value != current_pid:
            return True
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True  # 已隐藏或已最小化的窗口本就不遮挡截图
        found.append(_hwnd_value(hwnd))
        return True

    user32.EnumWindows(callback_type(_visit), 0)
    return found


def hide_own_windows() -> list[int]:
    """隐藏本进程所有可见顶层窗口，返回被隐藏的句柄列表（供恢复用）。"""
    hwnds = _own_visible_top_level_hwnds()
    if not hwnds:
        return []
    user32 = _user32()
    for hwnd in hwnds:
        try:
            user32.ShowWindow(wintypes.HWND(hwnd), _SW_HIDE)
        except Exception:
            # 单个窗口隐藏失败不能阻断截图，后续只恢复成功的部分
            pass
    return hwnds


def restore_windows(hwnds: list[int]) -> None:
    """恢复此前隐藏的窗口；窗口已关闭等异常情况静默忽略。"""
    if not hwnds or os.name != "nt":
        return
    user32 = _user32()
    for hwnd in hwnds:
        try:
            user32.ShowWindow(wintypes.HWND(hwnd), _SW_SHOW)
        except Exception:
            pass


def _confirm_all_hidden(hwnds: list[int]) -> None:
    """确认每个窗口都已不可见；仍未生效的重发 SW_HIDE，直到超时。

    ShowWindow 对其它线程创建的窗口是异步生效的，GUI 线程繁忙时
    一次调用可能不立即生效。这里轮询确认，确保抓图那一刻
    窗口真的不在画面里；超时则记 WARN 后放行，不卡死任务线程。
    """
    if not hwnds or os.name != "nt":
        return
    user32 = _user32()
    deadline = time.monotonic() + _HIDE_CONFIRM_TIMEOUT_SECONDS
    while True:
        still_visible = [
            h for h in hwnds if user32.IsWindowVisible(wintypes.HWND(h))
        ]
        if not still_visible or time.monotonic() >= deadline:
            if still_visible:
                get_logger().warn(
                    "screenshot", "screenshot._confirm_all_hidden",
                    "部分窗口确认隐藏超时，可能仍出现在截图中",
                    module="screenshot", status="warn",
                    extra={"windows": len(still_visible)},
                )
            return
        for hwnd in still_visible:
            try:
                user32.ShowWindow(wintypes.HWND(hwnd), _SW_HIDE)
            except Exception:
                pass
        time.sleep(_HIDE_CONFIRM_STEP_SECONDS)


def _normalize_region(region) -> dict[str, int] | None:
    """校验自定义截图区域；含四键且 width/height>0 时转为 int dict，否则 None。"""
    if not isinstance(region, dict):
        return None
    keys = ("left", "top", "width", "height")
    try:
        if not all(k in region for k in keys):
            return None
        if any(isinstance(region[k], bool) or not isinstance(region[k], (int, float)) for k in keys):
            return None
        if float(region["width"]) <= 0 or float(region["height"]) <= 0:
            return None
        return {k: int(region[k]) for k in keys}
    except (TypeError, ValueError, OverflowError):
        return None


def _grab_primary_png(target: Path, region=None) -> tuple[bool, str, int, int]:
    """实际抓主显示器并落盘；提取为独立函数便于单测注入异常。

    region 为合法 dict 时按指定物理区域抓取，否则保持 monitors[1] 全屏逻辑。
    :return: (是否成功, 失败原因, 宽度, 高度)
    """
    import mss  # 延迟导入，便于无显示环境下单测其它模块

    log = get_logger()
    with mss.mss() as sct:
        monitors = sct.monitors
        if len(monitors) < 2:
            return False, "未检测到主显示器（monitors[1] 不存在）", 0, 0
        grab_target = monitors[1]  # 默认只截主显示器，不拼接其他显示器
        source = "monitor"
        if region is not None:
            normalized = _normalize_region(region)
            if normalized is None:
                log.warn("screenshot", "screenshot._grab_primary_png",
                         "自定义截图区域非法，已回退全屏", module="screenshot", status="warn",
                         extra={"region_source": "monitor", "region": str(region)[:200]})
            else:
                grab_target = normalized
                source = "custom_region"
        log.info("screenshot", "screenshot._grab_primary_png", "截图区域已确定",
                 module="screenshot", status="ok", extra={"region_source": source})
        img = sct.grab(grab_target)
        if img.width <= 0 or img.height <= 0:
            return False, "截图尺寸为空", 0, 0
        mss.tools.to_png(img.rgb, img.size, output=str(target))
    return True, "", img.width, img.height


def capture_primary_png(path: str | Path, region=None) -> tuple[bool, str]:
    """截取主显示器并保存为 PNG。

    抓图前后临时隐藏/恢复本进程窗口，避免助手面板遮挡题目。
    region 为 None 时保持全屏行为；合法 dict 时按自定义区域抓取。
    :return: (是否成功, 失败原因；成功时为空字符串)
    """
    target = Path(path)
    log = get_logger()
    location = "screenshot.capture_primary_png"
    hidden: list[int] = []
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        hidden = hide_own_windows()
        if hidden:
            # 轮询确认窗口已真正不可见（必要时重发 SW_HIDE），
            # 再给 DWM 一点时间完成合成，避免首帧仍带助手窗口
            _confirm_all_hidden(hidden)
            time.sleep(_REPAINT_SETTLE_SECONDS)

        # region 为空时保持单参调用，兼容把 _grab_primary_png
        # monkeypatch 成单参数 lambda 的既有测试
        if region is None:
            ok, reason, width, height = _grab_primary_png(target)
        else:
            ok, reason, width, height = _grab_primary_png(target, region)
        if not ok:
            log.warn("screenshot", location, reason, module="screenshot", status="fail")
            return False, reason
        if not target.exists() or target.stat().st_size == 0:
            log.warn("screenshot", location, "截图文件为空", module="screenshot", status="fail")
            return False, "截图文件为空"
        log.info("screenshot", location, "截图成功", module="screenshot", status="success",
                 extra={"width": width, "height": height,
                        "bytes": target.stat().st_size, "monitor": 1,
                        "windows_hidden": len(hidden)})
        return True, ""
    except Exception as exc:
        log.exception("screenshot", location, "截图异常", exc=exc,
                      module="screenshot", status="fail")
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        # 无论成功、失败还是抓图抛异常，都必须恢复窗口，
        # 否则用户会看到助手面板凭空消失
        restore_windows(hidden)


def read_png_base64(path: str | Path) -> str:
    """读取截图字节的 base64 字符串；不存在、为空或超过 10 MiB 时返回空串。"""
    import base64

    p = Path(path)
    if not p.exists():
        return ""
    if p.stat().st_size > MAX_PNG_BYTES:
        get_logger().warn(
            "screenshot", "screenshot.read_png_base64",
            "截图文件超过读取上限，已跳过",
            module="screenshot", status="warn",
            extra={"bytes": p.stat().st_size, "limit": MAX_PNG_BYTES},
        )
        return ""
    # 有界读取：即使 stat 与 read 之间文件增长，也绝不读入超过上限的内容
    with p.open("rb") as f:
        data = f.read(MAX_PNG_BYTES + 1)
    if len(data) > MAX_PNG_BYTES:
        get_logger().warn(
            "screenshot", "screenshot.read_png_base64",
            "截图文件超过读取上限，已跳过",
            module="screenshot", status="warn",
            extra={"bytes": len(data), "limit": MAX_PNG_BYTES},
        )
        return ""
    if not data:
        return ""
    return base64.b64encode(data).decode("ascii")
