"""回归测试：测试按钮连续点击、清理弹窗不退出、精确删除选中运行。

真机症状：
1. 测试服务连接/测试授权仅重启后首次点击有响应，后续点击无反馈；
   根因是 QThread deleteLater 后留下悬空 C++ 对象，第二次点击 isRunning() 抛 RuntimeError。
2. 清理确认弹窗后客户端退出且历史被全部删除；
   根因是 Qt.Tool 主窗未禁用 quitOnLastWindowClosed，且清理对话框运行列表未与历史选中项联动。
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from app.config import ConfigManager
from app.storage import Storage
from app.ui import main_window as mw_module
from app.ui.main_window import MainWindow

TEST_LICENSE = "license-for-button-regression"


@pytest.fixture
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _make_window(tmp_path: Path, monkeypatch) -> MainWindow:
    config_path = tmp_path / "config.json"
    manager = ConfigManager(config_path)
    cfg = manager.load()
    manager.save(cfg)
    monkeypatch.setattr(mw_module, "ConfigManager", lambda: ConfigManager(config_path))
    monkeypatch.setattr(
        mw_module, "Storage",
        lambda: Storage(tmp_path / "assistant.db", tmp_path / "data"),
    )
    return MainWindow()


def _pump(condition, timeout=3.0):
    """驱动 offscreen 事件循环并让出 GIL，供真实 QThread 执行。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.01)
        if condition():
            return True
    return False


def _seed_runs(storage: Storage, count: int = 3) -> list[str]:
    import sqlite3
    ids = [f"run-20261227-00000{i}" for i in range(1, count + 1)]
    with sqlite3.connect(str(storage.db_path)) as conn:
        for idx, run_id in enumerate(ids, 1):
            conn.execute(
                "INSERT INTO runs (run_id, start_time, status, question_count) VALUES (?,?,?,?)",
                (run_id, f"2026-12-27 15:0{idx}:00", "stopped", 1),
            )
            conn.execute(
                "INSERT INTO questions (run_id, number, content, status) VALUES (?,?,?,?)",
                (run_id, 1, f"题目 {idx}", "success"),
            )
    return ids


def test_repeated_test_buttons_refresh_latest_quota(tmp_path, monkeypatch, qapp):
    """连续点击两个测试按钮均须实时刷新，禁止二次点击静默失效。"""
    window = _make_window(tmp_path, monkeypatch)
    window.show()
    window._read_connection_target = lambda need_license=False: (
        "https://api.wta-t01.loc.cc", TEST_LICENSE if need_license else ""
    )
    calls = {"verify": 0, "health": 0}

    async def fake_verify(url, key):
        calls["verify"] += 1
        return True, f"授权验证成功，剩余额度 {991 - calls['verify']}"

    async def fake_health(url):
        calls["health"] += 1
        return True, "服务连接正常"

    monkeypatch.setattr(mw_module.service_client, "verify_license", fake_verify)
    monkeypatch.setattr(mw_module.service_client, "check_service_health", fake_health)

    for i in range(1, 4):
        window._on_test_license()
        assert _pump(lambda: window.test_license_button.isEnabled())
        assert calls["verify"] == i
        assert f"剩余额度 {991 - i}" in window.test_result_label.text()

    for i in range(1, 4):
        window._on_test_connection()
        assert _pump(lambda: window.test_button.isEnabled())
        assert calls["health"] == i
        assert "服务连接正常" in window.test_result_label.text()

    assert len(window._retired_test_threads) <= 8


def test_tray_app_never_quits_on_last_window_closed(tmp_path, monkeypatch, qapp):
    """托盘程序不得因模态框关闭连带隐藏主窗而退出。"""
    _make_window(tmp_path, monkeypatch)
    assert qapp.quitOnLastWindowClosed() is False


def test_cleanup_dialog_defaults_to_selected_run(tmp_path, monkeypatch, qapp):
    """清理对话框的运行下拉框须默认联动历史树中当前选中的那一次运行。"""
    window = _make_window(tmp_path, monkeypatch)
    ids = _seed_runs(window.storage)
    window.refresh_history()
    selected = window.history_tree.topLevelItem(1)
    window.history_tree.setCurrentItem(selected.child(0))  # 选中子项也应定位到顶层 run

    captured = {}

    def _fake_exec(self):
        captured["scope"] = self.scope_combo.currentData()
        captured["run_id"] = self.run_combo.currentData()
        return QDialog.Rejected

    monkeypatch.setattr(mw_module.CleanupDialog, "exec", _fake_exec)
    window.open_cleanup()
    assert captured == {"scope": "run", "run_id": ids[1]}


def test_delete_selected_run_only_removes_chosen_run(tmp_path, monkeypatch, qapp):
    """删除选中运行只影响该次运行，其余历史与配置保留，程序不退出。"""
    window = _make_window(tmp_path, monkeypatch)
    ids = _seed_runs(window.storage)
    window.refresh_history()
    window.history_tree.setCurrentItem(window.history_tree.topLevelItem(1).child(0))

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    window._on_delete_selected_run()

    remaining = [r.run_id for r in window.storage.get_all_runs()]
    assert set(remaining) == {ids[0], ids[2]} and len(remaining) == 2
    assert window.storage.stats()["questions"] == 2
    assert ids[1] in window.statusBar().currentMessage()
    assert qapp.quitOnLastWindowClosed() is False


def test_delete_selected_run_refuses_running_task(tmp_path, monkeypatch, qapp):
    """正在进行的运行禁止删除，避免破坏运行中的写入链。"""
    window = _make_window(tmp_path, monkeypatch)
    ids = _seed_runs(window.storage)
    window.refresh_history()
    selected_id = window.history_tree.topLevelItem(0).text(0)
    window.history_tree.setCurrentItem(window.history_tree.topLevelItem(0))
    monkeypatch.setattr(window.controller, "isRunning", lambda: True)
    monkeypatch.setattr(window.controller, "_run_id", selected_id)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.Ok)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: pytest.fail("运行中不得弹删除确认"))

    window._on_delete_selected_run()
    assert set(r.run_id for r in window.storage.get_all_runs()) == set(ids)
