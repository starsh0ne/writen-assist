"""悬浮答案窗：无边框置顶窗口 + 自绘标题栏，QWebEngineView 本地渲染 Markdown/KaTeX。"""

from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QAction
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QLabel, QMainWindow, QToolBar, QApplication, QSizeGrip,
)

from ..models import AnswerView
from ..storage import Storage
from . import stealth
from .stealth import (
    STEALTH_FAIL_TEXT, STEALTH_OK_TEXT, STATUS_STYLE_FAIL, STATUS_STYLE_OK,
)


def apply_stealth(hwnd: int) -> bool:
    """代理调用 stealth.apply_stealth，便于测试 patch 本模块或 stealth 模块。"""
    return stealth.apply_stealth(hwnd)


RESOURCES_DIR = Path(__file__).resolve().parent.parent / "resources"
TEMPLATE_PATH = RESOURCES_DIR / "template.html"


class AnswerWindow(QMainWindow):
    """无边框置顶答案窗：工具栏充当自绘标题栏，支持拖动/缩放/关闭。"""

    def __init__(self, storage: Storage, parent=None):
        super().__init__(parent)
        self.storage = storage
        self._view: AnswerView | None = None
        self._collapsed = False
        self._normal_size = (660, 540)
        self._dragging = False
        self._drag_offset = None

        self.setWindowTitle("AI 笔试助手 - 答案")
        # Windows 上 WA_TranslucentBackground 必须与 FramelessWindowHint 配套，
        # 否则原生窗口仍按不透明处理（白底）；置顶标志一并保留。
        # Qt.Tool 让答案窗不进任务栏（置顶/透明保持不变）；Windows 上 Tool 无系统最小化按钮，
        # 因此在工具栏自绘「隐藏」动作，由用户单独收起答案窗（不与设置面板联动）。
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
        # 窗口级透明：让 HTML 的 rgba 背景真正透视到下层窗口文字，
        # 仅 WebEngine page 透明不够，QMainWindow 自身必须允许 alpha 通道
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(*self._normal_size)

        toolbar = QToolBar("工具栏", self)
        self.toolbar = toolbar
        toolbar.setMovable(False)
        # 工具栏背景透明，避免系统默认底色遮挡下层页面
        toolbar.setStyleSheet("QToolBar { background: transparent; border: 0; }")
        self.addToolBar(toolbar)

        self._toggle_action = QAction("收起", self)
        self._toggle_action.triggered.connect(self.toggle_collapse)
        toolbar.addAction(self._toggle_action)

        copy_action = QAction("复制答案", self)
        copy_action.triggered.connect(self.copy_answer)
        toolbar.addAction(copy_action)

        # Qt.Tool 在 Windows 上标题栏没有最小化按钮；自绘「隐藏」让答案窗可单独收起。
        minimize_action = QAction("隐藏", self)
        minimize_action.triggered.connect(self.hide)
        toolbar.addAction(minimize_action)

        close_action = QAction("关闭", self)
        close_action.triggered.connect(self.close)
        toolbar.addAction(close_action)

        # 隐身状态：未确认前先按降级显示，showEvent 会立刻刷新
        self.stealth_label = QLabel(STEALTH_FAIL_TEXT, self)
        self.stealth_label.setObjectName("stealth_label")
        self.stealth_label.setStyleSheet(STATUS_STYLE_FAIL)
        toolbar.addWidget(self.stealth_label)

        self.web_view = QWebEngineView(self)
        # WebEngine 透明链：page 背景、view 自身属性与样式必须同时透明，
        # 否则 page 透明但 view 仍绘制白底，窗口整体依然不透视。
        self.web_view.setAttribute(Qt.WA_TranslucentBackground, True)
        self.web_view.setStyleSheet("background: transparent;")
        self.web_view.page().setBackgroundColor(Qt.transparent)
        self.setCentralWidget(self.web_view)

        # 无边框后系统不再提供缩放手柄，右下角自绘一个 QSizeGrip。
        # 作为主窗口的直接子控件，不参与 central widget 布局。
        self._size_grip = QSizeGrip(self)
        self._size_grip.raise_()

        self._render(AnswerView(
            number=0, question_type="unknown", answer="", explanation="",
            status="pending", screenshot_time="", ai_complete_time="",
        ))

    # ---------- 无边框窗口：自绘标题栏拖动 / 右下角缩放 ----------
    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # resize() 在构造期先于 QSizeGrip 创建，Qt 可能把 resizeEvent 排到 show 时才投递
        grip = getattr(self, "_size_grip", None)
        if grip is not None:
            grip.move(self.width() - grip.width(), self.height() - grip.height())

    def mousePressEvent(self, event) -> None:
        """只在工具栏（事实上的标题栏）区域启动拖动，web_view 内的文本/链接照常可交互。"""
        pos = event.position().toPoint()
        if event.button() == Qt.LeftButton and self.toolbar.geometry().contains(pos):
            self._dragging = True
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging and self._drag_offset is not None:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._dragging = False
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    # ---------- 窗口显示 ----------
    def refresh_stealth(self) -> bool:
        """重新应用隐身并刷新状态标签；showEvent 与托盘/外部显式刷新共用。

        加 Qt.Tool 会重建 HWND，showEvent 重触发即自动重应用；独立方法供外部
        在窗口已经 show 的情况下显式刷新，行为与原 showEvent 内联逻辑一致。
        """
        ok = apply_stealth(int(self.winId()))
        self.stealth_label.setText(STEALTH_OK_TEXT if ok else STEALTH_FAIL_TEXT)
        self.stealth_label.setStyleSheet(STATUS_STYLE_OK if ok else STATUS_STYLE_FAIL)
        return ok

    def showEvent(self, event) -> None:
        """每次重新 show 都重新应用隐身。

        setWindowFlags 会销毁并重建原生窗口（HWND 变化），Qt 随后再次触发
        showEvent，因此隐身在重建后自动重新应用，无需双击切换等额外逻辑。
        """
        super().showEvent(event)
        self.refresh_stealth()

    # ---------- 对外接口 ----------
    def show_answer(self, view: AnswerView) -> None:
        self._view = view
        if self._collapsed:  # 新答案到来时自动展开，确保可见
            self.toggle_collapse()
        self._render(view)
        self.show()
        self.raise_()
        self.activateWindow()

    def current_answer(self) -> str:
        return self._view.answer if self._view else ""

    # ---------- 工具栏动作 ----------
    def toggle_collapse(self) -> None:
        if self._collapsed:
            self._collapsed = False
            self.web_view.show()
            self.resize(*self._normal_size)
            self._toggle_action.setText("收起")
        else:
            self._collapsed = True
            self._normal_size = (self.width(), self.height())
            self.web_view.hide()
            self.resize(self.width(), 96)
            self._toggle_action.setText("展开")

    def copy_answer(self) -> None:
        answer = self.current_answer()
        if answer:
            QApplication.clipboard().setText(answer)

    # ---------- 渲染 ----------
    def _render(self, view: AnswerView) -> None:
        """动态文本先 JSON 序列化并将 '<' 转义，防止 </script> 注入；
        JS 侧元数据用 textContent，Markdown 原始 HTML 被禁用。"""
        try:
            payload = {
                "number": f"{view.number:03d}" if view.number else "—",
                "question_type": view.question_type,
                "answer": view.answer,
                "explanation": view.explanation,
                "status": view.status,
                "screenshot_time": view.screenshot_time,
                "ai_complete_time": view.ai_complete_time,
                "content": view.content,
                "screen_number": view.screen_number,
                "is_duplicate": view.is_duplicate,
                "repeat_count": view.repeat_count,
                "uncertain_flag": view.uncertain_flag,
            }
            serialized = json.dumps(payload, ensure_ascii=False, default=str)
        except Exception:
            serialized = "{}"
        # JSON 中的 < > & 转为 unicode 转义：JSON.parse 会还原原文，
        # 但浏览器不会把 </script> 当作标签闭合，彻底阻断脚本注入
        safe_payload = (
            serialized.replace("&", "\\u0026")
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
        )
        try:
            template = TEMPLATE_PATH.read_text(encoding="utf-8")
        except OSError:
            template = "<html><body>答案模板缺失</body></html>"
        page = template.replace("__PAYLOAD__", safe_payload)
        self.web_view.setHtml(page, QUrl.fromLocalFile(str(RESOURCES_DIR / "template.html")))
