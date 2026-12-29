"""控制器逻辑单测：判重只比上一题、U-01 不确定按新题、迟到响应丢弃。

全部使用内存态 Storage 与构造好的 AIResult，不发起任何真实网络请求。
"""

from __future__ import annotations

import os

import pytest

# 统一为 offscreen QApplication：QCoreApplication 会成为 QApplication.instance()
# 导致后续 UI 测试创建 QMainWindow 时进程崩溃（QApplication 是其子类，不影响本文件）
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from app.ai_client import AIResult, build_request_body, parse_json_object
from app.config import DEFAULT_SERVICE_URL, AppConfig, encrypt_api_key
from app.controller import (
    MODE_AUTO, MODE_MANUAL, STATE_PROCESSING, STATE_QUOTA_PAUSED, STATE_STOPPED,
    STATE_WAITING, Controller,
)
from app.models import Question, Run
from app.storage import Storage, now_text


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def env(tmp_path, qapp):
    data_dir = tmp_path / "data"
    storage = Storage(db_path=data_dir / "assistant.db", data_dir=data_dir)
    storage.create_run(Run(run_id="r1", start_time=now_text()))
    first = Question(
        run_id="r1", number=1, content="第一题：1+1=?", options='[{"mark":"A","text":"2"}]',
        question_type="choice", answer="A. 2", explanation="因为 1+1=2",
        first_screenshot_time=now_text(), ai_complete_time=now_text(), status="success",
    )
    storage.insert_question(first)
    controller = Controller(storage)
    captured = []
    controller.answerReady.connect(captured.append)
    return storage, controller, first, captured


def _ai_result(is_duplicate: bool, confidence: str, answer: str = "B. 3",
               content: str = "当前题目：2+2=?", qtype: str = "choice",
               recognition_status: str = "success") -> AIResult:
    return AIResult(True, {
        "recognition": {
            "content": content,
            "options": [{"mark": "A", "text": "2"}, {"mark": "B", "text": "3"}],
            "screen_number": "7",
            "question_type": qtype,
            "recognition_status": recognition_status,
        },
        "duplicate": {
            "is_duplicate": is_duplicate, "confidence": confidence, "reason": "单测构造",
        },
        "answer": {"answer": answer, "explanation": "解析文本"},
    }, '{"raw":"kept"}')


def test_high_confidence_duplicate_reuses_answer_and_creates_no_question(env):
    """高置信重复：忽略返回答案，复用上一题，只写截图记录（BR-02）。"""
    storage, controller, first, captured = env
    result = _ai_result(True, "high", answer="B. 3")

    context = controller._handle_ai_success(
        0, "r1", 2, "t1", "x.png", "t2", first, 0, 15.0, True, 15.0, result
    )

    assert len(storage.get_questions("r1")) == 1          # 未创建主记录
    assert len(storage.get_screenshots("r1")) == 1        # 只写截图记录
    shot = storage.get_screenshots("r1")[0]
    assert shot.is_duplicate == 1 and shot.question_number == 1
    assert captured[0].answer == "A. 2"                   # 复用而非覆盖
    assert context[1] == 1                                # repeat_count 递增
    assert context[4] == pytest.approx(12.0)              # 衰减 15 -> 12


def test_low_confidence_duplicate_is_new_pending_question(env):
    """U-01：不确定按新题处理，标记 pending，绝不覆盖上一题答案。"""
    storage, controller, first, captured = env
    result = _ai_result(True, "low", answer="新答案")

    context = controller._handle_ai_success(
        0, "r1", 2, "t1", "x.png", "t2", first, 0, 15.0, True, 15.0, result
    )

    questions = storage.get_questions("r1")
    assert len(questions) == 2
    assert questions[0].answer == "A. 2"                  # 上一题答案未被覆盖
    assert questions[1].number == 2
    assert questions[1].status == "pending"
    assert questions[1].uncertain_flag == 1
    assert questions[1].answer == "新答案"
    assert captured[0].status == "pending"
    assert context[1] == 0                                # 新题重置衰减


