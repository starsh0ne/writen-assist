"""浅色卡片式 UI 样式契约与透明链保护测试。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QWidget

from app.config import ConfigManager, encrypt_api_key
from app.models import Question, Run
from app.storage import Storage
from app.ui import answer_window as aw_module
from app.ui import main_window as mw_module
from app.ui import stealth
from app.ui.main_window import MainWindow
from app.ui.style import (
    APP_QSS, COLOR_PRIMARY, COLOR_PRIMARY_HOVER, COLOR_PRIMARY_SOFT,
    COLOR_TEXT, COLOR_TEXT_MUTED, COLOR_BORDER, COLOR_CARD, COLOR_PAGE,
    apply_app_style, card_frame,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _make_window(tmp_path: Path, monkeypatch) -> MainWindow:
    config_path = tmp_path / "config.json"
    manager = ConfigManager(config_path)
    cfg = manager.load()
    cfg.api_key_encrypted = encrypt_api_key("sk-style-test-000000")
    manager.save(cfg)
    monkeypatch.setattr(mw_module, "ConfigManager", lambda: ConfigManager(config_path))
    return MainWindow()


def test_app_qss_contains_design_tokens_and_required_selectors(qapp):
    assert isinstance(APP_QSS, str) and len(APP_QSS) > 1000
    for token in (COLOR_PRIMARY, COLOR_PRIMARY_HOVER, COLOR_PRIMARY_SOFT,
                  COLOR_TEXT, COLOR_TEXT_MUTED, COLOR_BORDER, COLOR_CARD, COLOR_PAGE):
        assert token in APP_QSS
    for selector in (
        "QMainWindow", "QWidget#root", "QTabWidget::pane", "QTabBar::tab",
        "QGroupBox", "QFrame#card", "QLabel", "QLineEdit", "QPlainTextEdit",
        "QComboBox", "QPushButton",
        'QPushButton[primary="true"]', 'QPushButton[danger="true"]',
        "QProgressBar", "QTreeWidget", "QDialog", "QToolBar QToolButton",
    ):
        assert selector in APP_QSS
    # Qt 6.12 下全局 QSS 命中自旋框会与 NoButtons 冲突，压扁内部 QLineEdit
    assert "QSpinBox" not in APP_QSS and "QDoubleSpinBox" not in APP_QSS
    assert "background: rgba(245, 247, 250, 0.72)" in APP_QSS
    assert "background: rgba(235, 242, 250, 0.9)" in APP_QSS
    assert "color: #243b53" in APP_QSS
    assert "QMainWindow { background: transparent; }" in APP_QSS


def test_apply_app_style_is_idempotent(qapp):
    apply_app_style(qapp)
    assert qapp.styleSheet() == APP_QSS
    apply_app_style(qapp)
    apply_app_style(None)
    assert qapp.styleSheet() == APP_QSS


def test_card_frame_helper(qapp):
    frame = card_frame(None, "服务连接")
    assert isinstance(frame, QFrame)
    assert frame.objectName() == "card"
    title = frame.findChild(QLabel)
    assert title is not None and title.text() == "服务连接"
    assert title.objectName() == "card_title"
    plain = card_frame(None)
    assert plain.objectName() == "card"
    assert plain.findChild(QLabel) is None


def test_main_window_layout_and_controls_preserved(tmp_path, monkeypatch, qapp):
    window = _make_window(tmp_path, monkeypatch)
    assert window.width() == 1040 and window.height() == 760
    assert window.minimumWidth() == 880 and window.minimumHeight() == 620
    assert window.objectName() == "main_window"
    assert window.centralWidget().objectName() == "root"
    assert qapp.styleSheet() == APP_QSS

    required = (
        "service_url_edit", "license_key_edit", "first_wait_spin", "max_shots_spin",
        "region_label", "select_region_button", "reset_region_button", "prompt_edit",
        "test_button", "test_license_button", "save_button", "minimize_button",
        "start_button", "pause_button", "resume_button", "stop_button", "mode_combo",
        "state_label", "mode_state_label", "number_label", "countdown_label",
        "success_label", "failure_label", "progress", "history_tree",
    )
    for attr in required:
        assert getattr(window, attr, None) is not None, attr

    assert window.start_button.minimumWidth() == 120
    assert window.save_button.property("primary") is True
    assert window.stop_button.property("danger") is True
    assert window.prompt_edit.minimumHeight() >= 240

    brand = window.findChild(QWidget, "brand_header")
    assert brand is not None
    brand_text = " ".join(l.text() for l in brand.findChildren(QLabel))
    assert "AI 笔试助手" in brand_text
    assert "服务模式 · 密钥由本机服务端签发" in brand_text
    assert "V1.3" in brand_text
    assert "隐身" not in brand_text

    stealth_label = window.findChild(QLabel, "stealth_label")
    assert stealth_label is not None
    assert window.statusBar().children().count(stealth_label) == 1
    assert window.history_tree.columnWidth(0) == 420
    assert window.history_tree.columnWidth(1) == 220
    assert window.history_tree.columnWidth(2) == 180
    window.close()


def test_hidden_fields_and_labels_stay_hidden(tmp_path, monkeypatch, qapp):
    window = _make_window(tmp_path, monkeypatch)
    for attr in ("api_key_edit", "base_url_edit", "model_edit"):
        edit = getattr(window, attr)
        assert edit.isHidden(), attr
        assert edit.parentWidget().isHidden()
    window.close()


def test_state_label_semantics_and_chinese_desc(tmp_path, monkeypatch, qapp):
    window = _make_window(tmp_path, monkeypatch)
    assert window.state_label.text() == "IDLE"
    assert window.state_desc_label.text() == "空闲"
    window.controller.stateChanged.emit("WAITING")
    assert window.state_label.text() == "WAITING"
    assert window.state_desc_label.text() == "等待中"
    window.controller.stateChanged.emit("PROCESSING")
    assert window.state_label.text() == "PROCESSING"
    assert window.state_desc_label.text() == "处理中"
    window.controller.stateChanged.emit("QUOTA_PAUSED")
    assert window.state_label.text() == "QUOTA_PAUSED"
    assert window.state_desc_label.text() == "额度耗尽"
    window.mode_combo.setCurrentIndex(window.mode_combo.findData(mw_module.MODE_MANUAL))
    assert "按键模式" in window.mode_state_label.text()
    window.close()


def test_answer_window_transparency_chain_preserved(tmp_path, monkeypatch, qapp):
    """答案窗透明链、隐身标签与 QSS 胶囊规则逐字保留（不实例化真实 WebEngine）。"""
    class _FakePage:
        def setBackgroundColor(self, color):
            self.color = color

    class _FakeWebEngineView(QWidget):
        def __init__(self, parent=None):
            super().__init__(parent)
            self._page = _FakePage()
            self.html = ""

        def page(self):
            return self._page

        def setHtml(self, html, base_url=None):
            self.html = html

    monkeypatch.setattr(aw_module, "QWebEngineView", _FakeWebEngineView)
    monkeypatch.setattr(aw_module, "apply_stealth", lambda hwnd: True)
    window = aw_module.AnswerWindow(object())

    assert window.testAttribute(Qt.WA_TranslucentBackground)
    assert window.web_view.testAttribute(Qt.WA_TranslucentBackground)
    assert "QToolBar { background: transparent; border: 0; }" in window.toolbar.styleSheet()
    assert window.findChild(QLabel, "stealth_label") is not None
    assert window.findChild(QLabel, "stealth_label").text() == stealth.STEALTH_FAIL_TEXT

    source = Path(aw_module.__file__).read_text(encoding="utf-8")
    assert "Qt.WA_TranslucentBackground" in source
    assert "WDA_EXCLUDEFROMCAPTURE" in Path(stealth.__file__).read_text(encoding="utf-8")
    assert 'self.web_view.setStyleSheet("background: transparent;")' in source
    assert "background: transparent;" in APP_QSS

    template = Path(aw_module.TEMPLATE_PATH).read_text(encoding="utf-8")
    assert "html { background: transparent; }" in template
    assert "body { background: rgba(206, 211, 217, 0.5); }" in template or \
        "background: rgba(206, 211, 217, 0.5);" in template
    assert 'id="payload"' in template
    assert "\\u003c" in source
    window.close()


def test_history_local_filter_only_hides_tree_items(tmp_path, monkeypatch, qapp):
    data_dir = tmp_path / "data"
    monkeypatch.setattr(mw_module, "Storage", lambda: Storage(
        db_path=data_dir / "assistant.db", data_dir=data_dir
    ))
    window = _make_window(tmp_path, monkeypatch)
    storage = window.storage
    storage.create_run(Run(run_id="run-a", start_time="2026-12-01 00:00:00",
                           status="stopped", question_count=1))
    storage.create_run(Run(run_id="run-b", start_time="2026-12-26 00:00:00",
                           status="running", question_count=1))
    storage.insert_question(Question(run_id="run-a", number=1, content="题A",
                                     question_type="choice", status="success"))
    storage.insert_question(Question(run_id="run-b", number=1, content="题B",
                                     question_type="choice", status="success"))
    window.refresh_history()
    assert window.history_tree.topLevelItemCount() == 2
    assert window.history_tree.topLevelItem(0).text(0) == "run-b"
    assert window.history_tree.topLevelItem(0).isExpanded() is True
    assert window.history_tree.topLevelItem(1).isExpanded() is False

    window.history_filter_edit.setText("run-a")
    assert window.history_tree.topLevelItem(0).isHidden() is True
    assert window.history_tree.topLevelItem(1).isHidden() is False
    window.history_filter_edit.setText("")
    assert window.history_tree.topLevelItem(0).isHidden() is False
    assert window.history_tree.topLevelItem(1).isHidden() is False
    assert window.history_tree.topLevelItem(0).isExpanded() is True
    window.close()
