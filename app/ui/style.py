"""现代浅色卡片式设计的集中令牌与 QSS（纯 Python，零新增资源/依赖）。

PyInstaller 通过 app.main / app.ui.main_window 的 import 自动收集本模块，
无需修改 deploy/client.spec。答案窗的透明链由局部样式与 APP_QSS 的工具栏
半透明胶囊规则共同保障：QMainWindow / QToolBar 在全局 QSS 中保持透明。
"""

from __future__ import annotations

from PySide6.QtWidgets import QApplication, QFrame, QLabel, QVBoxLayout

# ---------- 设计令牌 ----------
COLOR_PRIMARY = "#2563eb"
COLOR_PRIMARY_HOVER = "#1d4ed8"
COLOR_PRIMARY_SOFT = "#eff6ff"
COLOR_PRIMARY_BORDER = "#dbeafe"
COLOR_TEXT = "#1e293b"
COLOR_TEXT_MUTED = "#64748b"
COLOR_BORDER = "#e2e8f0"
COLOR_CARD = "#ffffff"
COLOR_PAGE = "#f1f5f9"
COLOR_SUBTLE = "#f8fafc"
COLOR_SUCCESS = "#15803d"
COLOR_SUCCESS_SOFT = "#ecfdf5"
COLOR_WARNING = "#b45309"
COLOR_WARNING_SOFT = "#fffbeb"
COLOR_DANGER = "#dc2626"
COLOR_DANGER_SOFT = "#fef2f2"
RADIUS = 8
RADIUS_PX = "8px"
SPACE_SM = 8
SPACE_MD = 12
SPACE_LG = 16
FONT_FAMILY = '"Microsoft YaHei", "Segoe UI"'

# 答案窗工具栏按钮：半透明浅灰胶囊，绝不整块遮挡下层页面
TOOLBAR_BUTTON_QSS = """
QToolBar { background: transparent; border: 0; }
QToolBar QToolButton {
    background: rgba(245, 247, 250, 0.72);
    border: 1px solid rgba(203, 213, 225, 0.7);
    border-radius: 6px;
    color: #243b53;
    padding: 4px 10px;
    font-weight: 600;
}
QToolBar QToolButton:hover {
    background: rgba(235, 242, 250, 0.9);
    color: #1d4ed8;
}
QToolBar QToolButton:pressed { background: rgba(219, 234, 254, 0.9); }
"""