def test_duplicate_context_only_contains_last_question(env):
    """判重上下文只含最后一条题目，不与 001/002 等更早题目比较。"""
    storage, controller, first, _ = env
    storage.insert_question(Question(run_id="r1", number=2, content="第二题"))
    storage.insert_question(Question(run_id="r1", number=3, content="第三题"))

    last = storage.get_last_question("r1")
    assert last is not None and last.number == 3
    context = Controller._previous_context(last)
    assert context["number"] == 3
    assert "第三题" in str(context)
    assert "第一题" not in str(context)
    assert "第二题" not in str(context)


def test_new_question_resets_decay_in_controller(env):
    """非重复新题：使用题型基础等待时间，重复计数归零。"""
    storage, controller, first, _ = env
    result = _ai_result(False, "high", qtype="programming")
    context = controller._handle_ai_success(
        0, "r1", 2, "t1", "x.png", "t2", first, 4, 5.0, True, 5.0, result
    )
    assert context[1] == 0
    assert context[4] == pytest.approx(300.0)


def test_recognition_failure_uses_unknown_type(env):
    """识别失败：按未知题型沿用上一轮间隔，题号照常递增。"""
    storage, controller, first, captured = env
    result = _ai_result(False, "high", recognition_status="failed")
    context = controller._handle_ai_success(
        0, "r1", 2, "t1", "x.png", "t2", first, 3, 180.0, True, 180.0, result
    )
    questions = storage.get_questions("r1")
    assert len(questions) == 2
    assert questions[1].question_type == "unknown"
    assert questions[1].status == "failed"
    assert context[4] == pytest.approx(180.0)


def test_stale_generation_response_is_discarded(env):
    """停止后 generation 递增，迟到响应因 token 不匹配被丢弃。"""
    _, controller, _, _ = env
    assert controller._stopped(0) is False
    controller._generation += 1
    assert controller._stopped(0) is True


def test_json_tolerant_parse_and_request_contract():
    """AI 响应带围栏仍可解析；请求体符合综合调用契约（无网络）。"""
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object('说明：\n{"a": 1}\n完毕') == {"a": 1}
    assert parse_json_object("not json") is None

    body = build_request_body("deepseek-flash", "sys", {}, "QUJD")
    assert body["temperature"] == 0.2
    assert body["response_format"] == {"type": "json_object"}
    user_parts = body["messages"][1]["content"]
    assert user_parts[0]["type"] == "text"
    assert user_parts[1]["image_url"]["url"] == "data:image/png;base64,QUJD"


def test_ai_failure_wait_never_zero_and_raw_is_persisted(env):
    """D2+D4：异常轮等待 >=5 秒，且 AI 原始响应体完整落库可检索。"""
    storage, controller, first, _ = env
    raw = '{"choices":[{"message":{"content":"RAW_MARKER_ZZZ"}}]}'
    result = AIResult(False, None, raw, "json_parse", "非法 JSON")

    context = controller._handle_ai_failure(
        0, "r1", 2, "t1", "x.png", "t2", first,
        0.0, False, 15.0, result,  # previous_wait=0, has_previous=False, wait_seconds=15
    )
    assert context[4] >= 5.0

    errors = storage.get_errors("r1")
    assert any("RAW_MARKER_ZZZ" in (e.raw_response or "") for e in errors)


def test_pause_resume_control_flags(env):
    """D3：暂停置 PAUSED 且 resume 清除暂停标志、恢复非暂停状态。"""
    _, controller, _, _ = env
    controller._set_state("PROCESSING")
    controller.pause()
    assert controller.current_state() == "PAUSED"
    assert controller._is_paused() is True

    controller.resume()
    assert controller._is_paused() is False
    assert controller.current_state() != "PAUSED"


# ---------- 全局热键跳过等待 ----------
def test_trigger_skip_wait_only_in_waiting_state(env):
    """Ctrl+Alt+K 在 WAITING / PROCESSING / QUOTA_PAUSED 三态生效，其它状态忽略。"""
    _, controller, _, _ = env
    controller._skip_wait_flag = False
    for state in ("IDLE", "STOPPED", "PAUSED"):
        controller._set_state(state)
        assert controller.trigger_skip_wait() is False
        assert controller._skip_wait_flag is False

    # PROCESSING：预约快速下一张，置位但不打断在途请求
    controller._set_state(STATE_PROCESSING)
    assert controller.trigger_skip_wait() is True
    assert controller._skip_wait_flag is True
    # 连按多次仍是单个布尔标志，一次触发只被消费一次
    assert controller._consume_skip_wait() is True
    assert controller._consume_skip_wait() is False

    controller._set_state(STATE_WAITING)
    assert controller.trigger_skip_wait() is True
    assert controller._skip_wait_flag is True

    controller._skip_wait_flag = False
    controller._set_state(STATE_QUOTA_PAUSED)
    assert controller.trigger_skip_wait() is True
    assert controller._skip_wait_flag is True


