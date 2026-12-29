"""截图区域框选对话框（配置阶段使用）。

实时屏幕框选：覆盖整个虚拟桌面的半透明遮罩上直接用鼠标拖拽，所见即所得；
确认时把窗口内局部坐标换算成 mss 物理像素区域，交给调用方持久化。

qt_rect_to_mss_region 是历史纯函数，签名与行为完全不变（既有单测依赖）。
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QWidget,
)

MIN_SELECTION = 100  # 逻辑像素下的最小选区边长


def qt_rect_to_mss_region(logical_rect, virtual_geometry, mss_monitor0) -> dict[str, int]:
    """把 Qt 逻辑坐标矩形换算为 mss 物理像素区域。

    :param logical_rect: 具有 x()/y()/width()/height() 的对象（通常为 QRect）
    :param virtual_geometry: Qt 虚拟桌面逻辑边界（QRect）
    :param mss_monitor0: mss.mss().monitors[0]，含 left/top/width/height
    :return: {"left": int, "top": int, "width": int, "height": int}（物理像素）
    """
    logical_w = float(virtual_geometry.width())
    logical_h = float(virtual_geometry.height())
    physical_w = float(mss_monitor0["width"])
    physical_h = float(mss_monitor0["height"])
    if logical_w <= 0 or logical_h <= 0 or physical_w <= 0 or physical_h <= 0:
        raise ValueError("无效的逻辑或物理桌面尺寸")

    scale_x = physical_w / logical_w
    scale_y = physical_h / logical_h
    left = int(mss_monitor0["left"]) + round(
        (logical_rect.x() - virtual_geometry.x()) * scale_x
    )
    top = int(mss_monitor0["top"]) + round(
        (logical_rect.y() - virtual_geometry.y()) * scale_y
    )
    width = max(1, round(logical_rect.width() * scale_x))
    height = max(1, round(logical_rect.height() * scale_y))
    return {"left": int(left), "top": int(top), "width": int(width), "height": int(height)}


# ---------- 置顶悬浮窗压制（真机遮挡缺陷修复） ----------
def _iter_topmost_windows(selector=None):
    """迭代当前置顶的顶层窗口（排除 selector 自身）。"""
    if QApplication.instance() is None:
        return
    for widget in QApplication.topLevelWidgets():
        if widget is selector:
            continue
        if widget.windowFlags() & Qt.WindowStaysOnTopHint:
            yield widget


def _demote_topmost(selector=None) -> list[tuple]:
    """临时去掉其它置顶窗的置顶标志，返回可逆记录。

    Windows 上 topmost 窗口永远压在非 topmost 窗口之上，lower() 无效，
    必须改窗口标志。setWindowFlags 会隐藏窗口，这里记录原可见状态并在
    恢复时 show/raise；MainWindow 没有置顶标志，不会被选中。
    """
    records = []
    for widget in _iter_topmost_windows(selector):
        flags = widget.windowFlags()
        was_visible = widget.isVisible()
        try:
            widget.setWindowFlags(flags & ~Qt.WindowStaysOnTopHint)
        except Exception:
            continue  # 单个窗口压制失败不应阻断框选
        records.append((widget, flags, was_visible))
        if was_visible:
            widget.show()
    return records


def _restore_topmost(records) -> None:
    """逆序恢复窗口标志与层级；对同一批记录可重复调用。"""
    for widget, flags, was_visible in reversed(records):
        try:
            widget.setWindowFlags(flags)
            if was_visible:
                widget.show()
                widget.raise_()
        except RuntimeError:
            continue  # widget 已销毁则忽略


class RegionSelector(QDialog):
    """覆盖整个虚拟桌面的半透明遮罩，直接在真实屏幕上拖拽框选。

    exec() 后读取 selected_region（物理像素 dict 或 None）与 mss_unavailable。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.selected_region: dict[str, int] | None = None
        self.mss_unavailable = False
        self._start: QPoint | None = None
        self._current: QPoint | None = None
        self._logical_rect: QRect | None = None
        self._restored = False

        # 保留 QDialog 类型标志，只叠加无边框/置顶；不用 setWindowFullScreen
        self.setWindowFlags(self.windowFlags() | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setCursor(Qt.CrossCursor)
        self.setGeometry(QGuiApplication.primaryScreen().virtualGeometry())

        self._bar = QWidget(self)
        bar_layout = QHBoxLayout(self._bar)
        bar_layout.setContentsMargins(8, 4, 8, 4)
        self._hint = QLabel("在屏幕上拖拽框选要截取的区域", self._bar)
        self._ok_button = QPushButton("确定", self._bar)
        self._redo_button = QPushButton("重选", self._bar)
        self._cancel_button = QPushButton("取消", self._bar)
        self._ok_button.setEnabled(False)
        self._redo_button.setEnabled(False)
        bar_layout.addWidget(self._hint)
        bar_layout.addStretch(1)
        bar_layout.addWidget(self._ok_button)
        bar_layout.addWidget(self._redo_button)
        bar_layout.addWidget(self._cancel_button)
        self._ok_button.clicked.connect(self._on_confirm)
        self._redo_button.clicked.connect(self._on_redo)
        self._cancel_button.clicked.connect(self._on_cancel)
        self._place_bar()

        # 置顶的悬浮答案窗会盖在遮罩上方并拦截鼠标事件，临时压低；
        # done()/closeEvent() 中恢复原标志与层级。
        self._demoted = _demote_topmost(self)

    # ---------- 几何与绘制 ----------
    def showEvent(self, event) -> None:
        super().showEvent(event)
        # exec()/show() 可能重置 geometry，这里再次铺满整个虚拟桌面
        self.setGeometry(QGuiApplication.primaryScreen().virtualGeometry())
        self._place_bar()
        self.raise_()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if getattr(self, "_bar", None) is not None:
            self._place_bar()

    def _place_bar(self) -> None:
        size = self._bar.sizeHint()
        self._bar.setGeometry(
            max(0, (self.width() - size.width()) // 2),
            max(0, self.height() - size.height() - 24),
            size.width(),
            size.height(),
        )

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 140))
        rect = self._logical_rect
        if rect is None and self._start is not None and self._current is not None:
            rect = QRect(self._start, self._current).normalized()
        if rect is not None and not rect.isEmpty():
            painter.fillRect(rect, QColor(80, 150, 255, 70))
            painter.setPen(QPen(QColor(120, 190, 255), 2, Qt.DashLine))
            painter.drawRect(rect.adjusted(0, 0, -1, -1))

    # ---------- 鼠标框选 ----------
    @staticmethod
    def _point_of(event) -> QPoint:
        if hasattr(event, "position"):
            return event.position().toPoint()
        return event.pos()

    def _clamp(self, point: QPoint) -> QPoint:
        rect = self.rect()
        return QPoint(
            max(rect.left(), min(point.x(), rect.right())),
            max(rect.top(), min(point.y(), rect.bottom())),
        )

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.LeftButton:
            return
        point = self._clamp(self._point_of(event))
        if self._bar.geometry().contains(point):
            return  # 工具条区域交给按钮处理
        self._start = point
        self._current = point
        self._logical_rect = None
        self._hint.setText("拖拽框选要截取的区域")
        self.update()

    def mouseMoveEvent(self, event) -> None:
        if self._start is None:
            return
        self._current = self._clamp(self._point_of(event))
        self._logical_rect = QRect(self._start, self._current).normalized()
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.LeftButton or self._start is None:
            return
        self._current = self._clamp(self._point_of(event))
        rect = QRect(self._start, self._current).normalized()
        self._start = None
        self._current = None
        if rect.width() < MIN_SELECTION or rect.height() < MIN_SELECTION:
            self._logical_rect = None
            self._ok_button.setEnabled(False)
            self._redo_button.setEnabled(False)
            self._hint.setText("选区过小，请重新框选")
        else:
            self._logical_rect = rect
            self._ok_button.setEnabled(True)
            self._redo_button.setEnabled(True)
            self._hint.setText("确认使用此区域？")
        self.update()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            self._on_cancel()
        else:
            super().keyPressEvent(event)

    # ---------- 按钮动作 ----------
    def _on_redo(self) -> None:
        self._start = None
        self._current = None
        self._logical_rect = None
        self._ok_button.setEnabled(False)
        self._redo_button.setEnabled(False)
        self._hint.setText("请在屏幕上重新拖拽框选")
        self.update()

    def _on_confirm(self) -> None:
        self.selected_region = None
        if self._logical_rect is None or self._logical_rect.isEmpty():
            self.reject()
            return
        try:
            import mss  # 延迟导入：无显示器/无 mss 环境下仍可导入本模块

            sct = mss.mss()
            try:
                monitor0 = sct.monitors[0]
            finally:
                close = getattr(sct, "close", None)
                if callable(close):
                    close()
            virtual_geometry = QGuiApplication.primaryScreen().virtualGeometry()
            # 方案A（多屏负坐标已验证）：窗口内局部 rect 先平移到全局，
            # 再交给 qt_rect_to_mss_region 做逻辑->物理换算。
            global_rect = QRect(
                self._logical_rect.x() + virtual_geometry.x(),
                self._logical_rect.y() + virtual_geometry.y(),
                self._logical_rect.width(),
                self._logical_rect.height(),
            )
            self.selected_region = qt_rect_to_mss_region(
                global_rect, virtual_geometry, monitor0
            )
        except Exception:
            self.mss_unavailable = True  # 静默降级，不打断用户
        self.accept()

    def _on_cancel(self) -> None:
        self.selected_region = None
        self.reject()

    # ---------- 置顶窗恢复 ----------
    def _restore_topmost_windows(self) -> None:
        if not self._restored:
            self._restored = True
            _restore_topmost(getattr(self, "_demoted", []))

    def done(self, result) -> None:
        self._restore_topmost_windows()
        super().done(result)

    def closeEvent(self, event) -> None:
        self._restore_topmost_windows()
        super().closeEvent(event)