APP_QSS = f"""
QWidget {{
    font-family: {FONT_FAMILY};
    font-size: 13px;
    color: {COLOR_TEXT};
}}
QMainWindow {{ background: transparent; }}
QMainWindow#main_window {{ background: {COLOR_PAGE}; }}
QWidget#root {{ background: {COLOR_PAGE}; }}
QStatusBar {{
    background: {COLOR_CARD};
    border-top: 1px solid {COLOR_BORDER};
    color: {COLOR_TEXT_MUTED};
}}
QStatusBar::item {{ border: 0; }}

/* 顶部品牌头 */
QFrame#brand_header {{
    background: {COLOR_PRIMARY_SOFT};
    border: 1px solid {COLOR_PRIMARY_BORDER};
    border-radius: {RADIUS_PX};
}}
QLabel#brand_title {{ color: {COLOR_TEXT}; font-size: 20px; font-weight: 700; }}
QLabel#brand_subtitle {{ color: {COLOR_TEXT_MUTED}; font-size: 12px; }}
QLabel#brand_version {{
    color: {COLOR_PRIMARY}; background: {COLOR_CARD};
    border: 1px solid {COLOR_PRIMARY_BORDER};
    border-radius: {RADIUS_PX}; padding: 4px 12px;
    font-size: 12px; font-weight: 700;
}}

/* 卡片与分组 */
QFrame#card, QGroupBox {{
    background: {COLOR_CARD};
    border: 1px solid {COLOR_BORDER};
    border-radius: {RADIUS_PX};
    padding: {SPACE_MD}px;
}}
QGroupBox {{ margin-top: 14px; font-weight: 600; }}
QGroupBox::title {{
    subcontrol-origin: margin; subcontrol-position: top left;
    left: 10px; padding: 0 6px; color: {COLOR_TEXT}; font-weight: 600;
}}
QFrame#metric_card {{
    background: {COLOR_SUBTLE};
    border: 1px solid {COLOR_BORDER};
    border-radius: {RADIUS_PX};
    padding: {SPACE_SM}px {SPACE_MD}px;
}}
QFrame#hint_card {{
    background: {COLOR_SUBTLE};
    border: 1px solid {COLOR_BORDER};
    border-radius: {RADIUS_PX};
    padding: 10px {SPACE_MD}px;
}}
QLabel#card_title {{ color: {COLOR_TEXT}; font-size: 14px; font-weight: 700; }}
QLabel#metric_caption {{ color: {COLOR_TEXT_MUTED}; font-size: 12px; }}
QLabel#metric_value {{ color: {COLOR_TEXT}; font-size: 18px; font-weight: 700; }}
QLabel#mode_state_label {{ color: {COLOR_TEXT}; font-size: 13px; font-weight: 600; }}
QLabel#state_desc_label {{ color: {COLOR_TEXT_MUTED}; font-size: 12px; }}
QLabel#success_value {{ color: {COLOR_SUCCESS}; font-size: 18px; font-weight: 700; }}
QLabel#failure_value {{ color: {COLOR_DANGER}; font-size: 18px; font-weight: 700; }}
QLabel#shortcut_hint_label {{ color: {COLOR_PRIMARY}; font-size: 12px; font-weight: 600; }}
QLabel#security_hint, QLabel#hint_text {{
    color: {COLOR_TEXT_MUTED}; font-size: 12px;
}}
QLabel#test_result_label {{ color: {COLOR_TEXT_MUTED}; font-size: 12px; }}
QLabel#test_result_label[result="ok"] {{ color: {COLOR_SUCCESS}; font-weight: 600; }}
QLabel#test_result_label[result="fail"] {{ color: {COLOR_DANGER}; font-weight: 600; }}

/* 标签页 */
QTabWidget::pane {{
    border: 1px solid {COLOR_BORDER};
    border-radius: {RADIUS_PX};
    background: {COLOR_PAGE};
    top: -1px;
}}
QTabBar::tab {{
    background: transparent; color: {COLOR_TEXT_MUTED};
    border: 1px solid transparent; border-radius: {RADIUS_PX};
    padding: 7px 18px; margin-right: 4px; font-weight: 600;
}}
QTabBar::tab:hover {{ color: {COLOR_PRIMARY}; background: {COLOR_PRIMARY_SOFT}; }}
QTabBar::tab:selected {{
    background: {COLOR_CARD}; color: {COLOR_PRIMARY};
    border: 1px solid {COLOR_BORDER};
}}

/* 输入控件
   注意：Qt 6.12 下任何命中自旋框（含 ::up-button 子控件）的 QSS 都会与
   NoButtons 冲突，把内部 QLineEdit 压成 1px 宽，导致默认值不可见且无法键盘输入。
   因此这两个控件保留系统原生样式。 */
QLineEdit, QPlainTextEdit, QComboBox {{
    background: {COLOR_CARD}; border: 1px solid {COLOR_BORDER};
    border-radius: {RADIUS_PX}; padding: 6px 10px;
    color: {COLOR_TEXT}; selection-background-color: {COLOR_PRIMARY_SOFT};
}}
QLineEdit:hover, QPlainTextEdit:hover, QComboBox:hover {{ border: 1px solid #cbd5e1; }}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus {{ border: 1px solid {COLOR_PRIMARY}; }}
QLineEdit::placeholder {{ color: #94a3b8; }}
QPlainTextEdit {{ padding: 8px 10px; }}
QComboBox::drop-down {{ border: 0; width: 22px; }}
QComboBox::down-arrow {{
    image: none; border-left: 5px solid transparent;
    border-right: 5px solid transparent; border-top: 6px solid {COLOR_TEXT_MUTED};
    margin-right: 6px;
}}
QComboBox QAbstractItemView {{
    background: {COLOR_CARD}; border: 1px solid {COLOR_BORDER};
    border-radius: {RADIUS_PX}; selection-background-color: {COLOR_PRIMARY_SOFT};
    color: {COLOR_TEXT}; padding: 4px;
}}

/* 按钮（primary / danger 属性变体） */
QPushButton {{
    background: {COLOR_CARD}; color: {COLOR_TEXT};
    border: 1px solid {COLOR_BORDER}; border-radius: {RADIUS_PX};
    padding: 7px 16px; font-weight: 600;
}}
QPushButton:hover {{ background: {COLOR_PRIMARY_SOFT}; border: 1px solid #bfdbfe; color: {COLOR_PRIMARY}; }}
QPushButton:pressed {{ background: {COLOR_PRIMARY_BORDER}; }}
QPushButton:disabled {{ background: {COLOR_SUBTLE}; color: #94a3b8; border: 1px solid {COLOR_BORDER}; }}
QPushButton[primary="true"] {{
    background: {COLOR_PRIMARY}; color: {COLOR_CARD}; border: 1px solid {COLOR_PRIMARY};
}}
QPushButton[primary="true"]:hover {{
    background: {COLOR_PRIMARY_HOVER}; border: 1px solid {COLOR_PRIMARY_HOVER}; color: {COLOR_CARD};
}}
QPushButton[primary="true"]:pressed {{ background: #1e40af; }}
QPushButton[primary="true"]:disabled {{
    background: #93c5fd; color: {COLOR_CARD}; border: 1px solid #93c5fd;
}}
QPushButton[danger="true"] {{
    background: {COLOR_DANGER}; color: {COLOR_CARD}; border: 1px solid {COLOR_DANGER};
}}
QPushButton[danger="true"]:hover {{
    background: #b91c1c; border: 1px solid #b91c1c; color: {COLOR_CARD};
}}
QPushButton[danger="true"]:disabled {{
    background: #fca5a5; color: {COLOR_CARD}; border: 1px solid #fca5a5;
}}

/* 进度条 */
QProgressBar {{
    background: {COLOR_BORDER}; border: 0; border-radius: {RADIUS_PX};
    height: 10px; text-align: center; color: {COLOR_TEXT}; font-size: 10px;
}}
QProgressBar::chunk {{ background: {COLOR_PRIMARY}; border-radius: {RADIUS_PX}; }}

/* 历史树与滚动条 */
QTreeWidget {{
    background: {COLOR_CARD}; alternate-background-color: {COLOR_SUBTLE};
    border: 1px solid {COLOR_BORDER}; border-radius: {RADIUS_PX};
    outline: 0; padding: 4px;
}}
QTreeWidget::item {{ padding: 4px 6px; border: 0; color: {COLOR_TEXT}; }}
QTreeWidget::item:selected {{ background: {COLOR_PRIMARY_SOFT}; color: {COLOR_TEXT}; }}
QTreeWidget::item:hover {{ background: {COLOR_PAGE}; }}
QHeaderView::section {{
    background: {COLOR_SUBTLE}; color: {COLOR_TEXT_MUTED}; border: 0;
    border-bottom: 1px solid {COLOR_BORDER}; padding: 8px 6px; font-weight: 600;
}}
QScrollArea {{ background: transparent; border: 0; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: #cbd5e1; border-radius: 5px; min-height: 24px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: #cbd5e1; border-radius: 5px; min-width: 24px; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}

/* 对话框 */
QDialog {{ background: {COLOR_CARD}; color: {COLOR_TEXT}; }}
QDialogButtonBox QPushButton {{ min-width: 84px; padding: 7px 16px; }}

/* 答案窗工具栏：工具栏透明，仅按钮半透明胶囊化 */
{TOOLBAR_BUTTON_QSS}
"""


def apply_app_style(app: QApplication | None = None) -> QApplication | None:
    """幂等设置全局浅色卡片式 QSS；重复调用结果完全一致。"""
    if app is None:
        app = QApplication.instance()
    if app is None:
        return None
    if app.styleSheet() != APP_QSS:
        app.setStyleSheet(APP_QSS)
    return app


def card_frame(parent=None, title: str | None = None) -> QFrame:
    """返回带 objectName='card' 的白底圆角卡片 QFrame，可选标题 QLabel。"""
    frame = QFrame(parent)
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(SPACE_MD)
    if title:
        title_label = QLabel(title, frame)
        title_label.setObjectName("card_title")
        layout.addWidget(title_label)
    return frame