def test_consume_skip_wait_is_atomic(env):
    """读取并清除标志在同一把锁内完成，一次触发只被消费一次。"""
    _, controller, _, _ = env
    controller._skip_wait_flag = False
    assert controller._consume_skip_wait() is False
    controller._skip_wait_flag = True
    assert controller._consume_skip_wait() is True
    assert controller._skip_wait_flag is False
    assert controller._consume_skip_wait() is False


def test_skip_wait_reserved_during_processing_is_consumed_next_waiting(env, monkeypatch):
    """PROCESSING 期间按热键只预约：不打断在途请求，标志留到下一轮 WAITING 才被消费为 3 秒。"""
    import asyncio

    import app.controller as ctrl_mod

    _, controller, _, _ = env
    waits: list[float] = []
    flag_before_second_wait = {"value": None}
    processed = {"n": 0}
    emits: list[dict] = []
    controller.statusUpdated.connect(lambda d: emits.append(dict(d)))

    original_wait = controller._wait_interruptible

    async def real_wait_with_record(total, gen):
        waits.append(float(total))
        if len(waits) == 2:
            # 下一轮 WAITING 开始前：上一轮 PROCESSING 置的 flag 应仍未被消费
            flag_before_second_wait["value"] = controller._skip_wait_flag
        return await original_wait(total, gen)

    async def fake_process_round(gen, run_id, round_no, last_question, repeat_count,
                                 previous_wait, has_previous, wait_seconds):
        processed["n"] += 1
        if processed["n"] == 1:
            # 模拟正在等模型返回：此时按热键只应预约，不消费
            assert controller.current_state() == ctrl_mod.STATE_PROCESSING
            assert controller.trigger_skip_wait() is True
            assert controller._skip_wait_flag is True
            return last_question, repeat_count, previous_wait, has_previous, 60.0
        controller._stop_flag = True  # 结束循环，避免真实等待
        return last_question, repeat_count, previous_wait, has_previous, wait_seconds

    async def fake_sleep(step, *args, **kwargs):
        try:
            n = float(step)
        except (TypeError, ValueError):
            return
        if n > 1.0:  # 忽略 asyncio 内部可能的大间隔调用
            return
        # 不真正睡眠，仅驱动逻辑推进

    monkeypatch.setattr(controller, "_wait_interruptible", real_wait_with_record)
    monkeypatch.setattr(controller, "_process_round", fake_process_round)
    monkeypatch.setattr(ctrl_mod.asyncio, "sleep", fake_sleep)

    asyncio.run(controller._run_loop(0))

    assert processed["n"] == 2
    # PROCESSING 置位后 _process_round 未消费，flag 完整保留到下一轮 WAITING
    assert flag_before_second_wait["value"] is True
    assert waits[1] == 60.0  # 传入 _wait_interruptible 的原始 total
    reset = [e for e in emits if e.get("total") == ctrl_mod.SKIP_WAIT_DELAY_SECONDS]
    assert reset, "下一轮等待应被重置为 total=3.0"
    assert reset[0]["countdown"] <= 3.0
    assert controller._skip_wait_flag is False  # 已在下一轮 WAITING 被消费


