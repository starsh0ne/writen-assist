"""AI 笔试助手 V1.0 图形界面入口。

运行：python -m app.main
"""

from __future__ import annotations

import os
import sys
import threading

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from .logging_conf import configure_logging, get_logger
from .ui.style import apply_app_style


def _schedule_startup_prune(window) -> None:
    """启动后延迟到事件循环，再在后台守护线程清理过期数据，不阻塞 UI 主线程。"""
    def _work() -> None:
        try:
            window.storage.prune_old_data()
        except Exception as exc:
            get_logger().warn("app", "main._schedule_startup_prune", "启动清理过期数据失败",
                              module="app", status="fail", extra={"error": type(exc).__name__})

    def _launch() -> None:
        threading.Thread(target=_work, name="storage-prune", daemon=True).start()

    QTimer.singleShot(0, _launch)


def main() -> int:
    configure_logging()
    log = get_logger()
    log.info("app", "main.main", "应用启动", module="app", status="start",
             extra={"action": "launch"})
    # WebEngine 透明背景所需的 Chromium 启动参数兜底；setdefault 不覆盖用户设置
    os.environ.setdefault(
        "QTWEBENGINE_CHROMIUM_FLAGS", "--enable-transparent-visuals --disable-gpu"
    )
    app = QApplication(sys.argv)
    app.setApplicationName("AI 笔试助手")
    # 托盘程序：绝不能因最后一个可见窗口（含 Qt.Tool 主窗被模态框连带隐藏）关闭而退出
    app.setQuitOnLastWindowClosed(False)
    apply_app_style(app)
    from .ui.main_window import MainWindow

    window = MainWindow()
    window.show()
    _schedule_startup_prune(window)
    # 托盘与启动空白答案页在窗口 show 之后显式初始化：offscreen 测试直接 new
    # MainWindow，不会走这里，避免无系统托盘/无 WebEngine 环境下崩溃。
    try:
        window.setup_tray()
        window.show_blank_answer_window()
    except Exception as exc:
        log.warn("app", "main.main", "托盘或启动答案页初始化失败，应用继续运行",
                 module="app", status="fail", extra={"error": type(exc).__name__})
    result = app.exec()
    log.info("app", "main.main", "应用退出", module="app", status="success",
             extra={"exit_code": result})
    return result


if __name__ == "__main__":
    sys.exit(main())
