"""调度公式单测（BR-03）：衰减、下限、新题重置、首次等待、未知题型。"""

import pytest

from app.scheduler import BASE_WAIT, compute_wait


def test_decay_sequence_to_floor():
    """选择题 15 -> 12 -> 9.6 -> 7.68 -> 6.144 -> 5（下限）。"""
    previous = 15.0
    expected = [12.0, 9.6, 7.68, 6.144, 5.0, 5.0]
    for repeat, wanted in enumerate(expected, start=1):
        actual = compute_wait("choice", repeat, previous, True)
        assert actual == pytest.approx(wanted)
        previous = actual


def test_base_wait_by_type():
    for question_type, wanted in BASE_WAIT.items():
        assert compute_wait(question_type, 0, 0.0, False) == wanted


def test_first_wait_is_independent():
    """首次等待使用独立配置值，不受题型与后续间隔影响。"""
    assert compute_wait("programming", 0, 300.0, True, first_wait=30, is_first=True) == 30.0
    assert compute_wait("choice", 5, 5.0, True, first_wait=30, is_first=True) == 30.0


def test_new_question_resets_decay():
    """新题 repeat_count<=0 时重置为基础等待时间。"""
    assert compute_wait("question", 0, 5.0, True) == 180.0
    assert compute_wait("choice", -1, 5.0, True) == 15.0


def test_unknown_type_reuses_previous_or_default():
    """未知题型沿用上一轮等待；无上一题则 15 秒（U-10）。"""
    assert compute_wait("unknown", 3, 180.0, True) == 180.0
    assert compute_wait("unknown", 0, 0.0, False) == 15.0


def test_illegal_type_treated_as_unknown():
    assert compute_wait("not-a-type", 0, 42.0, True) == 42.0
    assert compute_wait("not-a-type", 0, 0.0, False) == 15.0


def test_unknown_with_zero_previous_never_busy_loops():
    """D2：调用方误传 previous_wait=0 时也必须 >=5 秒，无上一题则 15 秒。"""
    assert compute_wait("unknown", 0, 0.0, True) >= 5.0
    assert compute_wait("unknown", 0, 0.0, True) == 5.0
    assert compute_wait("unknown", 0, 0.0, False) == 15.0


def test_repeat_min_wait_long_questions():
    """编程题/问答题重复时下限稳定在 120s，多轮衰减不跌破。"""
    assert compute_wait("programming", 10, 5.0, True) == 120.0
    assert compute_wait("question", 10, 5.0, True) == 120.0

    for question_type in ("programming", "question"):
        previous = BASE_WAIT[question_type]
        for repeat in range(1, 20):
            actual = compute_wait(question_type, repeat, previous, True)
            assert actual >= 120.0, (question_type, repeat, actual)
            previous = actual
        assert previous == pytest.approx(120.0), question_type


def test_repeat_min_wait_short_questions_unchanged():
    """选择题/判断题重复题仍衰减到 MIN_WAIT=5.0，不受 120s 影响。"""
    assert compute_wait("choice", 10, 5.0, True) == 5.0
    assert compute_wait("judgment", 10, 5.0, True) == 5.0

    for question_type in ("choice", "judgment"):
        previous = BASE_WAIT[question_type]
        for repeat in range(1, 20):
            actual = compute_wait(question_type, repeat, previous, True)
            assert actual >= 5.0
            previous = actual
        assert previous == pytest.approx(5.0), question_type


def test_repeat_min_wait_unknown_unchanged():
    """unknown 与非法类型仍沿用原等待/15s，不受 120s 下限影响。"""
    assert compute_wait("unknown", 10, 5.0, True) == 5.0
    assert compute_wait("unknown", 10, 180.0, True) == 180.0
    assert compute_wait("unknown", 10, 0.0, False) == 15.0
    assert compute_wait("not-a-type", 10, 42.0, True) == 42.0
    assert compute_wait("not-a-type", 10, 0.0, False) == 15.0


def test_first_wait_and_new_question_unaffected():
    """首次等待与新题重置仍走原分支，不施加 120s 下限。"""
    assert compute_wait("programming", 10, 5.0, True, first_wait=30, is_first=True) == 30.0
    assert compute_wait("choice", 10, 5.0, True, first_wait=8, is_first=True) == 8.0
    assert compute_wait("question", 0, 5.0, True) == 180.0
    assert compute_wait("programming", -1, 5.0, True) == 300.0