def test_skip_wait_resets_remaining_and_total_to_three(env, monkeypatch):
    """触发后把剩余时间与进度总量重置为 3.0；sleep 被替换，不等真实 3 秒。"""
    import asyncio

    import app.controller as ctrl_mod

    _, controller, _, _ = env
    controller._set_state(STATE_WAITING)
    emits = []
    controller.statusUpdated.connect(lambda d: emits.append(dict(d)))

    sleep_calls = {"n": 0}

    async def fake_sleep(step, *args, **kwargs):
        try:
            n = float(step)
        except (TypeError, ValueError):
            return
        if n > 1.0:  # 忽略 asyncio 内部可能的大间隔调用
            return
        sleep_calls["n"] += 1
        if sleep_calls["n"] == 3:
            assert controller.trigger_skip_wait() is True

    monkeypatch.setattr(ctrl_mod.asyncio, "sleep", fake_sleep)

    assert asyncio.run(controller._wait_interruptible(60.0, 0)) is True

    reset = [e for e in emits if e.get("total") == float(ctrl_mod.SKIP_WAIT_DELAY_SECONDS)]
    assert ctrl_mod.SKIP_WAIT_DELAY_SECONDS == 3.0
    assert reset, "触发跳过后的 emit 应使用 total=3.0"
    assert reset[0]["countdown"] <= 3.0
    assert reset[-1]["countdown"] < 0.5
    # 一次触发只重置一次：reset 段 tick 数约 3.0/0.1=30；
    # 若标志未清除会每 tick 重置为 3.0，协程永不结束（asyncio.run 不会返回）。
    assert 20 <= len(reset) <= 35
    assert controller._skip_wait_flag is False  # 标志已被消费


def test_start_run_resets_skip_flag(env, monkeypatch):
    """新一轮任务干净开始：start_run 清除上一轮遗留的跳过标志。"""
    _, controller, _, _ = env
    monkeypatch.setattr(controller, "start", lambda: None)  # 不启动真实 QThread
    controller._skip_wait_flag = True
    controller.start_run(AppConfig(), "test-key")
    assert controller._skip_wait_flag is False
    assert controller._generation == 1


# ---------- 截图模式状态机：自动 / 手动 ----------
def test_set_and_toggle_capture_mode(env):
    """模式切换接口：默认 auto；非法值拒绝且不改变；toggle 来回切换并置重置标志。"""
    _, controller, _, _ = env
    assert controller.current_capture_mode() == MODE_AUTO

    controller._reset_wait_flag = False
    assert controller.set_capture_mode(MODE_MANUAL) is True
    assert controller.current_capture_mode() == MODE_MANUAL
    assert controller._reset_wait_flag is True

    # 非法值（含空串）一律拒绝，模式与重置标志都不变
    controller._reset_wait_flag = False
    assert controller.set_capture_mode("bogus") is False
    assert controller.set_capture_mode("") is False
    assert controller.current_capture_mode() == MODE_MANUAL
    assert controller._reset_wait_flag is False

    assert controller.toggle_capture_mode() == MODE_AUTO
    assert controller.current_capture_mode() == MODE_AUTO
    assert controller._reset_wait_flag is True
    assert controller.toggle_capture_mode() == MODE_MANUAL
    assert controller.current_capture_mode() == MODE_MANUAL
    assert controller._reset_wait_flag is True


def test_consume_reset_wait_is_atomic(env):
    """模式切换重置标志原子消费，一次切换只重置一次。"""
    _, controller, _, _ = env
    controller._reset_wait_flag = False
    assert controller._consume_reset_wait() is False
    controller._reset_wait_flag = True
    assert controller._consume_reset_wait() is True
    assert controller._reset_wait_flag is False
    assert controller._consume_reset_wait() is False


def test_start_run_loads_capture_mode_and_clears_reset_flag(env, monkeypatch):
    """start_run 读取配置模式（非法回落 auto），并清掉上一轮的重置标志。"""
    _, controller, _, _ = env
    monkeypatch.setattr(controller, "start", lambda: None)  # 不启动真实 QThread
    controller._reset_wait_flag = True
    controller.start_run(AppConfig(capture_mode="manual"), "test-key")
    assert controller.current_capture_mode() == MODE_MANUAL
    assert controller._reset_wait_flag is False
    assert controller._skip_wait_flag is False

    # 直接构造的非法配置也必须回落 auto
    controller.start_run(AppConfig(capture_mode="bogus"), "test-key")
    assert controller.current_capture_mode() == MODE_AUTO


