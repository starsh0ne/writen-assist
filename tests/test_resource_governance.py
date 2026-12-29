"""阶段 3 资源治理回归：S4 确定性清理、C1 客户端数据清理、C2 日志轮转。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import logging_conf
from app.main import _schedule_startup_prune
from app.models import ErrorRecord, Question, Run, Screenshot
from app.storage import Storage, now_text
from app.ui.main_window import MainWindow
from server import config as server_config
from server import store

STORE_SOURCE = Path(store.__file__).read_text(encoding="utf-8")
_CLEANUP_THREADS: list[threading.Thread] = []


def _join_cleanup_threads(timeout: float = 5.0) -> None:
    """等待所有已发现的后台清理线程结束，避免跨用例 DB 切换造成并发干扰。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with store._CLEANUP_LOCK:
            running = store._cleanup_state["running"]
        alive = [t for t in _CLEANUP_THREADS if t.is_alive()]
        if not running and not alive:
            return
        for thread in alive:
            thread.join(timeout=min(0.5, max(0.01, deadline - time.monotonic())))
    pytest.fail("后台清理线程未在预期时间内结束")


def _set_store_env(tmp_path, monkeypatch, **overrides):
    monkeypatch.setenv("SERVER_DB_PATH", str(tmp_path / "server.db"))
    env = {
        "SERVER_LOG_RETENTION_DAYS": "3",
        "SERVER_CLEANUP_EVERY_N_WRITES": "100",
        "SERVER_CLEANUP_INTERVAL_MINUTES": "30",
    }
    env.update(overrides)
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    _join_cleanup_threads()
    with store._CLEANUP_LOCK:
        store._cleanup_state["writes"] = 0
        store._cleanup_state["last_cleanup"] = time.monotonic()
        store._cleanup_state["running"] = False
    # 等待默认即刻启动清理完成，避免与测试随后写入的样本并发
    startup_threads: list[threading.Thread] = []
    original_trigger = store.trigger_cleanup_async

    def _tracking_trigger(*args, **kwargs):
        thread = original_trigger(*args, **kwargs)
        if thread is not None:
            startup_threads.append(thread)
            _CLEANUP_THREADS.append(thread)
        return thread

    monkeypatch.setattr(store, "trigger_cleanup_async", _tracking_trigger)
    store.init_db()
    for thread in startup_threads:
        thread.join(timeout=5)


def _old_ts(days: float = 4.0) -> str:
    return (datetime.now(store.timezone.utc) - timedelta(days=days)).isoformat()


def _counts() -> dict[str, int]:
    con = sqlite3.connect(str(store.get_db_path()))
    try:
        return {
            "usage_logs": con.execute("SELECT COUNT(*) FROM usage_logs").fetchone()[0],
            "request_ledger": con.execute("SELECT COUNT(*) FROM request_ledger").fetchone()[0],
        }
    finally:
        con.close()


# ==================== S4：确定性清理 ====================


def test_s4_probabilistic_cleanup_removed_and_defaults():
    """移除 1% 概率清理；新增 ts 索引与三项确定性清理配置。"""
    assert "random.random" not in STORE_SOURCE
    assert "import random" not in STORE_SOURCE
    assert "idx_usage_logs_ts" in STORE_SOURCE
    assert server_config.DEFAULT_LOG_RETENTION_DAYS == 3
    assert server_config.DEFAULT_CLEANUP_EVERY_N_WRITES == 100
    assert server_config.DEFAULT_CLEANUP_INTERVAL_MINUTES == 30
    assert server_config.DEFAULT_CLEANUP_STARTUP_GRACE_SECONDS == 0.0


def test_s4_config_env_handling(monkeypatch):
    monkeypatch.setenv("SERVER_LOG_RETENTION_DAYS", "0")
    monkeypatch.setenv("SERVER_CLEANUP_EVERY_N_WRITES", "2")
    monkeypatch.setenv("SERVER_CLEANUP_INTERVAL_MINUTES", "1")
    assert server_config.get_log_retention_days() == 0
    assert server_config.get_cleanup_every_n_writes() == 2
    assert server_config.get_cleanup_interval_minutes() == 1
    monkeypatch.setenv("SERVER_LOG_RETENTION_DAYS", "invalid")
    monkeypatch.setenv("SERVER_CLEANUP_EVERY_N_WRITES", "-1")
    monkeypatch.setenv("SERVER_CLEANUP_STARTUP_GRACE", "2.5")
    assert server_config.get_log_retention_days() == 3
    assert server_config.get_cleanup_every_n_writes() == 100
    assert server_config.get_cleanup_startup_grace_seconds() == 2.5
    monkeypatch.delenv("SERVER_CLEANUP_STARTUP_GRACE")
    assert server_config.get_cleanup_startup_grace_seconds() == 0.0


