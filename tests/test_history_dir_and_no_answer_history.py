"""回归测试：移除答案窗历史按钮、历史页打开运行数据存储目录。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from PySide6.QtWidgets import QApplication

from app.config import ConfigManager
from app.storage import Storage
from app.ui import answer_window as aw_module
from app.ui import main_window as mw_module
from app.ui.main_window import MainWindow


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _make_window(tmp_path: Path, monkeypatch) -> MainWindow:
    config_path = tmp_path / "config.json"
    manager = ConfigManager(config_path)
    manager.save(manager.load())
    monkeypatch.setattr(mw_module, "ConfigManager", lambda: ConfigManager(config_path))
    monkeypatch.setattr(
        mw_module, "Storage",
        lambda: Storage(tmp_path / "assistant.db", tmp_path / "data"),
    )
    return MainWindow()


def _seed_run(storage: Storage, run_id: str) -> None:
    import sqlite3
    with sqlite3.connect(str(storage.db_path)) as conn:
        conn.execute(
            "INSERT INTO runs (run_id, start_time, status, question_count) VALUES (?,?,?,?)",
            (run_id, "2026-12-27 16:15:44", "stopped", 1),
        )
    (storage.screenshot_root / run_id).mkdir(parents=True, exist_ok=True)


def test_answer_window_has_no_history_action(qapp):
    """答案窗工具栏移除「历史」按钮与 open_history，避免置顶模态框卡死。"""
    window = aw_module.AnswerWindow(object())
    texts = [a.text() for a in window.toolbar.actions()]
    assert "历史" not in texts
    assert "收起" in texts and "复制答案" in texts and "隐藏" in texts and "关闭" in texts
    assert not hasattr(window, "open_history")


def test_history_context_menu_opens_selected_run_dir(tmp_path, monkeypatch, qapp):
    """右键选中运行 → 打开该次运行的截图目录。"""
    window = _make_window(tmp_path, monkeypatch)
    run_id = "run-20261227-161540-a01faf"
    _seed_run(window.storage, run_id)
    window.refresh_history()
    window.history_tree.setCurrentItem(window.history_tree.topLevelItem(0))

    opened = []
    monkeypatch.setattr(os, "startfile", lambda p: opened.append(Path(p)))

    menu = window._build_history_context_menu()
    assert [a.text() for a in menu.actions()] == ["打开该次运行目录", "打开应用数据目录"]
    menu.actions()[0].trigger()
    assert opened == [window.storage.screenshot_root / run_id]


def test_open_dir_button_falls_back_to_app_data_dir(tmp_path, monkeypatch, qapp):
    """未选中运行时点「打开目录」打开应用数据根目录；非法 run_id 禁止越界。"""
    window = _make_window(tmp_path, monkeypatch)
    opened = []
    monkeypatch.setattr(os, "startfile", lambda p: opened.append(Path(p)))

    window._open_selected_run_dir()
    assert opened == [window.storage.data_dir]

    _seed_run(window.storage, "run-20261227-161540-a01faf")
    window.refresh_history()
    item = window.history_tree.topLevelItem(0)
    item.setText(0, "../evil")
    window.history_tree.setCurrentItem(item)
    window._open_selected_run_dir()
    assert opened[-1] == window.storage.data_dir