def test_mode_switch_resets_wait_to_initial(env, monkeypatch):
    """自动等 15 秒过了 5 秒（剩 10 秒）切模式：下一 tick 恢复为 15 秒从头等。"""
    import asyncio

    import app.controller as ctrl_mod

    _, controller, _, _ = env
    controller._config.first_wait_seconds = 15.0
    controller.set_capture_mode(MODE_MANUAL)   # 切到手动
    controller.set_capture_mode(MODE_AUTO)     # 再切回自动，置位 reset flag
    assert controller._reset_wait_flag is True
    assert controller.current_capture_mode() == MODE_AUTO

    emits: list[dict] = []
    controller.statusUpdated.connect(lambda d: emits.append(dict(d)))

    async def fake_sleep(step, *args, **kwargs):
        controller._stop_flag = True  # 首 tick 睡完即停，避免真实长等待

    monkeypatch.setattr(ctrl_mod.asyncio, "sleep", fake_sleep)

    # 传入 total=10.0（模拟已过 5 秒剩 10 秒），消费 reset 后应从 15 秒重新开始
    assert asyncio.run(controller._wait_interruptible(10.0, 0)) is False
    assert emits, "应至少发出一次倒计时"
    assert emits[0]["total"] == 15.0
    assert emits[0]["countdown"] <= 15.0
    assert controller._reset_wait_flag is False  # 只消费一次


def test_manual_mode_never_auto_triggers(env, monkeypatch):
    """手动模式挂起不自动截图；按 Ctrl+Alt+K 后才走 3 秒倒计时并触发。"""
    import asyncio

    import app.controller as ctrl_mod

    _, controller, _, _ = env
    controller.set_capture_mode(MODE_MANUAL)
    monkeypatch.setattr(ctrl_mod, "SKIP_WAIT_DELAY_SECONDS", 0.05)  # 避免真等 3 秒

    async def scenario():
        # 传入极短 total=0.1：手动模式仍绝不自动返回（等待超时证明挂起）
        try:
            await asyncio.wait_for(controller._wait_interruptible(0.1, 0), timeout=0.3)
        except asyncio.TimeoutError:
            pass
        else:
            raise AssertionError("手动模式不得自动触发截图")

        # 快捷键置位（WAITING 态），应被消费并进入 armed 3 秒倒计时
        controller._set_state(STATE_WAITING)
        assert controller.trigger_skip_wait() is True
        return await asyncio.wait_for(controller._wait_interruptible(0.1, 0), timeout=1.0)

    assert asyncio.run(scenario()) is True
    assert controller._skip_wait_flag is False


def test_manual_wait_status_emitted(env, monkeypatch):
    """手动模式挂起时 statusUpdated 收到且只收到一次 {"manual_wait": True}。"""
    import asyncio

    import app.controller as ctrl_mod

    _, controller, _, _ = env
    controller.set_capture_mode(MODE_MANUAL)
    emits: list[dict] = []
    controller.statusUpdated.connect(lambda d: emits.append(dict(d)))

    async def fake_sleep(step, *args, **kwargs):
        controller._stop_flag = True  # 挂起后首 tick 即停，驱动逻辑退出

    monkeypatch.setattr(ctrl_mod.asyncio, "sleep", fake_sleep)

    assert asyncio.run(controller._wait_interruptible(15.0, 0)) is False
    manual_emits = [e for e in emits if e.get("manual_wait") is True]
    assert len(manual_emits) == 1


# ---------- 客户端强制服务模式 ----------
def test_service_url_defaults_when_blank_in_config():
    """强制服务模式：service_url 为空/空白时回落到默认服务地址，杜绝直连。"""
    assert AppConfig().service_url == DEFAULT_SERVICE_URL
    assert AppConfig.from_dict({}).service_url == DEFAULT_SERVICE_URL
    assert AppConfig.from_dict({"service_url": ""}).service_url == DEFAULT_SERVICE_URL
    assert AppConfig.from_dict({"service_url": "   "}).service_url == DEFAULT_SERVICE_URL
    # 显式非空地址原样保留
    assert AppConfig.from_dict({"service_url": "http://127.0.0.1:9999"}).service_url == "http://127.0.0.1:9999"


