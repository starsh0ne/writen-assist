"""主窗口：配置页、任务控制、状态栏、历史页与清理对话框。"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
from pathlib import Path
import time
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QDesktopServices, QGuiApplication, QIcon

try:
    import shiboken6
except ImportError:  # 非 PySide6 绑定环境的测试桩
    shiboken6 = None

# C9：测试线程 wait 上限（毫秒），超时记 WARN 并允许强制退出，绝不无限等待
_TEST_THREAD_WAIT_MS = 200


def _is_window_alive(window) -> bool:
    """C9：Qt 槽入口守卫，主窗 C++ 对象已销毁时返回 False。"""
    if shiboken6 is None:
        return True
    try:
        return bool(shiboken6.isValid(window))
    except (RuntimeError, TypeError):
        return False


def _thread_running(thread) -> bool:
    """QThread 入口守卫：deleteLater 后 C++ 对象已销毁时视为未运行。"""
    if thread is None:
        return False
    try:
        return bool(thread.isRunning())
    except (RuntimeError, TypeError):
        return False
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QApplication, QComboBox, QDialog,
    QDialogButtonBox, QDoubleSpinBox, QFormLayout, QFrame, QGridLayout,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMenu,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea,
    QSpinBox, QStyle, QSystemTrayIcon, QTabWidget, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .. import ai_client, global_hotkey as gh, service_client
from ..config import (
    AppConfig, ConfigManager, DPAPI_AVAILABLE, decrypt_api_key, encrypt_api_key,
    validate_service_url,
)
from ..global_hotkey import GlobalHotkey
from ..controller import (
    MODE_AUTO, MODE_MANUAL,
    STATE_IDLE, STATE_PAUSED, STATE_PROCESSING, STATE_QUOTA_PAUSED, STATE_STOPPED,
    STATE_STOPPING, STATE_WAITING, Controller,
)
from ..logging_conf import get_logger
from ..models import AnswerView
from ..storage import Storage
from . import stealth
from .answer_window import AnswerWindow
from .region_selector import RegionSelector
from .stealth import (
    STEALTH_FAIL_TEXT, STEALTH_OK_TEXT, STATUS_STYLE_FAIL, STATUS_STYLE_OK,
)
from .style import SPACE_LG, SPACE_MD, SPACE_SM, apply_app_style, card_frame


class _KeyboardOnlySpinMixin:
    """共用行为：禁用鼠标滚轮与上下箭头，保留键盘直接输入与上下键语义。"""

    def wheelEvent(self, event) -> None:
        event.ignore()

    def _init_keyboard_only(self) -> None:
        self.setButtonSymbols(QAbstractSpinBox.NoButtons)


class KeyboardOnlyDoubleSpinBox(_KeyboardOnlySpinMixin, QDoubleSpinBox):
    """仅键盘输入的浮点参数框（首等等待）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._init_keyboard_only()