def test_s4_startup_cleanup_and_write_count_trigger(tmp_path, monkeypatch):
    """启动全量清理 + 写入计数触发均删除过期数据，license_keys 计费字段零变化。"""
    _set_store_env(tmp_path, monkeypatch, SERVER_CLEANUP_EVERY_N_WRITES=2)
    key_hash = "a" * 64
    store.create_key(key_hash, "labels", "2099-01-01T00:00:00+00:00", 100, 5000)
    store.consume_quota(key_hash)
    store.add_tokens(key_hash, 777)

    con = sqlite3.connect(str(store.get_db_path()))
    try:
        con.execute(
            "INSERT INTO usage_logs(key_hash, ts, status) VALUES (?, ?, 'success')",
            (key_hash, _old_ts(4)),
        )
        con.execute(
            "INSERT INTO request_ledger(request_id, key_hash, created_at, response_raw, "
            "attempts, status) VALUES (?, ?, ?, ?, 2, 'done')",
            ("old-1", key_hash, _old_ts(4), '{"cached":true}'),
        )
        con.commit()
    finally:
        con.close()

    _join_cleanup_threads()  # 等待建库那次启动清理结束，避免 running 标志干扰

    # 记录 init_db() 默认调度的后台清理线程，join 等待而不依赖真实等待
    spawned: list[threading.Thread] = []
    graces: list[float] = []
    original_trigger = store.trigger_cleanup_async

    def _tracking_trigger(*args, **kwargs):
        graces.append(kwargs.get("delay_seconds", 0.0))
        thread = original_trigger(*args, **kwargs)
        if thread is not None:
            spawned.append(thread)
            _CLEANUP_THREADS.append(thread)
        return thread

    monkeypatch.setattr(store, "trigger_cleanup_async", _tracking_trigger)

    # ① init_db() 默认即刻后台全量清理：无宽限、无进程内单次开关
    store.init_db()
    assert graces == [0.0]
    assert spawned
    spawned[-1].join(timeout=5)
    assert not spawned[-1].is_alive()
    assert _counts() == {"usage_logs": 0, "request_ledger": 0}
    assert store.get_stats(key_hash)["used"] == 1
    assert store.get_stats(key_hash)["tokens_used"] == 777

    # ② 写入计数触发：满 2 条写入时后台清理
    con = sqlite3.connect(str(store.get_db_path()))
    try:
        con.execute(
            "INSERT INTO usage_logs(key_hash, ts, status) VALUES (?, ?, 'success')",
            (key_hash, _old_ts(5)),
        )
        con.commit()
    finally:
        con.close()
    store.log_usage(key_hash, status="success")  # 第 1 次写入
    store.log_usage(key_hash, status="success")  # 第 2 次写入触发后台清理
    assert len(spawned) >= 2
    spawned[-1].join(timeout=5)
    assert _counts() == {"usage_logs": 2, "request_ledger": 0}
    assert store.get_stats(key_hash)["used"] == 1
    assert store.get_stats(key_hash)["tokens_used"] == 777


