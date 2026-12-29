"""持久化单测：建表、判重上下文、截图路径、按范围清理且不碰配置。"""

from __future__ import annotations

import json

import pytest

from app.models import ErrorRecord, Question, Run, Screenshot
from app.storage import Storage, now_text


@pytest.fixture
def storage(tmp_path):
    data_dir = tmp_path / "data"
    return Storage(db_path=data_dir / "assistant.db", data_dir=data_dir)


def _insert_run(storage: Storage, run_id: str) -> None:
    storage.create_run(Run(run_id=run_id, start_time=now_text()))


def test_run_creation_and_stats(storage: Storage):
    _insert_run(storage, "r1")
    storage.insert_question(Question(run_id="r1", number=1, status="success"))
    storage.insert_question(Question(run_id="r1", number=2, status="failed"))
    storage.insert_screenshot(Screenshot(
        run_id="r1", round=1, screenshot_time=now_text(), file_path="a.png"
    ))
    storage.refresh_run_stats("r1")
    run = storage.get_run("r1")
    assert run is not None
    assert run.question_count == 2
    assert run.success_count == 1
    assert run.failure_count == 1
    assert run.screenshot_count == 1


def test_last_question_is_only_comparison_baseline(storage: Storage):
    """只与上一题比较：插入 001/002/003 后基准必须是 003（BR-02）。"""
    _insert_run(storage, "r1")
    for number, content in [(1, "第一题"), (2, "第二题"), (3, "第三题")]:
        storage.insert_question(Question(
            run_id="r1", number=number, content=content, answer=f"答案{number}"
        ))
    last = storage.get_last_question("r1")
    assert last is not None
    assert last.number == 3
    assert last.content == "第三题"
    assert [q.number for q in storage.get_questions("r1")] == [1, 2, 3]


def test_screenshot_path_layout(storage: Storage):
    path = storage.screenshot_path("run-x", 7)
    assert path.parent.name == "7"
    assert path.parent.parent.name == "run-x"
    assert path.name == "screen.png"


def test_error_records(storage: Storage):
    _insert_run(storage, "r1")
    storage.insert_error(ErrorRecord(
        error_id="e1", occur_time=now_text(), run_id="r1", round=1,
        question_number=1, error_type="timeout", error_description="请求超时",
        handling_result="按未知题型调度",
    ))
    assert storage.get_errors("r1")[0].error_type == "timeout"


def test_clear_by_run_keeps_other_runs_and_config(storage: Storage, tmp_path):
    _insert_run(storage, "r1")
    _insert_run(storage, "r2")
    storage.insert_question(Question(run_id="r1", number=1))
    storage.insert_question(Question(run_id="r2", number=1))
    config_file = tmp_path / "config.json"
    original = {"api_key_encrypted": "dp:secret", "system_prompt": "keep me"}
    config_file.write_text(json.dumps(original), encoding="utf-8")

    storage.clear_data("run", "r1")

    assert [r.run_id for r in storage.get_all_runs()] == ["r2"]
    assert len(storage.get_questions("r2")) == 1
    assert json.loads(config_file.read_text(encoding="utf-8")) == original


def test_clear_scoped_tables(storage: Storage):
    _insert_run(storage, "r1")
    storage.insert_question(Question(run_id="r1", number=1))
    storage.insert_screenshot(Screenshot(
        run_id="r1", round=1, screenshot_time=now_text(), file_path="a.png"
    ))
    storage.insert_error(ErrorRecord(
        error_id="e1", occur_time=now_text(), run_id="r1", round=1,
        question_number=1, error_type="x",
    ))

    storage.clear_data("screenshots")
    assert storage.get_screenshots("r1") == []
    assert len(storage.get_questions("r1")) == 1

    storage.clear_data("questions")
    assert storage.get_questions("r1") == []
    assert len(storage.get_errors("r1")) == 1

    storage.clear_data("errors")
    assert storage.get_errors("r1") == []


def test_clear_all(storage: Storage):
    _insert_run(storage, "r1")
    removed = storage.clear_data("all")
    assert removed["runs"] >= 1
    assert storage.get_all_runs() == []


# ---------- C8：按 run_id 批量查询 ----------

def test_get_screenshots_by_run_ids_groups_and_orders(storage: Storage):
    """空列表返回空 dict；多 run 按 run_id 分组且每组按 round 升序。"""
    assert storage.get_screenshots_by_run_ids([]) == {}
    for rid in ("r1", "r2", "r3"):
        _insert_run(storage, rid)
    storage.insert_screenshot(Screenshot(run_id="r1", round=2, screenshot_time="t1",
                                         file_path="a.png", question_number=1))
    storage.insert_screenshot(Screenshot(run_id="r1", round=1, screenshot_time="t2",
                                         file_path="b.png", question_number=1))
    storage.insert_screenshot(Screenshot(run_id="r2", round=1, screenshot_time="t3",
                                         file_path="c.png", question_number=2))
    grouped = storage.get_screenshots_by_run_ids(["r1", "r2", "r3", "r1"])
    assert set(grouped) == {"r1", "r2", "r3"}
    assert [s.round for s in grouped["r1"]] == [1, 2]
    assert [s.question_number for s in grouped["r2"]] == [2]
    assert grouped["r3"] == []


def test_get_screenshots_by_run_ids_batches_over_900_ids(storage: Storage, monkeypatch):
    """超 900 个 run_id 自动分批，SQLite 参数不超限且结果完整。"""
    run_ids = [f"r{i:04d}" for i in range(905)]
    with storage._connect() as conn:
        conn.executemany(
            "INSERT INTO screenshots (run_id, round) VALUES (?, 1)",
            [(rid,) for rid in run_ids],
        )

    real_connect = storage._connect
    batch_sizes: list[int] = []

    class _SpyConn:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=()):
            if "run_id IN" in sql:
                batch_sizes.append(len(params))
            return self._conn.execute(sql, params)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self._conn.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(storage, "_connect", lambda: _SpyConn(real_connect()))
    grouped = storage.get_screenshots_by_run_ids(run_ids)
    assert len(grouped) == 905
    assert all(len(grouped[rid]) == 1 for rid in run_ids)
    assert batch_sizes == [900, 5]
