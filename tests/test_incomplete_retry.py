"""题目完整性校验与 15s 重试链单测：全部 mock，不访问网络/显示器。"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app import ai_client, screenshot
from app.controller import Controller, _parse_is_complete
from app.models import Question, Run
from app.storage import Storage, now_text


@pytest.fixture
def env(tmp_path):
    data_dir = tmp_path / "data"
    storage = Storage(db_path=data_dir / "assistant.db", data_dir=data_dir)
    storage.create_run(Run(run_id="r1", start_time=now_text()))
    first = Question(
        run_id="r1", number=1, content="第一题：1+1=?", options="[]",
        question_type="choice", answer="A. 2", explanation="因为 1+1=2",
        first_screenshot_time=now_text(), ai_complete_time=now_text(), status="success",
    )
    storage.insert_question(first)
    controller = Controller(storage)
    captured = []
    controller.answerReady.connect(captured.append)
    return storage, controller, first, captured


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(screenshot, "capture_primary_png", lambda path, region=None: (True, ""))
    monkeypatch.setattr(screenshot, "read_png_base64", lambda path: "IMG")


def _biz(is_complete=None, answer="A. 4", content="完整题目 2+2=?"):
    rec = {
        "content": content,
        "options": [{"mark": "A", "text": "4"}],
        "screen_number": "8",
        "question_type": "choice",
        "recognition_status": "success",
    }
    if is_complete is not None:
        rec["is_complete"] = is_complete
    return {
        "recognition": rec,
        "duplicate": {"is_duplicate": False, "confidence": "high", "reason": "新题"},
        "answer": {"answer": answer, "explanation": "解析"},
    }


def _incomplete_biz():
    return _biz(is_complete=False, answer="", content="不完整题目片段")


def _result(biz):
    return ai_client.AIResult(True, biz, "raw")


# ---------- 1. is_complete 缺省 true 走原有分支 ----------
def test_missing_is_complete_uses_original_branch(env):
    storage, controller, first, captured = env
    result = _result(_biz())  # 不带 is_complete 字段
    context = controller._handle_ai_success(
        0, "r1", 2, "t1", "x.png", "t2", first, 0, 15.0, True, 15.0, result
    )
    questions = storage.get_questions("r1")
    assert len(questions) == 2
    assert questions[1].number == 2
    assert questions[1].is_complete == 1
    assert captured[0].answer == "A. 4"
    assert context[4] == pytest.approx(15.0)


def test_parse_is_complete_rules():
    assert _parse_is_complete(None) is True
    assert _parse_is_complete(0) is True
    assert _parse_is_complete(True) is True
    assert _parse_is_complete(False) is False
    assert _parse_is_complete("false") is False
    assert _parse_is_complete("False") is False
    assert _parse_is_complete("TRUE") is True


# ---------- 2. is_complete=false 直接进 _handle_incomplete ----------
def test_handle_incomplete_no_question_and_view(env):
    storage, controller, first, captured = env
    context = controller._handle_incomplete(
        0, "r1", 2, "t1", "x.png", "t2", first, 15.0, True, 2, 1
    )
    assert len(storage.get_questions("r1")) == 1  # 不建主记录
    shots = storage.get_screenshots("r1")
    assert len(shots) == 1
    assert shots[0].question_number == 2
    assert shots[0].processing_status == "incomplete"
    assert shots[0].recognition_status == "success"
    assert shots[0].is_duplicate == 0
    assert shots[0].duplicate_result == "{}"
    assert context[4] == 15.0
    assert context[1] == 0
    assert "第 1/3 张" in captured[0].explanation
    assert captured[0].status == "incomplete"
    assert captured[0].incomplete_retry == 1
    errors = storage.get_errors("r1")
    assert len(errors) == 1
    assert errors[0].error_type == "question_incomplete"
    assert errors[0].handling_result == "15 秒后重新截图，累计第 1/3 张"


# ---------- 3. 累计链：extra_images 逐次增加 ----------
def test_chain_accumulates_extra_images(env, monkeypatch, patched):
    _, controller, first, _ = env
    calls = []

    async def fake_analyze(**kwargs):
        calls.append(kwargs)
        return _result(_incomplete_biz())

    monkeypatch.setattr(ai_client, "analyze_once", fake_analyze)

    asyncio.run(controller._process_round(0, "r1", 1, first, 0, 15.0, True, 15.0))
    asyncio.run(controller._process_round(0, "r1", 2, first, 0, 15.0, True, 15.0))
    asyncio.run(controller._process_round(0, "r1", 3, first, 0, 15.0, True, 15.0))

    assert len(calls) >= 3
    assert len(calls[0]["extra_images"]) == 0
    assert len(calls[1]["extra_images"]) == 1
    assert len(calls[2]["extra_images"]) == 2
    assert all(c["force_answer"] is False for c in calls[:3])


# ---------- 4. 第 3 张仍不完整：额外 force_answer 请求并建题 ----------
def test_third_incomplete_forces_answer_and_builds_question(env, monkeypatch, patched):
    storage, controller, first, _ = env
    controller._incomplete_chain = {
        "paths": ["p1.png", "p2.png"],
        "times": ["t1", "t2"],
        "rounds": [1, 2],
        "base_number": 2,
    }
    calls = []

    async def fake_analyze(**kwargs):
        calls.append(kwargs)
        if kwargs.get("force_answer"):
            return _result(_biz(is_complete=True, answer="强制答案"))
        return _result(_incomplete_biz())

    monkeypatch.setattr(ai_client, "analyze_once", fake_analyze)
    asyncio.run(controller._process_round(0, "r1", 3, first, 0, 15.0, True, 15.0))

    assert calls[-1]["force_answer"] is True
    assert len(calls[-1]["extra_images"]) == 2  # 共 3 张图（主图 + 2 张历史）
    assert controller._incomplete_chain is None
    questions = storage.get_questions("r1")
    assert len(questions) == 2
    assert questions[1].number == 2
    assert questions[1].is_complete == 1
    assert questions[1].answer == "强制答案"


# ---------- 5. 中途恢复 true：清链、正常建题 ----------
def test_recovered_complete_clears_chain(env, monkeypatch, patched):
    storage, controller, first, captured = env
    controller._incomplete_chain = {
        "paths": ["p1.png"], "times": ["t1"], "rounds": [1], "base_number": 2,
    }

    async def fake_analyze(**kwargs):
        return _result(_biz(is_complete=True, answer="恢复答案"))

    monkeypatch.setattr(ai_client, "analyze_once", fake_analyze)
    asyncio.run(controller._process_round(0, "r1", 2, first, 0, 15.0, True, 15.0))

    assert controller._incomplete_chain is None
    questions = storage.get_questions("r1")
    assert len(questions) == 2
    assert questions[1].number == 2
    assert questions[1].is_complete == 1
    assert captured[0].answer == "恢复答案"


# ---------- 6. 多图 part 顺序与 force_answer 文本 ----------
def test_request_body_multi_image_and_force_answer():
    body = ai_client.build_request_body("m", "sys", {}, "BASE0", ["BASE1", "BASE2"], True)
    parts = body["messages"][1]["content"]
    assert parts[0]["type"] == "text"
    assert "以下共 3 张截图" in parts[0]["text"]
    assert "强制出答案" in parts[0]["text"]
    assert "answer 不得为空" in parts[0]["text"]
    assert [p["image_url"]["url"] for p in parts[1:]] == [
        "data:image/png;base64,BASE0",
        "data:image/png;base64,BASE1",
        "data:image/png;base64,BASE2",
    ]
    # 老调用兼容
    old = ai_client.build_request_body("m", "sys", {}, "QUJD")
    assert old["messages"][1]["content"][1]["image_url"]["url"] == "data:image/png;base64,QUJD"


# ---------- 9. 重试链 AI 失败（n<3）：status=failed 且文案如实写 AI ----------
def test_chain_ai_failure_before_third_shows_failed(env, monkeypatch, patched):
    """改动2：重试链中 json_parse 失败且 n<3，悬浮窗须为 failed 且文案含 AI，不再误报题目不完整。"""
    storage, controller, first, captured = env
    controller._incomplete_chain = {
        "paths": ["p1.png"], "times": ["t1"], "rounds": [1], "base_number": 2,
    }
    failed = ai_client.AIResult(False, None, '{"raw":"kept"}', "json_parse", "非法 JSON")

    async def fake_analyze(**kwargs):
        return failed

    monkeypatch.setattr(ai_client, "analyze_once", fake_analyze)
    context = asyncio.run(controller._process_round(0, "r1", 2, first, 0, 15.0, True, 15.0))

    assert captured[0].status == "failed"
    assert captured[0].status != "incomplete"
    assert "AI" in captured[0].explanation
    assert "题目不完整" not in captured[0].explanation
    assert "15 秒" in captured[0].explanation
    assert context[4] == 15.0  # n<3 维持 15 秒重试
    errors = storage.get_errors("r1")
    assert errors[0].error_type == "ai_json_parse"
    assert "AI 失败后重试" in errors[0].handling_result
    assert "题目不完整" not in errors[0].handling_result
    assert "RAW_MARKER" in errors[0].raw_response or "kept" in errors[0].raw_response


# ---------- 10. 第 3 张解析失败：走 force_answer 兜底而非 15 秒重试 ----------
def test_chain_ai_failure_at_third_triggers_force_answer(env, monkeypatch, patched):
    """改动3：n>=3 且解析失败时不得直接 return，须再发一次 force_answer=True。"""
    storage, controller, first, captured = env
    controller._incomplete_chain = {
        "paths": ["p1.png", "p2.png"],
        "times": ["t1", "t2"],
        "rounds": [1, 2],
        "base_number": 2,
    }
    calls = []

    async def fake_analyze(**kwargs):
        calls.append(kwargs)
        if kwargs.get("force_answer"):
            return _result(_biz(is_complete=True, answer="兜底答案"))
        return ai_client.AIResult(False, None, "RAW_MARKER", "json_parse", "缺右括号")

    monkeypatch.setattr(ai_client, "analyze_once", fake_analyze)
    asyncio.run(controller._process_round(0, "r1", 3, first, 0, 15.0, True, 15.0))

    assert len(calls) == 2
    assert calls[0]["force_answer"] is False
    assert calls[1]["force_answer"] is True
    assert len(calls[1]["extra_images"]) == 2  # 本轮主图 + 2 历史 = 3 张
    assert controller._incomplete_chain is None
    questions = storage.get_questions("r1")
    assert questions[1].answer == "兜底答案"
    assert questions[1].is_complete == 1
    assert any(e.error_type == "ai_json_parse" for e in storage.get_errors("r1"))


# ---------- 11. 第 3 张 force_answer 仍失败：保留既有 _handle_ai_failure 行为 ----------
def test_chain_force_answer_failure_uses_existing_handler(env, monkeypatch, patched):
    _, controller, first, captured = env
    controller._incomplete_chain = {
        "paths": ["p1.png", "p2.png"],
        "times": ["t1", "t2"],
        "rounds": [1, 2],
        "base_number": 2,
    }
    calls = []

    async def fake_analyze(**kwargs):
        calls.append(kwargs)
        return ai_client.AIResult(False, None, "RAW", "json_parse", "失败")

    monkeypatch.setattr(ai_client, "analyze_once", fake_analyze)
    context = asyncio.run(controller._process_round(0, "r1", 3, first, 0, 15.0, True, 15.0))

    assert calls[-1]["force_answer"] is True
    assert context[4] >= 5.0
    assert captured[0].status == "failed"
    assert controller._incomplete_chain is None


# ---------- 7. Question.is_complete 默认 1 且落库往返 ----------
def test_question_default_and_roundtrip(tmp_path):
    data_dir = tmp_path / "data"
    storage = Storage(db_path=data_dir / "assistant.db", data_dir=data_dir)
    assert Question(run_id="r", number=1).is_complete == 1
    storage.create_run(Run(run_id="r", start_time=now_text()))
    storage.insert_question(Question(run_id="r", number=1))
    storage.insert_question(Question(run_id="r", number=2, is_complete=0))
    assert storage.get_question_by_number("r", 1).is_complete == 1
    assert storage.get_question_by_number("r", 2).is_complete == 0


# ---------- 8. 旧库迁移补 is_complete 列 ----------
def test_migration_adds_is_complete_column(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE questions (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, "
        "number INTEGER NOT NULL, uncertain_flag INTEGER DEFAULT 0)"
    )
    conn.commit()
    conn.close()

    Storage(db_path=db, data_dir=tmp_path / "data")

    conn = sqlite3.connect(db)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(questions)")}
    conn.close()
    assert "is_complete" in columns


# ---------- F1. 空图轮不入链、历史空图不产生非法 data URL ----------
def test_empty_history_image_is_filtered_and_not_counted(env, monkeypatch, tmp_path):
    """F1：链中含空图文件时，extra_images 不含空串、不产生非法 data URL，
    且空图轮不占用『最多 3 张』的额度。"""
    _, controller, first, _ = env
    empty_path = tmp_path / "empty.png"
    empty_path.write_bytes(b"")  # 真实空文件
    valid_path = tmp_path / "valid.png"
    valid_path.write_bytes(b"png")

    monkeypatch.setattr(screenshot, "capture_primary_png", lambda path, region=None: (True, ""))
    monkeypatch.setattr(
        screenshot, "read_png_base64",
        lambda path: "" if str(path).endswith("empty.png") else "IMG",
    )
    controller._incomplete_chain = {
        "paths": [str(empty_path), str(valid_path)],
        "times": ["t1", "t2"],
        "rounds": [1, 2],
        "base_number": 2,
    }
    calls = []

    async def fake_analyze(**kwargs):
        calls.append(kwargs)
        return _result(_incomplete_biz())

    monkeypatch.setattr(ai_client, "analyze_once", fake_analyze)
    asyncio.run(controller._process_round(0, "r1", 3, first, 0, 15.0, True, 15.0))

    # 历史空图被过滤，不进入 extra_images
    assert "" not in calls[0]["extra_images"]
    assert len(calls[0]["extra_images"]) == 1  # 仅 valid.png
    # 任何图片 part 都不得是空 data URL
    for call in calls:
        urls = [
            p["image_url"]["url"]
            for p in ai_client.build_user_content(
                {}, call["image_b64"], call["extra_images"],
                force_answer=call["force_answer"],
            )
            if p["type"] == "image_url"
        ]
        assert "data:image/png;base64," not in urls
    # 空图轮已从链中剔除，不占用 3 张额度（valid + 本轮 = 2）
    assert len(controller._incomplete_chain["paths"]) == 2


# ---------- F2. 多图文案与实际图序自洽 ----------
def test_multi_image_text_matches_actual_order():
    parts = ai_client.build_user_content({}, "BASE_NEW", ["BASE_OLD1", "BASE_OLD2"])
    text = parts[0]["text"]
    # 旧的错误表述（宣称所有截图都按采集时间从早到晚）必须消失
    assert "以下共 3 张截图，按采集时间从早到晚排列" not in text
    # 新的自洽描述：第一张本轮最新，其余历史按采集时间从早到晚
    assert "第一张为本轮最新截图" in text
    assert "其余 2 张为历史截图（按采集时间从早到晚排列）" in text
    # 图序不动：本轮最新在前，历史随后
    assert [p["image_url"]["url"] for p in parts[1:]] == [
        "data:image/png;base64,BASE_NEW",
        "data:image/png;base64,BASE_OLD1",
        "data:image/png;base64,BASE_OLD2",
    ]