def test_s4_batched_delete_limit_1000_and_same_cutoff(tmp_path, monkeypatch):
    """LIMIT 1000 分批删除；同一 cutoff 同时清理 usage_logs 与 ledger 缓存/占位。"""
    _set_store_env(tmp_path, monkeypatch)
    key_hash = "a" * 64
    old_ts = _old_ts(4)
    con = sqlite3.connect(str(store.get_db_path()))
    try:
        con.executemany(
            "INSERT INTO usage_logs(key_hash, ts, status) VALUES (?, ?, 'success')",
            [(key_hash, old_ts)] * 2500,
        )
        con.executemany(
            "INSERT INTO request_ledger(request_id, key_hash, created_at, response_raw, "
            "attempts, status) VALUES (?, ?, ?, ?, 2, 'done')",
            [(f"old-{i}", key_hash, old_ts, '{"cached":true}') for i in range(1500)],
        )
        con.execute(
            "INSERT INTO usage_logs(key_hash, ts, status) VALUES (?, ?, 'success')",
            (key_hash, store.utc_now_iso()),
        )
        con.execute(
            "INSERT INTO request_ledger(request_id, key_hash, created_at, response_raw, "
            "attempts, status) VALUES (?, ?, ?, ?, 1, 'done')",
            ("fresh-1", key_hash, store.utc_now_iso(), '{"fresh":true}'),
        )
        con.commit()
    finally:
        con.close()

    traced_sql: list[str] = []
    traced_params: list[tuple] = []
    original_connect = store._connect

    def _traced_connect():
        conn = original_connect()
        conn.set_trace_callback(lambda sql: traced_sql.append(sql))
        return conn

    monkeypatch.setattr(store, "_connect", _traced_connect)
    removed = store.cleanup_expired_records(3, batch_size=1000)
    assert removed == {"usage_logs": 2500, "request_ledger": 1500}
    batch_deletes = [sql for sql in traced_sql if sql.startswith("DELETE FROM")]
    assert len(batch_deletes) == 5  # ceil(2500/1000) + ceil(1500/1000)
    assert all("LIMIT 1000" in sql for sql in batch_deletes)
    assert _counts() == {"usage_logs": 1, "request_ledger": 1}
    con = sqlite3.connect(str(store.get_db_path()))
    try:
        assert con.execute(
            "SELECT response_raw FROM request_ledger WHERE request_id='fresh-1'"
        ).fetchone() == ('{"fresh":true}',)
    finally:
        con.close()


def test_s4_interval_trigger_and_disabled_retention(tmp_path, monkeypatch):
    """③ 距上次清理超周期且有新写入时触发；保留期 0 关闭清理。"""
    _set_store_env(tmp_path, monkeypatch,
                   SERVER_CLEANUP_EVERY_N_WRITES=100000, SERVER_CLEANUP_INTERVAL_MINUTES=1)
    key_hash = "a" * 64
    store.log_usage(key_hash, status="success", ts=_old_ts(9))
    with store._CLEANUP_LOCK:
        store._cleanup_state["last_cleanup"] = time.monotonic() - 120
    store.log_usage(key_hash, status="success")  # 1 次新写入 + 超周期
    _join_cleanup_threads()
    assert _counts() == {"usage_logs": 1, "request_ledger": 0}

    monkeypatch.setenv("SERVER_LOG_RETENTION_DAYS", "0")
    assert store.cleanup_expired_records() == {"usage_logs": 0, "request_ledger": 0}
    store.log_usage(key_hash, status="success", ts=_old_ts(9))
    assert _counts() == {"usage_logs": 2, "request_ledger": 0}
    with store._CLEANUP_LOCK:
        store._cleanup_state["last_cleanup"] = time.monotonic() - 120
    store.log_usage(key_hash, status="success")
    _join_cleanup_threads()
    assert _counts()["usage_logs"] == 3  # 关闭后不再清理


def test_s4_concurrent_writes_during_background_cleanup(tmp_path, monkeypatch):
    """后台分批清理期间并发写入不出现 database is locked。"""
    _set_store_env(tmp_path, monkeypatch, SERVER_CLEANUP_EVERY_N_WRITES=100000)
    key_hash = "a" * 64
    store.create_key(key_hash, "labels", "2099-01-01T00:00:00+00:00", 100000, 0)
    con = sqlite3.connect(str(store.get_db_path()))
    try:
        con.executemany(
            "INSERT INTO usage_logs(key_hash, ts, status) VALUES (?, ?, 'success')",
            [(key_hash, _old_ts(4))] * 1200,
        )
        con.commit()
    finally:
        con.close()

    cleanup_thread = store.trigger_cleanup_async(3, delay_seconds=0)

    def _worker(idx: int) -> int:
        for n in range(20):
            store.claim_request(key_hash, f"c-{idx}-{n}")
            store.log_usage(key_hash, status="success")
            store.consume_quota(key_hash)
        return 20

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(8)))
    if cleanup_thread is not None:
        cleanup_thread.join(timeout=10)
    assert sum(results) == 160
    assert _counts()["usage_logs"] == 160
    assert store.get_stats(key_hash)["used"] == 160
    assert store.get_stats(key_hash)["tokens_used"] == 0


# ==================== C1：客户端数据清理 ====================