def test_start_run_always_uses_decrypted_license_key(env, monkeypatch):
    """强制服务模式：start_run 始终解密授权密钥，忽略传入的 api_key。"""
    _, controller, _, _ = env
    monkeypatch.setattr(controller, "start", lambda: None)  # 不启动真实 QThread
    cfg = AppConfig(service_url="", license_key_encrypted=encrypt_api_key("license-abc"))
    controller.start_run(cfg, "deepseek-api-key-xyz")
    assert controller._api_key == "license-abc"          # 用的是授权密钥，不是传入的 api_key
    assert controller._config is cfg
    assert controller._skip_wait_flag is False


def test_analyze_transport_always_service_transport(env):
    """强制服务模式：_analyze_transport 始终返回非 None 的服务传输（空地址也回落到默认）。"""
    _, controller, _, _ = env
    controller._config = AppConfig(service_url="")      # 空地址也必须走服务传输
    controller._api_key = "license-abc"
    transport = controller._analyze_transport()
    assert transport is not None
    assert callable(transport)


# ---------- 额度耗尽暂停与重新激活 ----------
def _quota_result(reason: str = "quota_exhausted") -> AIResult:
    return AIResult(False, None, "", "http_error", "授权额度已用尽", reason)


def test_quota_exhausted_pauses_and_reactivates(env, monkeypatch):
    """额度耗尽：明确提示 + 置暂停标志 + 停止截图/请求 + Ctrl+Alt+K 恢复 WAITING。"""
    import asyncio

    import app.controller as ctrl_mod

    storage, controller, first, captured = env
    calls = {"analyze": 0, "capture": 0}
    seen: list[dict] = []

    async def fake_analyze_once(**kwargs):
        calls["analyze"] += 1
        seen.append(kwargs)
        return _quota_result()

    def fake_capture(*args, **kwargs):
        calls["capture"] += 1
        return True, "ok"

    monkeypatch.setattr(ctrl_mod.ai_client, "analyze_once", fake_analyze_once)
    monkeypatch.setattr(ctrl_mod.screenshot, "capture_primary_png", fake_capture)
    monkeypatch.setattr(ctrl_mod.screenshot, "read_png_base64", lambda p: "QUJD")

    context = asyncio.run(controller._process_round(
        0, "r1", 2, first, 3, 60.0, True, 60.0,
    ))

    assert calls == {"analyze": 1, "capture": 1}
    assert "charge_group" not in seen[0]
    assert controller._is_quota_paused() is True
    assert controller._incomplete_chain is None
    assert context == (first, 3, 60.0, True, 60.0)  # 题号/上下文/衰减原样保留

    view = captured[-1]
    assert view.status == "quota_exhausted"
    assert view.number == first.number
    assert "额度已用尽" in view.explanation and "Ctrl+Alt+K" in view.explanation

    errors = storage.get_errors("r1")
    assert any(e.error_type == "auth_quota_exhausted"
               and "等待 Ctrl+Alt+K" in e.handling_result for e in errors)

    # 暂停态下普通「暂停」无效；Ctrl+Alt+K 生效，且等待期间不再截图/请求
    controller._set_state(STATE_QUOTA_PAUSED)
    controller.pause()
    assert controller.current_state() == STATE_QUOTA_PAUSED
    assert controller._is_paused() is False
    assert controller.trigger_skip_wait() is True
    assert controller._skip_wait_flag is True

    controller._skip_wait_flag = False
    sleep_calls = {"n": 0}

    async def fake_sleep(step):
        sleep_calls["n"] += 1
        if sleep_calls["n"] == 2:
            assert controller.current_state() == STATE_QUOTA_PAUSED
            assert controller.trigger_skip_wait() is True

    monkeypatch.setattr(ctrl_mod.asyncio, "sleep", fake_sleep)
    assert asyncio.run(controller._wait_for_reactivation(0)) is True

    assert sleep_calls["n"] >= 2
    assert calls == {"analyze": 1, "capture": 1}  # 暂停期间零截图/零请求
    assert controller.current_state() == STATE_WAITING
    assert controller._is_quota_paused() is False
    assert controller._skip_wait_flag is False