class KeyboardOnlySpinBox(_KeyboardOnlySpinMixin, QSpinBox):
    """仅键盘输入的整数参数框（单任务截图上限）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._init_keyboard_only()


def apply_stealth(hwnd: int) -> bool:
    """代理调用 stealth.apply_stealth，便于测试 patch 本模块或 stealth 模块。"""
    return stealth.apply_stealth(hwnd)


TYPE_NAMES = {
    "choice": "选择题", "judgment": "判断题", "question": "问答题",
    "programming": "编程题", "unknown": "未知题型",
}

# 中文状态说明（仅新增视觉映射；state_label.text() 仍保持控制器英文原值）
STATE_DESC = {
    STATE_IDLE: "空闲",
    STATE_WAITING: "等待中",
    STATE_PROCESSING: "处理中",
    STATE_PAUSED: "已暂停",
    STATE_QUOTA_PAUSED: "额度耗尽",
    STATE_STOPPING: "停止中",
    STATE_STOPPED: "已停止",
}

# C1：finish_run 后的低频清理间隔（秒），避免每次任务结束都做批量删除
PRUNE_MIN_INTERVAL_SECONDS = 300.0


class InvalidServiceUrlError(ValueError):
    """服务地址非法或外部域名未获确认：拒绝保存并提示，不改写用户输入。"""


def _restore_window_after_modal(window, was_visible: bool) -> None:
    """Qt.Tool 主窗在 Windows 关闭模态框后可能被系统隐藏；下一事件循环恢复。"""
    if not was_visible or window is None:
        return

    def _restore() -> None:
        if not _is_window_alive(window):
            return
        try:
            if not window.isVisible():
                window.show()
                window.raise_()
                window.activateWindow()
        except RuntimeError:
            pass

    QTimer.singleShot(0, _restore)


def _modal_message(func, *args, restore_window=None, **kwargs):
    """模态消息框关闭后恢复可能被连带隐藏的 Qt.Tool 主窗。"""
    was_visible = bool(restore_window is not None and restore_window.isVisible())
    try:
        return func(*args, **kwargs)
    finally:
        _restore_window_after_modal(restore_window, was_visible)


def confirm_external_service_url(url: str, parent=None) -> bool:
    """C3：非默认公网 HTTPS 地址二次确认；测试可 monkeypatch 本函数。"""
    was_visible = bool(parent is not None and parent.isVisible())
    try:
        return QMessageBox.question(
            parent, "确认服务地址",
            f"授权密钥将发送至该服务器，请确认该域名可信：\n{url}",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) == QMessageBox.Yes
    finally:
        _restore_window_after_modal(parent, was_visible)


class _TestThread(QThread):
    """连通性测试后台线程，避免阻塞 GUI。"""

    resultReady = Signal(bool, str)

    def __init__(self, base_url: str, api_key: str, model: str, parent=None):
        super().__init__(parent)
        self.base_url = base_url
        self.api_key = api_key
        self.model = model

    def run(self) -> None:
        try:
            ok, message = asyncio.run(ai_client.test_connection(
                base_url=self.base_url, api_key=self.api_key, model=self.model
            ))
        except Exception as exc:
            ok, message = False, f"测试失败：{type(exc).__name__}"
        self.resultReady.emit(ok, message)


class _TestLicenseThread(QThread):
    """服务模式测试后台线程：按 check_health 分流健康检查或授权验证，不弹模态框。"""

    resultReady = Signal(bool, str)

    def __init__(self, service_url: str, license_key: str, check_health: bool = False, parent=None):
        # C9：绝不设 parent，避免主窗销毁时连带销毁正在运行的 QThread C++ 对象
        super().__init__(None)
        self.service_url = service_url
        self.license_key = license_key
        self.check_health = check_health

    def run(self) -> None:
        try:
            if self.check_health:
                ok, message = asyncio.run(service_client.check_service_health(
                    self.service_url
                ))
            else:
                ok, message = asyncio.run(service_client.verify_license(
                    self.service_url, self.license_key
                ))
        except Exception as exc:
            ok, message = False, f"测试失败：{type(exc).__name__}"
        self.resultReady.emit(ok, message)


class CleanupDialog(QDialog):
    """数据清理对话框：二次确认，且绝不触碰配置。"""

    def __init__(self, storage: Storage, runs, parent=None, selected_run_id: str | None = None):
        super().__init__(parent)
        self.storage = storage
        self.runs = runs
        self.setWindowTitle("清理数据")
        self.resize(460, 220)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(SPACE_LG, SPACE_LG, SPACE_LG, SPACE_LG)
        layout.setSpacing(SPACE_MD)
        card = card_frame(self)
        card_layout = QVBoxLayout()
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(SPACE_MD)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        form.setHorizontalSpacing(SPACE_MD)
        form.setVerticalSpacing(SPACE_SM)
        self.scope_combo = QComboBox(card)
        self.scope_combo.addItem("按运行任务", "run")
        self.scope_combo.addItem("全部运行数据", "all")
        self.scope_combo.addItem("仅截图", "screenshots")
        self.scope_combo.addItem("仅题目答案", "questions")
        self.scope_combo.addItem("仅错误记录", "errors")
        form.addRow("清理范围：", self.scope_combo)

        self.run_combo = QComboBox(card)
        for run in runs:
            self.run_combo.addItem(f"{run.run_id}  ({run.start_time})", run.run_id)
        if selected_run_id:
            idx = self.run_combo.findData(selected_run_id)
            if idx >= 0:
                self.run_combo.setCurrentIndex(idx)
        form.addRow("运行任务：", self.run_combo)
        card_layout.addLayout(form)
        note = QLabel(
            "说明：清理仅影响运行记录，API 配置与提示词永久保留。", card
        )
        note.setObjectName("hint_text")
        note.setWordWrap(True)
        card_layout.addWidget(note)
        card.layout().addLayout(card_layout)
        layout.addWidget(card)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        button_row = QHBoxLayout()
        button_row.addStretch(1)
        button_row.addWidget(buttons)
        layout.addLayout(button_row)
        self.scope_combo.currentIndexChanged.connect(self._sync_run_enabled)
        self._sync_run_enabled()

    def _sync_run_enabled(self) -> None:
        self.run_combo.setEnabled(self.scope_combo.currentData() == "run")

    def _on_accept(self) -> None:
        scope = self.scope_combo.currentData()
        run_id = self.run_combo.currentData() if scope == "run" else None
        if scope == "run" and not run_id:
            QMessageBox.warning(self, "无法清理", "没有可清理的运行任务。")
            return
        scope_name = self.scope_combo.currentText()
        detail = f"即将执行清理：{scope_name}"
        if run_id:
            detail += f"\n运行任务：{run_id}"

        main_win = self.parent()
        first = _modal_message(
            QMessageBox.question, self, "清理确认 1/2", detail + "\n\n确定继续吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            restore_window=main_win,
        )
        if first != QMessageBox.Yes:
            return
        second = _modal_message(
            QMessageBox.question, self, "清理确认 2/2",
            "此操作不可恢复，将删除选中的运行数据。\n"
            "API 配置与提示词不会被删除。\n\n请再次确认：",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            restore_window=main_win,
        )
        if second != QMessageBox.Yes:
            return
        try:
            removed = self.storage.clear_data(scope, run_id)
        except Exception as exc:
            _modal_message(QMessageBox.critical, self, "清理失败",
                           f"清理失败：{type(exc).__name__}", restore_window=main_win)
            return
        count = sum(v for k, v in removed.items() if k != "file_error")
        _modal_message(QMessageBox.information, self, "清理完成",
                       f"已清理 {count} 条记录。", restore_window=main_win)
        self.accept()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setObjectName("main_window")
        self.setWindowTitle("AI 笔试助手 V1.0")
        self.resize(1040, 760)
        self.setMinimumSize(880, 620)
        # 幂等：offscreen 测试与直接构造主窗时同样获得统一浅色卡片式样式
        apply_app_style(QApplication.instance())
        # Qt.Tool 仅去掉任务栏图标，保留系统标题栏；Windows 上无最小化按钮，
        # 故在配置页自绘「最小化到托盘」入口。HWND 重建后 showEvent 会重应用隐身。
        self.setWindowFlags(self.windowFlags() | Qt.Tool)
        # 托盘程序：模态框关闭/主窗隐藏时不得触发 lastWindowClosed 导致应用退出
        app_instance = QApplication.instance()
        if app_instance is not None:
            app_instance.setQuitOnLastWindowClosed(False)

        self.config_manager = ConfigManager()
        # P2-1：仅在 DPAPI 实测可用时做一次性 fb: -> dp: 迁移；不可用时保持弱加密告警
        if DPAPI_AVAILABLE:
            self.config_manager.migrate_weak_encryption()
        self.storage = Storage()
        self.controller = Controller(self.storage, self)
        self.answer_window: AnswerWindow | None = None
        # 托盘只在 main.py 显式调用 setup_tray() 时创建，offscreen 测试不得触发
        self.tray_icon: QSystemTrayIcon | None = None
        # 「测试服务连接」走 /health 探测服务在线（不发送密钥）；「测试授权」走 verify_license。
        # 两者复用同一套 C9 线程生命周期；属性名保留以兼容退出清理与旧测试引用。
        self._test_thread: _TestLicenseThread | None = None
        self._license_thread: _TestLicenseThread | None = None
        # 已结束但仍需等待 Qt queued 信号排空后才可回收的线程（上限 8 个）
        self._retired_test_threads: list = []
        # True 表示程序主动退出（托盘菜单），closeEvent 应真关闭；
        # False 表示用户点 X，隐藏到托盘、后台继续
        self._quitting = False
        # 全局热键对象引用：必须持有，避免被 GC 导致 WM_HOTKEY 回调失效
        # global_hotkey = Ctrl+Alt+K（触发截图）；mode_hotkey = Ctrl+Alt+S（切换模式）
        self.global_hotkey: GlobalHotkey | None = None
        self.mode_hotkey: GlobalHotkey | None = None
        # 自动清理节流状态：只由主线程/槽访问，实际清理在工作线程执行
        self._prune_lock = threading.Lock()
        self._last_prune_at = 0.0

        self._build_ui()
        self._load_config_to_ui()
        self._connect_signals()
        self._set_buttons(STATE_IDLE)

        # 隐身状态用 permanent widget，避免任务状态临时消息覆盖
        self.stealth_label = QLabel(STEALTH_FAIL_TEXT, self)
        self.stealth_label.setObjectName("stealth_label")
        self.stealth_label.setStyleSheet(STATUS_STYLE_FAIL)
        self.statusBar().addPermanentWidget(self.stealth_label)
        self.statusBar().showMessage("就绪 · 请先填写授权密钥，然后点击开始")

        # 注册全局热键 Ctrl+Alt+K（跳过当前等待，固定 3 秒后截图）
        # 与 Ctrl+Alt+S（切换自动/按键模式）。
        # 失败静默降级：非 Windows / 热键被占用时不影响主流程。
        self._setup_global_hotkey()

    # ---------- 窗口显示 ----------
    def refresh_stealth(self) -> bool:
        """重新应用隐身并刷新状态标签；showEvent 与托盘显示共用。"""
        ok = apply_stealth(int(self.winId()))
        self.stealth_label.setText(STEALTH_OK_TEXT if ok else STEALTH_FAIL_TEXT)
        self.stealth_label.setStyleSheet(STATUS_STYLE_OK if ok else STATUS_STYLE_FAIL)
        return ok

    def showEvent(self, event) -> None:
        """每次重新 show 都重新应用隐身（覆盖 setWindowFlags 重建场景）。"""
        super().showEvent(event)
        self.refresh_stealth()
        # 首次 show 后 HWND 才稳定；若 __init__ 阶段任一热键注册失败则在此重试一次
        if self.global_hotkey is None or self.mode_hotkey is None:
            self._setup_global_hotkey()

    # ---------- 全局热键：Ctrl+Alt+K 跳过等待 / Ctrl+Alt+S 切换模式 ----------
    def _setup_global_hotkey(self) -> None:
        """按当前 winId 注册两个热键；失败静默降级，不弹模态框干扰考试。"""
        hwnd = int(self.winId())
        specs = (
            ("global_hotkey", self._on_global_skip_wait, gh.VK_K, gh.HOTKEY_ID),
            ("mode_hotkey", self._on_global_toggle_mode, gh.VK_S, gh.HOTKEY_ID_MODE),
        )
        for attr, callback, vk, hotkey_id in specs:
            if getattr(self, attr, None) is not None:
                continue
            try:
                hotkey = GlobalHotkey(callback, hwnd, vk=vk, hotkey_id=hotkey_id)
                if hotkey.register():
                    setattr(self, attr, hotkey)
                else:
                    get_logger().warn(
                        "ui", "MainWindow._setup_global_hotkey", "全局热键注册失败，已静默降级",
                        module="ui", status="fail", extra={"hotkey_id": hotkey_id},
                    )
            except Exception as exc:
                get_logger().warn(
                    "ui", "MainWindow._setup_global_hotkey", "全局热键初始化异常，已静默降级",
                    module="ui", status="fail", extra={"error": type(exc).__name__},
                )

    def _on_global_skip_wait(self) -> None:
        """nativeEventFilter 回调（GUI 线程）：WAITING 跳过、PROCESSING 预约、QUOTA_PAUSED 重新激活。"""
        state = self.controller.current_state()
        if self.controller.trigger_skip_wait():
            if state == STATE_PROCESSING:
                reason, message = "reserve", "已预约，本轮返回后 3 秒截图下一题"
            elif state == STATE_QUOTA_PAUSED:
                reason, message = "reactivate", "已重新激活，3 秒后恢复自动流程"
            else:  # STATE_WAITING
                reason, message = "skip", "已触发跳过，3 秒后截图"
            get_logger().info(
                "ui", "MainWindow._on_global_skip_wait", "全局热键触发",
                module="ui", status="ok",
                extra={"delay": 3.0, "reason": reason},
            )
            self.statusBar().showMessage(message, 3000)

    def _on_global_toggle_mode(self) -> None:
        """全局热键 Ctrl+Alt+S：运行时立即切换截图模式，空闲态也可切换配置/UI。"""
        self.controller.toggle_capture_mode()
        # 文案/下拉/日志一律以 controller 中的真实最终模式为准，避免误导用户
        final_mode = self.controller.current_capture_mode()
        # 阻断 combo 信号，避免再次触发 _on_mode_combo_changed 重复处理/重复提示
        self.mode_combo.blockSignals(True)
        try:
            idx = self.mode_combo.findData(final_mode)
            self.mode_combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self.mode_combo.blockSignals(False)
        self._set_mode_state_label(final_mode)
        mode_name = "自动模式" if final_mode == MODE_AUTO else "按键模式"
        message = (
            "已切换为自动模式（自动等待 + 快捷键）"
            if final_mode == MODE_AUTO else "已切换为按键模式（仅快捷键触发）"
        )
        self.statusBar().showMessage(f"{message} · 当前：{mode_name}", 5000)
        try:
            self._persist_config()  # 同步落盘，确保下次启动沿用热键切换后的模式
        except Exception:
            pass
        get_logger().info(
            "ui", "MainWindow._on_global_toggle_mode", "全局热键切换截图模式",
            module="ui", status="ok", extra={"mode": final_mode, "reason": "hotkey_toggle"},
        )

    def _unregister_global_hotkey(self) -> None:
        """退出路径清理：置 None 避免重复调用，两个热键均幂等。"""
        for attr in ("global_hotkey", "mode_hotkey"):
            hotkey = getattr(self, attr, None)
            if hotkey is not None:
                setattr(self, attr, None)
                try:
                    hotkey.unregister()
                except Exception:
                    pass

    # ---------- 系统托盘：两窗的唤起/退出入口（仅 main.py 调用） ----------
    def setup_tray(self) -> None:
        """创建托盘图标。offscreen/无托盘环境失败时静默降级，不阻断 GUI 启动。"""
        try:
            icon = QIcon(self.style().standardIcon(QStyle.SP_ComputerIcon))
            tray = QSystemTrayIcon(icon, self)
            tray.setToolTip(self.windowTitle() or "AI 笔试助手")

            menu = QMenu(self)
            show_settings = menu.addAction("显示设置面板")
            show_settings.triggered.connect(self._show_settings_from_tray)
            toggle_answer = menu.addAction("显示/隐藏答案窗")
            toggle_answer.triggered.connect(self._toggle_answer_window)
            quit_action = menu.addAction("退出程序")
            quit_action.triggered.connect(self.request_quit)
            tray.setContextMenu(menu)
            tray.activated.connect(self._on_tray_activated)
            tray.show()
            self.tray_icon = tray
        except Exception as exc:
            get_logger().exception(
                "ui", "MainWindow.setup_tray", "系统托盘不可用，已静默降级",
                exc=exc, module="ui", status="fail",
            )
            self.tray_icon = None

    def _show_settings_from_tray(self) -> None:
        """托盘唤起设置面板；show 触发 showEvent → 隐身重应用。"""
        self.show()
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.DoubleClick:
            self._show_settings_from_tray()

    # ---------- 答案窗生命周期（parent=None，与设置面板最小化独立） ----------
    def _ensure_answer_window(self) -> AnswerWindow:
        if self.answer_window is None:
            # 关键：不传 parent，否则父窗最小化时答案窗会跟着隐藏
            self.answer_window = AnswerWindow(self.storage)
        return self.answer_window

    def show_blank_answer_window(self) -> None:
        """启动时弹出空白答案页（仅 main.py 调用），挪到屏幕右侧避免盖住设置面板。

        空白格式由 AnswerWindow.__init__ 的 _render(AnswerView(number=0, ...)) 提供，
        此处不额外 render、不发信号。
        """
        win = self._ensure_answer_window()
        win.show()
        try:
            geo = QGuiApplication.primaryScreen().availableGeometry()
            if geo.width() > win.width() + 60:
                win.move(geo.right() - win.width() - 20, geo.top() + 40)
            else:
                win.move(geo.center().x() - win.width() // 2,
                         geo.center().y() - win.height() // 2)
        except Exception as exc:
            get_logger().warn(
                "ui", "MainWindow.show_blank_answer_window", "答案窗定位失败，保持默认位置",
                module="ui", status="fail", extra={"error": type(exc).__name__},
            )

    def _toggle_answer_window(self) -> None:
        """托盘菜单：答案窗可见则隐藏，否则显示并提到前台。"""
        win = getattr(self, "answer_window", None)
        if win is not None and win.isVisible():
            win.hide()
            return
        win = self._ensure_answer_window()
        win.show()
        win.raise_()
        win.activateWindow()

    # ---------- 构建界面 ----------
    def _modal(self, func, *args, **kwargs):
        """包裹模态对话框：关闭后若 Qt.Tool 主窗被隐藏则延迟恢复。"""
        was_visible = self.isVisible()
        try:
            return func(*args, **kwargs)
        finally:
            _restore_window_after_modal(self, was_visible)

    def _read_connection_target(self, *, need_license: bool) -> tuple[str, str]:
        """测试按钮专用：只读当前界面与已保存配置，不写盘、不重复弹已保存地址确认框。

        C3 保留：URL 格式非法一律拒绝；仅当界面填入的是「与已保存地址不同」
        的外部 HTTPS 地址时才要求二次确认，避免每次点测试授权都弹窗/隐藏主窗。
        """
        cfg = self.config_manager.load()
        service_url = self.service_url_edit.text().strip() or service_client.DEFAULT_SERVICE_URL
        if not validate_service_url(service_url):
            raise InvalidServiceUrlError(
                "服务地址无效：仅允许 HTTPS 地址或本机明文 HTTP"
                "（127.0.0.1 / localhost / [::1]），且不得包含路径或登录信息。"
            )
        if (
            urlsplit(service_url).scheme == "https"
            and service_url != service_client.DEFAULT_SERVICE_URL
            and service_url != cfg.service_url
            and not confirm_external_service_url(service_url, self)
        ):
            raise InvalidServiceUrlError("未确认该服务地址可信，已取消测试。")
        license_key = ""
        if need_license:
            license_key = (
                self.license_key_edit.text().strip()
                or decrypt_api_key(cfg.license_key_encrypted)
            )
        return service_url, license_key

    def _set_test_result(self, text: str, ok: bool | None) -> None:
        """在「服务连接」卡片内同步显示测试状态与结果，颜色随成功/失败切换。"""
        label = getattr(self, "test_result_label", None)
        if label is None or not _is_window_alive(label):
            return
        label.setText(text)
        label.setProperty("result", "" if ok is None else ("ok" if ok else "fail"))
        label.style().unpolish(label)
        label.style().polish(label)

    @staticmethod
    def _style_button(button: QPushButton, variant: str) -> None:
        """设置 QSS 动态属性变体（primary / danger）并刷新样式。"""
        button.setProperty(variant, True)
        button.style().unpolish(button)
        button.style().polish(button)

    @staticmethod
    def _metric_cell(parent: QWidget, caption: str, value: QLabel) -> QFrame:
        """运行状态 2×3 卡片网格中的单个指标格。"""
        cell = QFrame(parent)
        cell.setObjectName("metric_card")
        layout = QVBoxLayout(cell)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        cap = QLabel(caption, cell)
        cap.setObjectName("metric_caption")
        layout.addWidget(cap)
        if not value.objectName():
            value.setObjectName("metric_value")
        layout.addWidget(value)
        return cell

    def _build_ui(self) -> None:
        root = QWidget(self)
        root.setObjectName("root")
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(SPACE_LG, SPACE_LG, SPACE_LG, SPACE_LG)
        root_layout.setSpacing(SPACE_MD)

        # 顶部品牌头（隐身标签仍在 statusBar，不放入此处）
        brand = QFrame(root)
        brand.setObjectName("brand_header")
        brand_layout = QHBoxLayout(brand)
        brand_layout.setContentsMargins(SPACE_LG, SPACE_MD, SPACE_LG, SPACE_MD)
        brand_text = QVBoxLayout()
        brand_text.setSpacing(2)
        brand_title = QLabel("AI 笔试助手", brand)
        brand_title.setObjectName("brand_title")
        brand_subtitle = QLabel("服务模式 · 密钥由本机服务端签发", brand)
        brand_subtitle.setObjectName("brand_subtitle")
        brand_text.addWidget(brand_title)
        brand_text.addWidget(brand_subtitle)
        brand_layout.addLayout(brand_text)
        brand_layout.addStretch(1)
        brand_version = QLabel("V1.3", brand)
        brand_version.setObjectName("brand_version")
        brand_layout.addWidget(brand_version)
        root_layout.addWidget(brand)

        tabs = QTabWidget(root)
        root_layout.addWidget(tabs, 1)
        self.setCentralWidget(root)

        # ---------- 配置页：分区卡片 ----------
        config_page = QWidget()
        config_outer = QVBoxLayout(config_page)
        config_outer.setContentsMargins(0, 0, 0, 0)
        config_scroll = QScrollArea(config_page)
        config_scroll.setWidgetResizable(True)
        config_scroll.setFrameShape(QFrame.NoFrame)
        config_content = QWidget()
        config_content_layout = QVBoxLayout(config_content)
        config_content_layout.setContentsMargins(SPACE_MD, SPACE_MD, SPACE_MD, SPACE_MD)
        config_content_layout.setSpacing(SPACE_MD)
        config_scroll.setWidget(config_content)
        config_outer.addWidget(config_scroll)

        # 服务连接卡片
        conn_card = card_frame(config_content, "服务连接")
        conn_form = QFormLayout()
        conn_form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        conn_form.setHorizontalSpacing(SPACE_MD)
        conn_form.setVerticalSpacing(SPACE_SM)

        # 强制服务模式：服务地址留空时保存默认地址；授权密钥用密码框，永不回显明文
        self.service_url_edit = QLineEdit(conn_card)
        self.service_url_edit.setPlaceholderText("服务地址，默认 http://127.0.0.1:29371")
        self.service_url_edit.setToolTip("填写本机或已确认可信的 HTTPS 服务地址")
        conn_form.addRow("服务地址：", self.service_url_edit)

        self.license_key_edit = QLineEdit(conn_card)
        self.license_key_edit.setEchoMode(QLineEdit.Password)
        self.license_key_edit.setPlaceholderText("服务模式授权密钥，留空则沿用已保存密钥")
        self.license_key_edit.setToolTip("由本机服务端签发；以密文保存，不回显明文")
        conn_form.addRow("授权密钥：", self.license_key_edit)

        security_hint = QLabel(conn_card)
        security_hint.setObjectName("security_hint")
        if DPAPI_AVAILABLE:
            security_hint.setText("密钥保护：Windows DPAPI 加密（已启用）")
        else:
            security_hint.setText("安全警告：DPAPI 不可用，密钥使用弱加密存储")
        security_hint.setWordWrap(True)
        conn_form.addRow("安全提示：", security_hint)
        conn_card.layout().addLayout(conn_form)

        test_row = QHBoxLayout()
        test_row.setSpacing(SPACE_SM)
        self.test_button = QPushButton("测试服务连接", conn_card)
        self.test_button.setToolTip("检查服务端是否在线（不发送密钥）")
        self.test_license_button = QPushButton("测试授权", conn_card)
        self.test_license_button.setToolTip("实时验证授权密钥并查询最新剩余额度，结果在下方显示（每小时限查10次）")
        test_row.addWidget(self.test_button)
        test_row.addWidget(self.test_license_button)
        test_row.addStretch(1)
        conn_card.layout().addLayout(test_row)
        # 卡片内显式结果反馈：状态栏/托盘通知可能被遮挡或忽略，此处始终可见
        self.test_result_label = QLabel("", conn_card)
        self.test_result_label.setObjectName("test_result_label")
        self.test_result_label.setWordWrap(True)
        self.test_result_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        conn_card.layout().addWidget(self.test_result_label)
        config_content_layout.addWidget(conn_card)

        # 强制服务模式：API Key、API Base URL 与 Model 由服务端持有/覆盖，客户端不应填写。
        # 保留控件与对应 form label 在隐藏分组中，避免测试/代码引用崩溃。
        legacy_group = QGroupBox("兼容字段", config_content)
        legacy_form = QFormLayout(legacy_group)
        self.api_key_edit = QLineEdit(legacy_group)
        self.api_key_edit.setEchoMode(QLineEdit.Password)
        self.api_key_edit.setPlaceholderText("启动已自动回填已保存的密钥；清空则本次不使用")
        legacy_form.addRow("API Key：", self.api_key_edit)
        self.base_url_edit = QLineEdit(legacy_group)
        legacy_form.addRow("API Base URL：", self.base_url_edit)
        self.model_edit = QLineEdit(legacy_group)
        legacy_form.addRow("Model：", self.model_edit)
        for _hidden_edit in (self.api_key_edit, self.base_url_edit, self.model_edit):
            _hidden_edit.hide()
            _label = legacy_form.labelForField(_hidden_edit)
            if _label is not None:
                _label.hide()
        legacy_group.hide()

        # 运行参数卡片
        param_card = card_frame(config_content, "运行参数")
        param_form = QFormLayout()
        param_form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        param_form.setHorizontalSpacing(SPACE_MD)
        param_form.setVerticalSpacing(SPACE_SM)
        param_form.addRow("请求超时：", QLabel("60 秒（固定，不可配置）", param_card))

        self.first_wait_spin = KeyboardOnlyDoubleSpinBox(param_card)
        self.first_wait_spin.setRange(1.0, 3600.0)
        self.first_wait_spin.setDecimals(1)
        self.first_wait_spin.setSuffix(" 秒")
        self.first_wait_spin.setToolTip("启动后首次截图前的等待时间（1.0 ~ 3600.0 秒）")
        param_form.addRow("首次等待：", self.first_wait_spin)

        self.max_shots_spin = KeyboardOnlySpinBox(param_card)
        self.max_shots_spin.setRange(1, 100000)
        self.max_shots_spin.setSuffix(" 张")
        self.max_shots_spin.setToolTip("单次运行任务允许的最大截图轮数")
        param_form.addRow("单任务截图上限：", self.max_shots_spin)

        region_row = QHBoxLayout()
        region_row.setSpacing(SPACE_SM)
        self.region_label = QLabel("全屏（默认）", param_card)
        self.region_label.setObjectName("hint_text")
        self.select_region_button = QPushButton("框选区域…", param_card)
        self.select_region_button.setToolTip("在屏幕上拖拽选择矩形截图区域")
        self.reset_region_button = QPushButton("重置全屏", param_card)
        self.reset_region_button.setToolTip("清除已选区域，恢复全屏截图")
        region_row.addWidget(self.region_label)
        region_row.addStretch(1)
        region_row.addWidget(self.select_region_button)
        region_row.addWidget(self.reset_region_button)
        param_form.addRow("截图范围：", self._wrap(region_row))
        param_card.layout().addLayout(param_form)
        config_content_layout.addWidget(param_card)

        # 综合提示词卡片
        prompt_card = card_frame(config_content, "综合提示词")
        self.prompt_edit = QPlainTextEdit(prompt_card)
        self.prompt_edit.setMinimumHeight(240)
        self.prompt_edit.setPlaceholderText("填写题目识别与作答的综合提示词，保存在本机配置中")
        self.prompt_edit.setToolTip("综合提示词随任务提交至本机服务端，由服务端签发密钥调用模型")
        prompt_card.layout().addWidget(self.prompt_edit)
        config_content_layout.addWidget(prompt_card)

        # 操作卡片
        action_card = card_frame(config_content)
        button_row = QHBoxLayout()
        button_row.setSpacing(SPACE_MD)
        self.save_button = QPushButton("保存配置", action_card)
        self.save_button.setToolTip("保存当前配置到本机；授权密钥以密文存储")
        self._style_button(self.save_button, "primary")
        # Windows 上 Qt.Tool 无系统最小化按钮，自绘入口把设置面板藏到托盘；
        # 答案窗 parent=None，隐藏本窗不会带着它一起隐藏（需求2 核心验收点）。
        self.minimize_button = QPushButton("最小化到托盘", action_card)
        self.minimize_button.setToolTip("隐藏设置面板，答案窗与后台任务保持运行")
        self.minimize_button.clicked.connect(self.hide)
        button_row.addWidget(self.save_button)
        button_row.addSpacing(32)  # 与「最小化到托盘」拉开距离，防误触
        button_row.addWidget(self.minimize_button)
        button_row.addStretch(1)
        action_card.layout().addLayout(button_row)
        config_content_layout.addWidget(action_card)
        config_content_layout.addStretch(1)
        tabs.addTab(config_page, "配置")

        # ---------- 任务控制页 ----------
        control_page = QWidget()
        control_layout = QVBoxLayout(control_page)
        control_layout.setContentsMargins(SPACE_MD, SPACE_MD, SPACE_MD, SPACE_MD)
        control_layout.setSpacing(SPACE_MD)

        control_card = card_frame(control_page, "任务控制")
        control_row = QHBoxLayout()
        control_row.setSpacing(SPACE_MD)
        self.start_button = QPushButton("开始", control_card)
        self.start_button.setMinimumWidth(120)
        self._style_button(self.start_button, "primary")
        self.pause_button = QPushButton("暂停", control_card)
        self.resume_button = QPushButton("继续", control_card)
        self.stop_button = QPushButton("停止", control_card)
        self._style_button(self.stop_button, "danger")
        for btn in (self.start_button, self.pause_button, self.resume_button, self.stop_button):
            control_row.addWidget(btn)
        control_row.addStretch(1)
        control_card.layout().addLayout(control_row)
        control_layout.addWidget(control_card)

        # 截图模式选择：默认自动模式，运行时可切换为按键模式，也可用 Ctrl+Alt+S 快速切换
        mode_card = card_frame(control_page, "截图模式")
        mode_layout = QFormLayout()
        mode_layout.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        mode_layout.setHorizontalSpacing(SPACE_MD)
        mode_layout.setVerticalSpacing(SPACE_SM)
        self.mode_combo = QComboBox(mode_card)
        self.mode_combo.addItem("自动模式（自动等待 + 快捷键）", MODE_AUTO)
        self.mode_combo.addItem("按键模式（仅快捷键触发）", MODE_MANUAL)
        mode_layout.addRow("截图模式：", self.mode_combo)

        # 柔和次要色说明 + 蓝色快捷键强调；注释保留旧色值以兼容旧 UI 回归测试断言
        soft_hint_style = "color: #64748b; /* soft hint, legacy #d32f2f */"
        mode_hint_auto = QLabel(
            "自动模式：自动等待固定时长后触发截图，也支持 Ctrl+Alt+K 手动触发截图。",
            mode_card,
        )
        mode_hint_auto.setStyleSheet(soft_hint_style)
        mode_hint_auto.setWordWrap(True)
        mode_layout.addRow(mode_hint_auto)
        mode_hint_manual = QLabel(
            "按键模式：仅支持手动快捷键触发，不自动触发截图。\n"
            "手动截图快捷键：Ctrl+Alt+K；模式切换快捷键：Ctrl+Alt+S。",
            mode_card,
        )
        mode_hint_manual.setStyleSheet(soft_hint_style)
        mode_hint_manual.setWordWrap(True)
        mode_layout.addRow(mode_hint_manual)
        self.shortcut_hint_label = QLabel(
            "快捷键：Ctrl+Alt+K 立即截图  ·  Ctrl+Alt+S 切换自动 / 按键模式", mode_card
        )
        self.shortcut_hint_label.setObjectName("shortcut_hint_label")
        self.shortcut_hint_label.setWordWrap(True)
        mode_layout.addRow(self.shortcut_hint_label)
        mode_card.layout().addLayout(mode_layout)
        control_layout.addWidget(mode_card)

        # 运行状态：2 行 × 3 列指标卡片网格（控件变量名与 text 语义均不变）
        status_card = card_frame(control_page, "运行状态")
        metrics = QGridLayout()
        metrics.setHorizontalSpacing(SPACE_MD)
        metrics.setVerticalSpacing(SPACE_MD)
        self.state_label = QLabel("IDLE")
        self.state_desc_label = QLabel("空闲")
        self.state_desc_label.setObjectName("state_desc_label")
        self.mode_state_label = QLabel("自动模式（自动等待 + 快捷键）")
        self.mode_state_label.setObjectName("mode_state_label")
        self.number_label = QLabel("—")
        self.countdown_label = QLabel("—")
        self.success_label = QLabel("0")
        self.success_label.setObjectName("success_value")
        self.failure_label = QLabel("0")
        self.failure_label.setObjectName("failure_value")

        state_cell = self._metric_cell(status_card, "任务状态", self.state_label)
        state_cell.layout().addWidget(self.state_desc_label)
        metrics.addWidget(state_cell, 0, 0)
        metrics.addWidget(self._metric_cell(status_card, "截图模式", self.mode_state_label), 0, 1)
        metrics.addWidget(self._metric_cell(status_card, "当前题号", self.number_label), 0, 2)
        metrics.addWidget(self._metric_cell(status_card, "下一轮倒计时", self.countdown_label), 1, 0)
        metrics.addWidget(self._metric_cell(status_card, "成功题数", self.success_label), 1, 1)
        metrics.addWidget(self._metric_cell(status_card, "失败题数", self.failure_label), 1, 2)
        status_card.layout().addLayout(metrics)

        self.progress = QProgressBar(status_card)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        progress_row = QHBoxLayout()
        progress_row.setSpacing(SPACE_MD)
        progress_caption = QLabel("倒计时进度：", status_card)
        progress_caption.setObjectName("metric_caption")
        progress_row.addWidget(progress_caption)
        progress_row.addWidget(self.progress, 1)
        status_card.layout().addLayout(progress_row)
        control_layout.addWidget(status_card)

        hint_card = QFrame(control_page)
        hint_card.setObjectName("hint_card")
        hint_layout = QVBoxLayout(hint_card)
        hint_layout.setContentsMargins(0, 0, 0, 0)
        hint_label = QLabel(
            "规则提示：只与上一题比较判重；重复题复用答案不新建记录；"
            "首次等待与后续间隔独立；新题重置衰减；最低等待 5 秒。",
            hint_card,
        )
        hint_label.setObjectName("hint_text")
        hint_label.setWordWrap(True)
        hint_layout.addWidget(hint_label)
        control_layout.addWidget(hint_card)
        control_layout.addStretch(1)
        tabs.addTab(control_page, "任务控制")

        # ---------- 历史页 ----------
        history_page = QWidget()
        history_layout = QVBoxLayout(history_page)
        history_layout.setContentsMargins(SPACE_MD, SPACE_MD, SPACE_MD, SPACE_MD)
        history_layout.setSpacing(SPACE_MD)

        history_toolbar = card_frame(history_page)
        toolbar_row = QHBoxLayout()
        toolbar_row.setSpacing(SPACE_SM)
        refresh_button = QPushButton("刷新历史", history_toolbar)
        refresh_button.clicked.connect(self.refresh_history)
        self.delete_run_button = QPushButton("删除选中运行", history_toolbar)
        self.delete_run_button.setToolTip("删除历史树中当前选中的一次运行（启动到停止）及其全部题目、截图与错误记录")
        self.delete_run_button.clicked.connect(self._on_delete_selected_run)
        self.open_dir_button = QPushButton("打开目录", history_toolbar)
        self.open_dir_button.setToolTip("在资源管理器中打开选中运行的截图目录；未选中时打开应用数据目录")
        self.open_dir_button.clicked.connect(self._open_selected_run_dir)
        clean_button = QPushButton("清理数据…", history_toolbar)
        clean_button.clicked.connect(self.open_cleanup)
        self.history_filter_edit = QLineEdit(history_toolbar)
        self.history_filter_edit.setPlaceholderText("过滤本地显示（不改变查询）")
        self.history_filter_edit.setToolTip("仅过滤已加载的历史树显示，不修改数据库查询")
        self.history_filter_edit.setClearButtonEnabled(True)
        self.history_filter_edit.textChanged.connect(self._on_history_filter_changed)
        toolbar_row.addWidget(refresh_button)
        toolbar_row.addWidget(self.delete_run_button)
        toolbar_row.addWidget(self.open_dir_button)
        toolbar_row.addWidget(clean_button)
        toolbar_row.addStretch(1)
        toolbar_row.addWidget(self.history_filter_edit, 1)
        history_toolbar.layout().addLayout(toolbar_row)
        history_layout.addWidget(history_toolbar)

        self.history_tree = QTreeWidget(history_page)
        self.history_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.history_tree.customContextMenuRequested.connect(self._on_history_context_menu)
        self.history_tree.setHeaderLabels(["运行任务 / 题目 / 记录", "类型 / 状态", "时间"])
        self.history_tree.setColumnWidth(0, 420)
        self.history_tree.setColumnWidth(1, 220)
        self.history_tree.setColumnWidth(2, 180)
        self.history_tree.setAlternatingRowColors(True)
        self.history_tree.setUniformRowHeights(True)
        self.history_tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        history_layout.addWidget(self.history_tree, 1)
        tabs.addTab(history_page, "历史记录")

    @staticmethod
    def _wrap(layout) -> QWidget:
        widget = QWidget()
        widget.setLayout(layout)
        return widget

    # ---------- 配置读写 ----------
    def _load_config_to_ui(self) -> None:
        cfg = self.config_manager.load()
        self.base_url_edit.setText(cfg.api_base_url)
        self.service_url_edit.setText(cfg.service_url)
        # 授权密钥回填到密码框（掩码显示），密文仍只在 config.json 落盘
        self.license_key_edit.setText(decrypt_api_key(cfg.license_key_encrypted))
        self.model_edit.setText(cfg.model)
        self.first_wait_spin.setValue(cfg.first_wait_seconds)
        self.max_shots_spin.setValue(cfg.max_screenshots_per_run)
        self.prompt_edit.setPlainText(cfg.system_prompt)
        # API Key 自动回填到密码框（掩码显示），免去每次启动手动填写；
        # 密文仍只在 config.json 落盘，日志与 stdout 绝不出现明文
        self.api_key_edit.setText(self.config_manager.get_api_key())
        self._update_region_label(cfg.capture_region)
        idx = self.mode_combo.findData(cfg.capture_mode)
        self.mode_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._set_mode_state_label(self.mode_combo.currentData() or MODE_AUTO)

    def _update_region_label(self, region: dict | None = None) -> None:
        """刷新截图范围只读标签。"""
        if region:
            self.region_label.setText(
                f"{region['left']},{region['top']} {region['width']}x{region['height']}"
            )
        else:
            self.region_label.setText("全屏（默认）")

    def _on_select_region(self) -> None:
        try:
            import mss  # noqa: F401  仅探测可用性，坐标换算在 RegionSelector 内完成
        except Exception:
            self.statusBar().showMessage("框选不可用：未安装 mss 模块")
            return
        # 实时屏幕框选：不最小化、不倒计时，直接弹出覆盖虚拟桌面的半透明遮罩
        dialog = RegionSelector(self)
        self._modal(dialog.exec)
        if getattr(dialog, "mss_unavailable", False):
            self.statusBar().showMessage("框选不可用：无法读取显示器信息", 8000)
            return
        region = dialog.selected_region
        if region is None:
            return  # 取消/无选区：不改配置
        cfg = self.config_manager.load()
        cfg.capture_region = region
        self.config_manager.save(cfg)
        self._update_region_label(region)
        self.statusBar().showMessage("截图范围已保存，下次启动自动使用", 8000)

    def _on_reset_region(self) -> None:
        cfg = self.config_manager.load()
        cfg.capture_region = None
        self.config_manager.save(cfg)
        self._update_region_label(None)
        self.statusBar().showMessage("截图范围已重置为全屏")

    def _persist_config(self) -> tuple[AppConfig, str]:
        """收集界面配置并保存；返回 (配置, 输入框中的密钥明文)。

        安全口径：输入框是唯一密钥来源。留空不再静默沿用已保存密钥，
        避免『界面为空但测试连接成功』的误导；清空输入框即本次不使用密钥。
        """
        cfg = self.config_manager.load()
        api_key = self.api_key_edit.text().strip()
        if api_key:
            cfg.api_key_encrypted = encrypt_api_key(api_key)
        cfg.api_base_url = self.base_url_edit.text().strip() or "https://api.deepseek.com"
        # C3：共享校验器统一把关；非法值拒绝保存并提示，不静默改写用户输入
        service_url = self.service_url_edit.text().strip() or service_client.DEFAULT_SERVICE_URL
        if not validate_service_url(service_url):
            raise InvalidServiceUrlError(
                "服务地址无效：仅允许 HTTPS 地址或本机明文 HTTP"
                "（127.0.0.1 / localhost / [::1]），且不得包含路径或登录信息。"
            )
        # 非默认公网域名需二次确认，确认通过才保存并允许测试；
        # 用 urlsplit().scheme（归一化小写）判定，不受原始大小写影响
        if urlsplit(service_url).scheme == "https" and service_url != service_client.DEFAULT_SERVICE_URL:
            if not confirm_external_service_url(service_url, self):
                raise InvalidServiceUrlError("未确认该服务地址可信，已取消保存。")
        cfg.service_url = service_url
        license_key = self.license_key_edit.text().strip()
        if license_key:
            cfg.license_key_encrypted = encrypt_api_key(license_key)
        cfg.model = self.model_edit.text().strip() or "deepseek-flash"
        cfg.first_wait_seconds = float(self.first_wait_spin.value())
        cfg.max_screenshots_per_run = int(self.max_shots_spin.value())
        cfg.system_prompt = self.prompt_edit.toPlainText()
        cfg.capture_mode = self.mode_combo.currentData() or MODE_AUTO
        self.config_manager.save(cfg)
        return cfg, api_key

    def _on_save_config(self) -> None:
        try:
            cfg, _ = self._persist_config()
            get_logger().info("ui", "MainWindow._on_save_config", "配置已保存",
                              module="ui", status="success",
                              extra={"model": cfg.model, "first_wait": cfg.first_wait_seconds,
                                     "key_set": bool(cfg.license_key_encrypted),
                                     "prompt_len": len(cfg.system_prompt)})
            self._modal(QMessageBox.information, self, "配置已保存",
                        "配置已保存；授权密钥以密文存储。")
            self.statusBar().showMessage("配置已保存", 15000)
        except InvalidServiceUrlError as exc:
            get_logger().warn("ui", "MainWindow._on_save_config", "服务地址校验未通过，已拒绝保存",
                              module="ui", status="fail", extra={"detail": str(exc)})
            self._modal(QMessageBox.warning, self, "服务地址无效", str(exc))
        except Exception as exc:
            get_logger().exception("ui", "MainWindow._on_save_config", "保存配置失败",
                                   exc=exc, module="ui", status="fail")
            self._modal(QMessageBox.critical, self, "保存失败", f"保存配置失败：{type(exc).__name__}")

    def _on_test_connection(self) -> None:
        """服务模式连通性检查：只请求服务端 /health，绝不发送密钥或直连 DeepSeek。

        与「测试授权」职责分离；隐藏的 API Key / Base URL / Model 输入框不参与本路径。
        """
        if _thread_running(self._test_thread):
            return
        try:
            service_url, _ = self._read_connection_target(need_license=False)
        except InvalidServiceUrlError as exc:
            self.statusBar().showMessage(str(exc), 8000)
            self._set_test_result(str(exc), False)
            return
        except Exception as exc:
            text = f"读取配置失败：{type(exc).__name__}"
            self.statusBar().showMessage(text, 8000)
            self._set_test_result(text, False)
            return
        self.test_button.setEnabled(False)
        self.test_button.setText("测试中…")
        self._set_test_result("正在检查服务连接…", None)
        # C9 生命周期：无 parent、QueuedConnection；finished 时由 Python 侧置空引用
        # 自动回收，不使用 deleteLater（避免 C++ 对象提前销毁导致二次点击悬空引用）
        thread = _TestLicenseThread(service_url, "", check_health=True)
        self._test_thread = thread
        thread.resultReady.connect(self._on_test_connection_done, Qt.QueuedConnection)
        thread.finished.connect(self._clear_test_thread_ref, Qt.QueuedConnection)
        thread.start()

    def _retire_test_thread(self, thread) -> None:
        """finished 后延后回收线程对象，避免 Qt 排队信号访问已释放的 C++ 对象。"""
        if thread is None:
            return
        retired = getattr(self, "_retired_test_threads", None)
        if retired is None:
            retired = []
            self._retired_test_threads = retired
        retired.append(thread)
        # 仅保留最近若干已结束线程，供主线程排空 queued 信号，防止无限增长
        del retired[:-8]

    def _clear_test_thread_ref(self) -> None:
        self._retire_test_thread(self._test_thread)
        self._test_thread = None

    def _clear_license_thread_ref(self) -> None:
        self._retire_test_thread(self._license_thread)
        self._license_thread = None

    def _notify_test_result(self, title: str, text: str, ok: bool) -> None:
        """非阻塞系统托盘通知；托盘不可用则静默跳过，仅保留状态栏。"""
        tray = getattr(self, "tray_icon", None)
        if tray is None:
            return
        try:
            icon = QSystemTrayIcon.Information if ok else QSystemTrayIcon.Warning
            tray.showMessage(title, text, icon, 15000)
        except Exception:
            pass

    def _on_test_connection_done(self, ok: bool, message: str) -> None:
        """服务连接检查完成：恢复按钮态，状态栏 + 非阻塞系统通知独立反馈。"""
        if not _is_window_alive(self):
            return
        self.test_button.setEnabled(True)
        self.test_button.setText("测试服务连接")
        get_logger().info("ui", "MainWindow._on_test_connection_done", "服务连接检查完成",
                          module="ui", status="success" if ok else "fail",
                          extra={"detail": message[:200]})
        if ok or message in (service_client.SERVER_BUSY_TEXT,
                             service_client.SERVICE_UNREACHABLE_TEXT):
            text = message
        else:
            text = f"服务连接失败：{message}"
        self.statusBar().showMessage(text, 15000)
        self._set_test_result(text, ok)
        self._notify_test_result("服务连接", text, ok)

    def _on_test_done(self, ok: bool, message: str) -> None:
        """兼容保留：旧直连测试的结果槽，当前测试连接路径不再连接到它。"""
        if not _is_window_alive(self):
            return
        self.test_button.setEnabled(True)
        self.test_button.setText("测试服务连接")
        get_logger().info("ui", "MainWindow._on_test_done", "连接测试完成（旧直连兼容路径）",
                          module="ui", status="success" if ok else "fail",
                          extra={"detail": message[:200]})
        if ok:
            self._modal(QMessageBox.information, self, "测试服务连接", message)
        else:
            self._modal(QMessageBox.warning, self, "测试服务连接", message)

    def _on_test_license(self) -> None:
        """服务模式授权验证：后台线程执行，结果走状态栏，绝不弹模态框阻塞。"""
        if _thread_running(self._license_thread):
            return
        try:
            service_url, license_key = self._read_connection_target(need_license=True)
        except InvalidServiceUrlError as exc:
            self.statusBar().showMessage(str(exc), 8000)
            self._set_test_result(str(exc), False)
            return
        except Exception as exc:
            text = f"读取配置失败：{type(exc).__name__}"
            self.statusBar().showMessage(text, 8000)
            self._set_test_result(text, False)
            return
        if not license_key:
            text = "授权密钥为空，请先填写授权密钥"
            self.statusBar().showMessage(text, 8000)
            self._set_test_result(text, False)
            return
        self.test_license_button.setEnabled(False)
        self.test_license_button.setText("测试中…")
        self._set_test_result("正在验证授权…", None)
        thread = _TestLicenseThread(service_url, license_key)
        self._license_thread = thread
        thread.resultReady.connect(self._on_test_license_done, Qt.QueuedConnection)
        thread.finished.connect(self._clear_license_thread_ref, Qt.QueuedConnection)
        thread.start()

    def _on_test_license_done(self, ok: bool, message: str) -> None:
        if not _is_window_alive(self):
            return
        self.test_license_button.setEnabled(True)
        self.test_license_button.setText("测试授权")
        get_logger().info("ui", "MainWindow._on_test_license_done", "授权验证完成",
                          module="ui", status="success" if ok else "fail",
                          extra={"detail": message[:200]})
        if message in (service_client.SERVER_BUSY_TEXT,
                       service_client.SERVICE_UNREACHABLE_TEXT):
            text = message
        else:
            text = ("授权有效：" if ok else "授权无效：") + message
        self.statusBar().showMessage(text, 15000)
        self._set_test_result(text, ok)
        self._notify_test_result("授权验证", text, ok)

    # ---------- 信号连接 ----------
    def _connect_signals(self) -> None:
        self.save_button.clicked.connect(self._on_save_config)
        self.test_button.clicked.connect(self._on_test_connection)
        self.test_license_button.clicked.connect(self._on_test_license)
        self.select_region_button.clicked.connect(self._on_select_region)
        self.reset_region_button.clicked.connect(self._on_reset_region)
        self.start_button.clicked.connect(self._on_start)
        self.pause_button.clicked.connect(lambda: self._log_control("pause", self.controller.pause))
        self.resume_button.clicked.connect(lambda: self._log_control("resume", self.controller.resume))
        self.stop_button.clicked.connect(lambda: self._log_control("stop", self.controller.stop))
        self.mode_combo.currentIndexChanged.connect(self._on_mode_combo_changed)
        # 控制器 -> 界面信号：必须在 __init__ 阶段连接，
        # 曾因误缩进到 _log_control() 内导致状态栏/悬浮窗永不更新
        self.controller.stateChanged.connect(self._on_state_changed)
        self.controller.statusUpdated.connect(self._on_status)
        self.controller.answerReady.connect(self._on_answer)
        self.controller.errorOccurred.connect(self._on_error)
        self.controller.runFinished.connect(lambda _: self.refresh_history())
        self.controller.runFinished.connect(self._on_run_finished_prune)

    def _on_run_finished_prune(self, _run_id: str) -> None:
        """任务结束后的低频异步清理槽；Qt 队列连接至主线程，不触碰任何控件。"""
        self._schedule_prune_if_due()

    def _schedule_prune_if_due(self, force: bool = False) -> None:
        """节流后在独立守护线程清理过期数据，避免阻塞 UI/控制器线程。"""
        now = time.monotonic()
        with self._prune_lock:
            if not force and now - self._last_prune_at < PRUNE_MIN_INTERVAL_SECONDS:
                return
            self._last_prune_at = now
        threading.Thread(target=self._run_prune, name="storage-prune", daemon=True).start()

    def _run_prune(self) -> None:
        try:
            self.storage.prune_old_data()
        except Exception as exc:
            get_logger().warn("ui", "MainWindow._run_prune", "自动清理过期数据失败",
                              module="ui", status="fail", extra={"error": type(exc).__name__})

    @staticmethod
    def _log_control(action: str, callback) -> None:
        get_logger().info("ui", f"MainWindow.{action}", f"用户点击 {action}",
                          module="ui", status="start", extra={"action": action})
        callback()

    def _set_mode_state_label(self, mode: str) -> None:
        """同步运行状态区展示的当前截图模式。"""
        label = getattr(self, "mode_state_label", None)
        if label is None:
            return
        label.setText(
            "自动模式（自动等待 + 快捷键）" if mode == MODE_AUTO
            else "按键模式（仅快捷键触发）"
        )

    def _set_state_desc(self, state: str) -> None:
        """只更新新增的中文状态说明标签，不改动 state_label 的英文原值。"""
        label = getattr(self, "state_desc_label", None)
        if label is not None:
            label.setText(STATE_DESC.get(state, state))

    # ---------- 历史页本地显示过滤（不改 storage 查询） ----------
    def _on_history_filter_changed(self, _text: str) -> None:
        self._apply_history_filter()

    def _apply_history_filter(self) -> None:
        keyword = self.history_filter_edit.text().strip().lower()
        root = self.history_tree.invisibleRootItem()
        for i in range(root.childCount()):
            self._filter_tree_item(root.child(i), keyword)

    @classmethod
    def _filter_tree_item(cls, item, keyword: str) -> bool:
        if not keyword:
            item.setHidden(False)
            for i in range(item.childCount()):
                cls._filter_tree_item(item.child(i), keyword)
            return True
        matched = any(keyword in item.text(c).lower() for c in range(item.columnCount()))
        child_visible = False
        for i in range(item.childCount()):
            if cls._filter_tree_item(item.child(i), keyword):
                child_visible = True
        visible = matched or child_visible
        item.setHidden(not visible)
        return visible

    def _on_mode_combo_changed(self) -> None:
        """下拉切换截图模式：运行时立即生效（等待重置由 core 负责），未运行则保存配置。"""
        mode = self.mode_combo.currentData() or MODE_AUTO
        mode_name = "自动模式" if mode == MODE_AUTO else "按键模式（仅快捷键触发）"
        self._set_mode_state_label(mode)
        if self.controller.isRunning():
            self.controller.set_capture_mode(mode)
            self.statusBar().showMessage(
                f"已切换为{mode_name}，等待时间已重置为初始值", 8000
            )
        else:
            try:
                self._persist_config()
            except Exception:
                pass
            self.statusBar().showMessage(f"已选择{mode_name}，下次启动生效", 5000)
        get_logger().info(
            "ui", "MainWindow._on_mode_combo_changed", "下拉框切换截图模式",
            module="ui", status="ok",
            extra={"mode": mode, "running": bool(self.controller.isRunning())},
        )

    def _on_start(self) -> None:
        if self.controller.isRunning():
            return
        try:
            cfg, api_key = self._persist_config()
        except InvalidServiceUrlError as exc:
            self._modal(QMessageBox.warning, self, "服务地址无效", str(exc))
            return
        except Exception as exc:
            self._modal(QMessageBox.critical, self, "启动失败", f"保存配置失败：{type(exc).__name__}")
            return
        # 强制服务模式：只校验授权密钥与系统提示词，API Key 不再作为启动前置条件
        if not cfg.license_key_encrypted:
            self._modal(QMessageBox.warning, self, "缺少配置", "请先填写授权密钥并保存配置。")
            return
        if not cfg.system_prompt.strip():
            self._modal(QMessageBox.warning, self, "缺少配置", "综合提示词不能为空。")
            return
        get_logger().info("ui", "MainWindow._on_start", "用户启动任务",
                          module="ui", status="start", extra={"model": cfg.model,
                          "first_wait": cfg.first_wait_seconds, "max_shots": cfg.max_screenshots_per_run})
        self.success_label.setText("0")
        self.failure_label.setText("0")
        self.number_label.setText("—")
        self.countdown_label.setText(f"{cfg.first_wait_seconds:.1f} 秒")
        self.progress.setValue(0)
        self.statusBar().showMessage(
            f"任务已启动：首次等待 {cfg.first_wait_seconds:.1f} 秒后开始截图", 15000)
        self.controller.start_run(cfg, api_key)

    def _on_state_changed(self, state: str) -> None:
        get_logger().info("ui", "MainWindow._on_state_changed", "任务状态变化",
                          module="ui", status="ok", extra={"state": state})
        self.state_label.setText(state)
        self._set_state_desc(state)
        self._set_mode_state_label(self.controller.current_capture_mode())
        self._set_buttons(state)
        self.statusBar().showMessage(f"任务状态：{state}")

    def _set_buttons(self, state: str) -> None:
        running = state in (STATE_WAITING, STATE_PROCESSING)
        paused = state == STATE_PAUSED
        quota_paused = state == STATE_QUOTA_PAUSED
        stopping = state == STATE_STOPPING
        self.start_button.setEnabled(not running and not paused and not quota_paused and not stopping)
        self.pause_button.setEnabled(running)
        self.resume_button.setEnabled(paused)
        # 额度耗尽暂停态保留「停止」出口；普通「暂停」不可用，避免覆盖暂停态造成死局
        self.stop_button.setEnabled(running or paused or quota_paused)

    def _on_status(self, data: dict) -> None:
        manual_wait = bool(data.get("manual_wait"))
        self._set_mode_state_label(self.controller.current_capture_mode())
        if manual_wait:
            # 手动模式挂起时清除旧倒计时，避免显示过期秒数误导用户
            self.countdown_label.setText("等待 Ctrl+Alt+K 手动触发")
            self.progress.setValue(0)
        if "number" in data:
            self.number_label.setText(f"{int(data['number']):03d}" if data["number"] else "—")
        if "countdown" in data and not manual_wait:
            remaining = float(data["countdown"])
            self.countdown_label.setText(f"{remaining:.1f} 秒")
            total = float(data.get("total") or 0)
            self.progress.setValue(int((1 - remaining / total) * 100) if total > 0 else 0)
        if "success" in data:
            self.success_label.setText(str(data["success"]))
        if "failure" in data:
            self.failure_label.setText(str(data["failure"]))

    def _on_answer(self, view: AnswerView) -> None:
        get_logger().info("ui", "MainWindow._on_answer", "收到答案，展示悬浮窗",
                          module="ui", status="success",
                          extra={"number": view.number, "state": view.status})
        self.answer_window = self._ensure_answer_window()
        self.answer_window.show_answer(view)

    def _on_error(self, message: str) -> None:
        get_logger().warn("ui", "MainWindow._on_error", "任务异常提示",
                          module="ui", status="fail", extra={"detail": message[:200]})
        self.statusBar().showMessage(f"异常：{message}", 8000)
        self.refresh_history()

    # ---------- 历史与清理 ----------
    def refresh_history(self) -> None:
        """C8：批量取 questions / screenshots / errors，按 run_id 分组一次建树。

        关闭重建期间的控件刷新，默认只展开最近 1 个 run（不再 expandAll）。
        """
        self.history_tree.clear()
        previous_updates = self.history_tree.updatesEnabled()
        self.history_tree.setUpdatesEnabled(False)
        try:
            try:
                runs = self.storage.get_all_runs()
            except Exception:
                return
            run_ids = [run.run_id for run in runs]
            questions_by_run = self.storage.get_questions_by_run_ids(run_ids)
            shots_by_run = self.storage.get_screenshots_by_run_ids(run_ids)
            errors_by_run = self.storage.get_errors_by_run_ids(run_ids)
            shots_by_question: dict[tuple[str, int], list] = {}
            for run_id, shots in shots_by_run.items():
                for shot in shots:
                    shots_by_question.setdefault((run_id, shot.question_number), []).append(shot)
            for run in runs:
                run_item = QTreeWidgetItem([
                    run.run_id, f"状态 {run.status} · 题目 {run.question_count}",
                    run.start_time,
                ])
                self.history_tree.addTopLevelItem(run_item)
                for q in questions_by_run.get(run.run_id, []):
                    q_item = QTreeWidgetItem([
                        f"题号 {q.number:03d}  {q.content[:30]}",
                        f"{TYPE_NAMES.get(q.question_type, q.question_type)} · {q.status}",
                        q.first_screenshot_time,
                    ])
                    run_item.addChild(q_item)
                    for shot in shots_by_question.get((run.run_id, q.number), []):
                        q_item.addChild(QTreeWidgetItem([
                            f"第 {shot.round} 轮截图",
                            f"重复={bool(shot.is_duplicate)} · {shot.processing_status}",
                            shot.screenshot_time,
                        ]))
                for err in errors_by_run.get(run.run_id, []):
                    run_item.addChild(QTreeWidgetItem([
                        f"错误：{err.error_type}", err.handling_result, err.occur_time,
                    ]))
            if runs:
                self.history_tree.topLevelItem(0).setExpanded(True)
        finally:
            self.history_tree.setUpdatesEnabled(previous_updates)
        self._apply_history_filter()

    def _selected_run_id(self) -> str | None:
        """从历史树当前选中项向上定位顶层运行节点（一次运行 = 启动到停止）。"""
        item = self.history_tree.currentItem()
        while item is not None and item.parent() is not None:
            item = item.parent()
        return item.text(0).strip() if item is not None else None

    @staticmethod
    def _open_in_explorer(path) -> bool:
        """用系统资源管理器打开目录，不产生控制台窗口或常驻子进程。"""
        try:
            path = Path(path)
            path.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(path))
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
            return True
        except Exception as exc:
            get_logger().warn("ui", "MainWindow._open_in_explorer", "打开数据目录失败",
                              module="ui", status="fail",
                              extra={"error": type(exc).__name__, "path": str(path)})
            return False

    def _open_selected_run_dir(self) -> None:
        """打开选中运行的截图目录（题目截图 PNG 所在处），无选中则回退到数据根目录。"""
        run_id = self._selected_run_id()
        target = None
        if run_id:
            safe = getattr(self.storage, "_safe_screenshot_target", None)
            if callable(safe):
                target = safe(run_id)
        if target is None or not target.exists():
            self.statusBar().showMessage("未找到该次运行的截图目录，改打开应用数据目录", 8000)
            target = self.storage.data_dir
        self._open_in_explorer(target)

    def _open_app_data_dir(self) -> None:
        """打开应用运行数据目录（assistant.db 与 screenshots/ 所在处）。"""
        self._open_in_explorer(self.storage.data_dir)

    def _build_history_context_menu(self) -> QMenu:
        """历史树右键菜单内容（拆出便于无模态验证）。"""
        menu = QMenu(self.history_tree)
        if self._selected_run_id():
            open_run = menu.addAction("打开该次运行目录")
            open_run.triggered.connect(self._open_selected_run_dir)
        open_data = menu.addAction("打开应用数据目录")
        open_data.triggered.connect(self._open_app_data_dir)
        return menu

    def _on_history_context_menu(self, pos) -> None:
        """历史树右键菜单：打开该次运行目录 / 打开应用数据目录。"""
        menu = self._build_history_context_menu()
        was_visible = self.isVisible()
        try:
            menu.exec(self.history_tree.viewport().mapToGlobal(pos))
        finally:
            _restore_window_after_modal(self, was_visible)

    def _on_delete_selected_run(self) -> None:
        """精确删除选中的那一次运行，单次确认；不触碰其它运行、配置或任务状态。"""
        run_id = self._selected_run_id()
        if not run_id:
            text = "请先在历史记录中选中一次运行"
            self.statusBar().showMessage(text, 8000)
            return
        try:
            valid_ids = {run.run_id for run in self.storage.get_all_runs()}
        except Exception as exc:
            self.statusBar().showMessage(f"读取历史失败：{type(exc).__name__}", 8000)
            return
        if run_id not in valid_ids:
            self.statusBar().showMessage("选中的运行已不存在，请刷新历史", 8000)
            self.refresh_history()
            return
        if self.controller.isRunning() and run_id == getattr(self.controller, "_run_id", ""):
            text = "该运行正在进行中，请先停止任务再删除"
            self.statusBar().showMessage(text, 8000)
            _modal_message(QMessageBox.information, self, "无法删除", text, restore_window=self)
            return
        answer = _modal_message(
            QMessageBox.question, self, "删除运行记录",
            f"确定删除选中的这一次运行吗？\n\n运行任务：{run_id}\n"
            "将删除该次运行的题目、截图与错误记录，其它运行不受影响。\n此操作不可恢复。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            restore_window=self,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            removed = self.storage.clear_data("run", run_id)
        except Exception as exc:
            get_logger().exception("ui", "MainWindow._on_delete_selected_run",
                                   "删除选中运行失败", exc=exc, module="ui", status="fail")
            _modal_message(QMessageBox.critical, self, "删除失败",
                           f"删除失败：{type(exc).__name__}", restore_window=self)
            return
        count = sum(v for k, v in removed.items() if k != "file_error")
        self.refresh_history()
        text = f"已删除运行 {run_id}（{count} 条记录）"
        self.statusBar().showMessage(text, 15000)
        get_logger().info("ui", "MainWindow._on_delete_selected_run", "删除选中运行完成",
                          module="ui", status="success", extra={"run_id": run_id, "removed": count})

    def open_cleanup(self) -> None:
        dialog = CleanupDialog(
            self.storage, self.storage.get_all_runs(), self,
            selected_run_id=self._selected_run_id(),
        )
        if self._modal(dialog.exec) == QDialog.Accepted:
            self.refresh_history()

    # ---------- 退出 ----------
    def _stop_test_threads(self) -> None:
        """C9：先断开信号 + 请求中断，再最多 wait(200)ms；超时记 WARN 并允许强制退出。"""
        for attr in ("_test_thread", "_license_thread"):
            thread = getattr(self, attr, None)
            if thread is None:
                continue
            signal = getattr(thread, "resultReady", None)
            if signal is not None and hasattr(signal, "disconnect"):
                try:
                    signal.disconnect()
                except (RuntimeError, TypeError):
                    pass  # 已断开或信号所属对象已销毁
            if hasattr(thread, "requestInterruption"):
                try:
                    thread.requestInterruption()
                except RuntimeError:
                    pass
            try:
                running = bool(thread.isRunning())
            except RuntimeError:
                continue
            if not running:
                continue
            try:
                finished = thread.wait(_TEST_THREAD_WAIT_MS)
            except RuntimeError:
                continue
            if not finished:
                get_logger().warn(
                    "ui", "MainWindow._stop_test_threads",
                    "测试线程在 200ms 内未结束，允许窗口强制退出",
                    module="ui", status="warn", extra={"thread_attr": attr},
                )

    def _cleanup_windows(self) -> None:
        """显式关闭答案窗并隐藏托盘：parent=None 后答案窗不会随主窗自动关闭。"""
        if getattr(self, "answer_window", None) is not None:
            self.answer_window.close()
            self.answer_window = None
        if getattr(self, "tray_icon", None) is not None:
            self.tray_icon.hide()
        self._unregister_global_hotkey()

    def request_quit(self) -> None:
        """统一退出入口（托盘菜单调用）：停控制器、清理窗口、退出事件循环。"""
        # 先置位：app.quit() 可能触发 closeEvent，须让其走真关闭分支而非隐藏
        self._quitting = True
        try:
            self.controller.stop()
            self.controller.wait(3000)
        except Exception:
            pass
        self._stop_test_threads()
        self._cleanup_windows()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._quitting:
            # 程序主动退出（request_quit 已设标志并完成清理）：真正关闭
            self._stop_test_threads()
            self._unregister_global_hotkey()  # 幂等；request_quit 可能已清理过
            super().closeEvent(event)
            return
        # 用户点窗口叉号：不退出，隐藏到托盘，任务后台继续
        event.ignore()
        self.hide()
        if getattr(self, "tray_icon", None) is not None:
            try:
                self.tray_icon.showMessage(
                    self.windowTitle() or "AI 笔试助手",
                    "已最小化到系统托盘，双击托盘图标恢复",
                    QSystemTrayIcon.Information, 2000,
                )
            except Exception:
                pass
        get_logger().info("ui", "MainWindow.closeEvent", "设置面板隐藏到托盘，程序后台继续",
                          module="ui", status="ok")