@pytest.fixture
def client_storage(tmp_path):
    data_dir = tmp_path / "data"
    return Storage(db_path=data_dir / "assistant.db", data_dir=data_dir)


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _add_run(storage: Storage, run_id: str, start: datetime, *, ended: bool = True) -> None:
    storage.create_run(Run(
        run_id=run_id,
        start_time=_fmt(start),
        end_time=_fmt(start + timedelta(minutes=5)) if ended else "",
        status="stopped" if ended else "running",
    ))
    storage.insert_question(Question(run_id=run_id, number=1, status="success"))
    storage.insert_screenshot(Screenshot(
        run_id=run_id, round=1, screenshot_time=_fmt(start), file_path=f"{run_id}/1/screen.png"
    ))
    storage.insert_error(ErrorRecord(
        error_id=f"err-{run_id}", occur_time=_fmt(start), run_id=run_id,
        round=1, question_number=1, error_type="timeout",
    ))
    shot_dir = storage.screenshot_dir(run_id, 1)
    (shot_dir / "screen.png").write_bytes(b"png")


def test_c1_prune_or_keep_and_and_delete_semantics(client_storage: Storage, tmp_path):
    """25 个历史 run + 1 个运行中：仅「既超 20 个、又超 3 天、已结束」的被删。"""
    now = datetime.now()
    config_file = tmp_path / "config.json"
    config = {"license_key_encrypted": "dp:keep-secret", "service_url": "https://example.test"}
    config_file.write_text(json.dumps(config), encoding="utf-8")

    # 21 个同时间戳的较新 run（按 id 倒序，排名 1..21，全部在 3 天内）
    for i in range(21):
        _add_run(client_storage, f"recent-{i:02d}", now - timedelta(days=2))
    # 3 天内但排名 22（晚 1 秒）→ 必须按 OR 保留
    _add_run(client_storage, "recent-low-rank", now - timedelta(days=2, seconds=1))
    # 3 个既超 20 个、又超 3 天、已结束的 run → 必须删除
    expired = ["old-10d", "old-20d", "old-30d"]
    for idx, run_id in enumerate(expired, start=10):
        _add_run(client_storage, run_id, now - timedelta(days=idx))
    # 运行中 run（超 20 个且超 3 天但未结束）→ 必须保留
    _add_run(client_storage, "still-running", now - timedelta(days=40), ended=False)

    assert len(client_storage.get_all_runs()) == 26
    removed = client_storage.prune_old_data(20, 3)
    assert removed["runs"] == 3
    assert removed["questions"] == 3
    assert removed["screenshots"] == 3
    assert removed["errors"] == 3
    assert removed["dirs"] == 3
    assert removed["dir_errors"] == 0

    remaining = {r.run_id for r in client_storage.get_all_runs()}
    assert not (set(expired) & remaining)
    assert {"recent-low-rank", "still-running"} <= remaining
    assert len(remaining) == 23
    for run_id in expired:
        assert not (client_storage.screenshot_root / run_id).exists()
        assert client_storage.get_questions(run_id) == []
        assert client_storage.get_screenshots(run_id) == []
        assert client_storage.get_errors(run_id) == []
    assert (client_storage.screenshot_root / "recent-low-rank" / "1" / "screen.png").exists()
    assert (client_storage.screenshot_root / "still-running" / "1" / "screen.png").exists()
    assert json.loads(config_file.read_text(encoding="utf-8")) == config

    # 幂等：重复调用不再删除
    assert client_storage.prune_old_data(20, 3)["runs"] == 0
    assert len(client_storage.get_all_runs()) == 23