def test_quota_exhausted_on_force_answer_pauses(env, monkeypatch):
    """第 3 张强制出答案那次额度耗尽：同样暂停，且每次 analyze_once 都不传 charge_group。"""
    import asyncio

    import app.controller as ctrl_mod

    storage, controller, first, captured = env
    controller._incomplete_chain = {
        "paths": ["a.png", "b.png", "c.png"],
        "times": ["t1", "t2", "t3"],
        "rounds": [1, 2, 3],
        "base_number": 1,
    }
    seen: list[dict] = []

    async def fake_analyze_once(**kwargs):
        seen.append(kwargs)
        if kwargs.get("force_answer"):
            return _quota_result("token_quota_exhausted")
        return AIResult(True, {"recognition": {"is_complete": False}}, "raw")

    monkeypatch.setattr(ctrl_mod.ai_client, "analyze_once", fake_analyze_once)
    monkeypatch.setattr(ctrl_mod.screenshot, "capture_primary_png", lambda *a, **k: (True, "ok"))
    monkeypatch.setattr(ctrl_mod.screenshot, "read_png_base64", lambda p: "QUJD")

    asyncio.run(controller._process_round(0, "r1", 4, first, 0, 15.0, True, 15.0))

    assert [k.get("force_answer") for k in seen] == [False, True]
    assert all("charge_group" not in k for k in seen)
    assert controller._is_quota_paused() is True
    assert controller._incomplete_chain is None
    assert captured[-1].status == "quota_exhausted"
    assert any(e.error_type == "auth_quota_exhausted" for e in storage.get_errors("r1"))


def test_wait_for_reactivation_stops_on_generation_change(env, monkeypatch):
    """暂停期间用户停止/代次变化：返回 False，不再等待重新激活。"""
    import asyncio

    import app.controller as ctrl_mod

    _, controller, _, _ = env
    controller._set_quota_paused(True)
    controller._generation += 1
    assert asyncio.run(controller._wait_for_reactivation(0)) is False
    assert controller.current_state() == STATE_QUOTA_PAUSED
    assert controller._is_quota_paused() is True


def test_run_loop_resumes_with_three_second_wait_after_quota_pause(env, monkeypatch):
    """主循环：额度耗尽后停住；重新激活后继续下一轮，等待重置为 3 秒。"""
    import asyncio

    import app.controller as ctrl_mod

    _, controller, _, _ = env
    waits: list[float] = []
    processed = {"n": 0}

    async def fake_wait_interruptible(total, gen):
        waits.append(float(total))
        return True

    async def fake_process_round(gen, run_id, round_no, last_question, repeat_count,
                                 previous_wait, has_previous, wait_seconds):
        processed["n"] += 1
        if processed["n"] == 1:
            controller._set_quota_paused(True)  # 模拟本轮额度耗尽
        else:
            controller._stop_flag = True        # 第二轮后结束，便于断言
        return last_question, repeat_count, previous_wait, has_previous, wait_seconds

    async def fake_sleep(step):
        if controller.current_state() == STATE_QUOTA_PAUSED:
            controller.trigger_skip_wait()

    monkeypatch.setattr(controller, "_wait_interruptible", fake_wait_interruptible)
    monkeypatch.setattr(controller, "_process_round", fake_process_round)
    monkeypatch.setattr(ctrl_mod.asyncio, "sleep", fake_sleep)

    asyncio.run(controller._run_loop(0))

    assert processed["n"] == 2
    assert len(waits) == 2 and waits[1] == ctrl_mod.SKIP_WAIT_DELAY_SECONDS == 3.0
    assert controller.current_state() == STATE_STOPPED
    assert controller._is_quota_paused() is False


@pytest.mark.parametrize("raw_first_wait", [0.0, -1.0, 0.5, float("nan")])
def test_run_loop_floors_first_wait_to_one_second(env, monkeypatch, raw_first_wait):
    """C4：直接使用配置前以 max(1.0, ...) 兜底，避免 0/负值/NaN 形成忙循环。"""
    import asyncio

    _, controller, _, _ = env
    controller._config.first_wait_seconds = raw_first_wait
    waits: list[float] = []

    async def fake_wait_interruptible(total, gen):
        waits.append(float(total))
        return False  # 首轮即停，无需真实等待

    monkeypatch.setattr(controller, "_wait_interruptible", fake_wait_interruptible)
    asyncio.run(controller._run_loop(0))
    assert waits == [1.0]