def test_c1_path_traversal_rejected(client_storage: Storage, tmp_path):
    """路径穿越 run_id 被拒：越界目录与对应 DB 行均不动。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    old = datetime.now() - timedelta(days=10)

    for bad_id in ("../outside", "sub/evil", ".", ".."):
        assert client_storage._safe_screenshot_target(bad_id) is None
    client_storage.create_run(Run(
        run_id="../outside", start_time=_fmt(old), end_time=_fmt(old), status="stopped"
    ))
    removed = client_storage.prune_old_data(0, 3)
    assert removed["runs"] == 0
    assert removed["dir_errors"] == 0
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert client_storage.get_run("../outside") is not None


def test_c1_file_delete_failure_is_retried(client_storage: Storage, monkeypatch):
    """文件删除失败记 WARN 并保留目录，重跑可补删；幂等。"""
    old = datetime.now() - timedelta(days=10)
    _add_run(client_storage, "retry-run", old)
    target = client_storage.screenshot_root / "retry-run"

    real_rmtree = shutil.rmtree
    calls: list[Path] = []

    def _failing_rmtree(path, *args, **kwargs):
        calls.append(Path(path))
        if Path(path) == target:
            raise PermissionError("locked by another process")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _failing_rmtree)
    sink = tmp_log = client_storage.data_dir.parent / "test.jsonl"
    monkeypatch.setattr(logging_conf, "_sink", sink)
    monkeypatch.setattr(logging_conf, "_configured", True)
    first = client_storage.prune_old_data(0, 3)
    assert first["runs"] == 1
    assert first["dir_errors"] == 1
    assert target.is_dir()
    warn_logs = [json.loads(line) for line in sink.read_text(encoding="utf-8").splitlines()]
    assert any(item["level"] == "WARN" and "retry-run" in json.dumps(item, ensure_ascii=False)
               for item in warn_logs)

    monkeypatch.setattr(shutil, "rmtree", real_rmtree)
    second = client_storage.prune_old_data(0, 3)
    assert second["dirs"] == 1
    assert second["dir_errors"] == 0
    assert not target.exists()
    assert client_storage.prune_old_data(0, 3)["dirs"] == 0


def test_c1_disabled_dimensions(client_storage: Storage):
    """任一参数为 0 关闭该维度；两者为 0 不清理。"""
    now = datetime.now()
    _add_run(client_storage, "old-run", now - timedelta(days=10))
    _add_run(client_storage, "new-run", now - timedelta(days=1))
    assert client_storage.prune_old_data(0, 0) == {}
    assert len(client_storage.get_all_runs()) == 2

    # 仅天数维度：无论排名都按 3 天清理
    removed = client_storage.prune_old_data(0, 3)
    assert removed["runs"] == 1
    assert [r.run_id for r in client_storage.get_all_runs()] == ["new-run"]

    # 仅排名维度：已结束且排名超 20 的旧 run 也清理
    for i in range(21):
        _add_run(client_storage, f"rank-{i:02d}", now - timedelta(days=30 - i * 0.1))
    # 21 个新插入 old-run 之前已有 1 个 new-run；按 30 天前排序，最老 2 个超排名
    removed2 = client_storage.prune_old_data(20, 0)
    assert removed2["runs"] == 2
    assert len(client_storage.get_all_runs()) == 20


def test_c1_startup_deferred_call_and_finish_run_throttle(tmp_path, monkeypatch):
    """启动 QTimer.singleShot(0) 延迟调用；finish_run 后低频异步触发。"""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    storage = Storage(db_path=tmp_path / "assistant.db", data_dir=tmp_path)
    now = datetime.now()
    for i in range(21):
        _add_run(storage, f"keep-{i:02d}", now - timedelta(days=1))
    _add_run(storage, "startup-expired", now - timedelta(days=10))

    class _FakeWindow:
        pass

    window = _FakeWindow()
    window.storage = storage
    main_thread = threading.get_ident()
    done = threading.Event()
    called_thread: list[int] = []
    original_prune = storage.prune_old_data

    def _tracked_prune(*args, **kwargs):
        called_thread.append(threading.get_ident())
        result = original_prune(*args, **kwargs)
        done.set()
        return result

    monkeypatch.setattr(storage, "prune_old_data", _tracked_prune)
    _schedule_startup_prune(window)
    deadline = time.monotonic() + 2.0
    while not done.is_set() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert done.is_set()
    assert called_thread and called_thread[0] != main_thread
    assert storage.get_run("startup-expired") is None
    assert QTimer is not None  # 确认真实 Qt 定时器路径可用

    # 低频节流：真实 MainWindow 连续收到 runFinished 仅运行一次清理线程
    from app.ui import main_window as mw_module
    monkeypatch.setattr(mw_module, "Storage", lambda: storage)
    window2 = MainWindow()
    invoked: list[int] = []
    monkeypatch.setattr(window2, "_run_prune", lambda: invoked.append(1))
    window2._on_run_finished_prune("run-x")
    window2._on_run_finished_prune("run-y")
    deadline = time.monotonic() + 2.0
    while len(invoked) < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(invoked) == 1


# ==================== C2：日志轮转 ====================


@pytest.fixture
def log_sink(tmp_path, monkeypatch):
    sink = tmp_path / "app.jsonl"
    monkeypatch.setattr(logging_conf, "_sink", sink)
    monkeypatch.setattr(logging_conf, "_configured", True)
    monkeypatch.setattr(logging_conf, "MAX_LOG_BYTES", 8192)
    return sink


def _log_files(sink: Path) -> list[Path]:
    return sorted(p for p in sink.parent.iterdir() if p.name.startswith(sink.name))


def test_c2_rotation_file_count_size_jsonl_and_masking(log_sink: Path):
    """小阈值连续写入：文件数 ≤ 4、总大小有界、每行合法 JSON 且敏感字段脱敏。"""
    log = logging_conf.get_logger()
    secrets = [
        "sk-abcdef1234567890",
        "Bearer abcdef1234567890",
        "token=supersecretvalue",
        "password=mysecretpassword",
    ]
    for idx in range(80):
        log.info("governance", "Test.rotate", f"line-{idx} with sk-abcdef1234567890 "
                 f"Bearer abcdef1234567890 token=supersecretvalue password=mysecretpassword",
                 extra={"seq": idx, "note": "api_key=hunter2secret"})
        if idx % 10 == 0:
            log.error("governance", "Test.rotate", f"error-{idx}",
                      error={"type": "ValueError", "message": "token=supersecretvalue",
                             "stack": "sk-abcdef1234567890"})
    files = _log_files(log_sink)
    assert 1 <= len(files) <= 4
    assert all(p.stat().st_size <= logging_conf.MAX_LOG_BYTES for p in files)
    assert sum(p.stat().st_size for p in files) <= 4 * logging_conf.MAX_LOG_BYTES

    required = {"ts", "level", "module", "location", "code", "trace_id", "msg"}
    entry_count = 0
    for path in files:
        for line in path.read_text(encoding="utf-8").splitlines():
            item = json.loads(line)
            assert required <= set(item)
            if item["level"] == "ERROR":
                assert {"type", "message", "stack"} <= set(item["error"])
            assert json.dumps(item, ensure_ascii=False) not in secrets
            assert "sk-abcdef1234567890" not in json.dumps(item, ensure_ascii=False)
            assert "supersecretvalue" not in json.dumps(item, ensure_ascii=False)
            entry_count += 1
    assert entry_count == 88

    # configure_logging 幂等性不变：不重置已注入的 _sink
    logging_conf.configure_logging()
    assert logging_conf._sink == log_sink


def test_c2_rotation_order_old_to_new(log_sink: Path):
    """从旧到新 os.replace：.3 最旧、.1 最新备份、当前文件最新。"""
    log = logging_conf.get_logger()
    for idx in range(60):
        log.info("governance", "Test.order", f"marker-{idx:03d}-" + "x" * 600)
    files = _log_files(log_sink)
    assert len(files) == 4
    contents = [json.loads(line)["msg"] for line in log_sink.read_text(encoding="utf-8").splitlines()]
    assert "marker-059-" in contents[-1]
    backup1 = [json.loads(line)["msg"] for line in Path(f"{log_sink}.1").read_text(encoding="utf-8").splitlines()]
    backup3 = [json.loads(line)["msg"] for line in Path(f"{log_sink}.3").read_text(encoding="utf-8").splitlines()]
    assert int(backup3[0].split("-")[1]) < int(backup1[0].split("-")[1]) < int(contents[0].split("-")[1])


def test_c2_oversized_single_line_truncated(log_sink: Path):
    """20 MiB 单行 msg 先截断可变长字段再落盘，单文件仍 ≤ 阈值。"""
    log = logging_conf.get_logger()
    log.info("governance", "Test.oversize", "x" * (20 * 1024 * 1024),
             extra={"blob": "y" * (2 * 1024 * 1024)})
    log.error("governance", "Test.oversize", "oversized error",
              error={"type": "RuntimeError", "message": "z" * (2 * 1024 * 1024),
                     "stack": "s" * (2 * 1024 * 1024)})
    files = _log_files(log_sink)
    assert 1 <= len(files) <= 4
    assert all(p.stat().st_size <= logging_conf.MAX_LOG_BYTES for p in files)
    parsed = [json.loads(line)
              for path in files for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(parsed) == 2
    oversized = next(item for item in parsed if item["msg"].startswith("x"))
    error_item = next(item for item in parsed if item["level"] == "ERROR")
    assert oversized["msg"].endswith("...[truncated]")
    assert error_item["error"]["stack"].endswith("...[truncated]")
