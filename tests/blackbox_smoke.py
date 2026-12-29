"""全黑盒冒烟：用标准 OpenAI/DeepSeek 包装体 mock 跑真实 Controller 闭环。

运行：.venv/Scripts/python.exe tests/blackbox_smoke.py
该文件不是 test_*.py，不会被 pytest 收集。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from app import ai_client, controller as ctrl_mod, screenshot, service_client
from app.config import AppConfig, encrypt_api_key
from app.models import AnswerView
from app.storage import Storage

REAL_SLEEP = asyncio.sleep


def _biz(content: str, answer: str, number_hint: str, duplicate: bool = False) -> dict:
    return {
        "recognition": {
            "content": content, "options": [], "screen_number": number_hint,
            "question_type": "choice", "recognition_status": "success",
        },
        "duplicate": {
            "is_duplicate": duplicate,
            "confidence": "high" if duplicate else "high",
            "reason": "与上一题相同" if duplicate else "与上一题不同",
        },
        "answer": {"answer": answer, "explanation": "黑盒解析"},
    }


def _wrapper(content: str) -> str:
    return json.dumps({
        "id": "chatcmpl-blackbox", "object": "chat.completion",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                     "finish_reason": "stop"}],
    }, ensure_ascii=False)


def run_case(name: str, responses: list, *, pause_test: bool = False) -> None:
    tmp = Path(tempfile.mkdtemp(prefix=f"bb-{name}-"))
    storage = Storage(db_path=tmp / "assistant.db", data_dir=tmp)
    app = QApplication.instance() or QApplication([])

    controller = ctrl_mod.Controller(storage)
    states: list[str] = []
    answers: list[AnswerView] = []
    waits: list[float] = []
    pause_marks: dict[str, int] = {"paused_at": -1, "resume_at": -1}
    paused_flag = {"done": False}

    answer_count = {"n": 0}
    expected_rounds = 3 if name == "闭环" else 2

    def on_answer(view: AnswerView) -> None:
        answers.append(view)
        answer_count["n"] += 1
        if answer_count["n"] >= expected_rounds:
            QTimer.singleShot(0, controller.stop)

    controller.stateChanged.connect(states.append)
    controller.answerReady.connect(on_answer)

    def on_state(state: str) -> None:
        if pause_test and state == "PROCESSING" and not paused_flag["done"]:
            paused_flag["done"] = True
            controller.pause()
            def do_resume() -> None:
                pause_marks["resume_at"] = len(states)
                controller.resume()
            QTimer.singleShot(200, do_resume)
    controller.stateChanged.connect(on_state)

    counter = {"i": 0, "retries": 0}

    class FakeResponse:
        status_code = 200

        def __init__(self, text: str):
            self.text = text

        def json(self):
            return json.loads(self.text)

        def raise_for_status(self) -> None:
            return None

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            await REAL_SLEEP(0.01)  # 给主线程事件循环留出处理暂停的时间
            i = counter["i"]
            counter["i"] += 1
            # 识别「JSON 格式打回重试」请求：它与首请求同属一个截图轮次，不应计入轮次数。
            body = kwargs.get("json") or {}
            messages = body.get("messages") or []
            user_text = ""
            if len(messages) > 1:
                content = messages[1].get("content")
                if isinstance(content, list) and content and content[0].get("type") == "text":
                    user_text = content[0].get("text") or ""
            if "JSON 格式打回重试" in user_text:
                counter["retries"] += 1
            item = responses[min(i, len(responses) - 1)]
            content = json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else item
            # 服务模式：service_client 只取响应体的 raw 字段交回 ai_client 解析，
            # raw 是上游 OpenAI 风格响应原文；再包一层 {"ok":true,"raw":...} 才是服务响应体。
            return FakeResponse(json.dumps(
                {"ok": True, "raw": _wrapper(content)}, ensure_ascii=False
            ))

    original_client = ai_client.httpx.AsyncClient
    original_service_client = service_client.httpx.AsyncClient
    original_capture = screenshot.capture_primary_png
    original_read = screenshot.read_png_base64
    original_wait = ctrl_mod.compute_wait

    fake_client_factory = lambda *a, **k: FakeClient()
    ai_client.httpx.AsyncClient = fake_client_factory
    # 强制服务模式实际走 service_client 的传输层，fake 必须同时挂到这里。
    service_client.httpx.AsyncClient = fake_client_factory
    screenshot.capture_primary_png = lambda path, region=None: (True, "")
    screenshot.read_png_base64 = lambda path: "QUJD"

    def tracked_wait(*args, **kwargs):
        result = original_wait(*args, **kwargs)
        waits.append(result)
        return result
    ctrl_mod.compute_wait = tracked_wait

    async def fast_sleep(seconds):
        await REAL_SLEEP(0)  # 等待秒数压缩为一次事件循环让出
    ctrl_mod.asyncio.sleep = fast_sleep

    try:
        cfg = AppConfig(
            first_wait_seconds=5.0, system_prompt="黑盒提示词", max_screenshots_per_run=20,
            license_key_encrypted=encrypt_api_key("blackbox-test-key"),
        )
        # 第二参数仅为 start_run 签名兼容而保留；强制服务模式下 controller 忽略它，
        # 实际授权密钥从 cfg.license_key_encrypted 解密（controller.py:85）。
        controller.start_run(cfg, "blackbox-test-key")
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(app.quit)
        timer.start(8000)
        controller.runFinished.connect(lambda _: app.quit())
        app.exec()

        if pause_test:
            pause_marks["paused_at"] = states.index("PAUSED") if "PAUSED" in states else -1

        questions = storage.get_questions(controller._run_id)
        shots = storage.get_screenshots(controller._run_id)
        errors = storage.get_errors(controller._run_id)
        print(f"[{name}] 题目数={len(questions)} 题号={[q.number for q in questions]} "
              f"答案={[q.answer for q in questions]}")
        print(f"[{name}] 截图数={len(shots)} 轮次={[s.round for s in shots]} "
              f"错误数={len(errors)}")
        print(f"[{name}] 状态序列={states}")
        print(f"[{name}] 等待序列={[round(w, 2) for w in waits]}")

        if name == "闭环":
            assert [q.number for q in questions] == [1, 2], "题号序列应为 001,002"
            assert len(shots) == 3, "三轮应有三条截图记录"
            assert len(errors) == 0, "正常闭环不应有错误"
            assert len(answers) == 3
            assert answers[1].is_duplicate and answers[1].answer == answers[0].answer, \
                "重复轮必须复用上一题答案"
            assert answers[2].answer == "答案B", "新题 002 应使用自己的答案"
        elif name == "异常与暂停":
            assert waits and min(waits) >= 5.0, "异常轮等待不得小于 5 秒"
            assert errors and all("RAW_MARKER_ZZZ" in (e.raw_response or "") for e in errors), \
                "原始响应必须落库"
            # 坏 JSON 轮次会发 2 次 HTTP（首请求 + 打回重试），但只截一次图；
            # 用「总请求数 - 重试请求数」还原实际截图轮次，缺截图仍会如实暴露。
            rounds = counter["i"] - counter["retries"]
            assert len(shots) == rounds, "每个实际截图轮次都应有截图记录"
            paused_at = pause_marks["paused_at"]
            resume_at = pause_marks["resume_at"]
            assert paused_at >= 0 and resume_at > paused_at
            assert "WAITING" not in states[paused_at:resume_at], \
                "暂停后、resume 前不得被 WAITING 覆盖"
    finally:
        ai_client.httpx.AsyncClient = original_client
        service_client.httpx.AsyncClient = original_service_client
        screenshot.capture_primary_png = original_capture
        screenshot.read_png_base64 = original_read
        ctrl_mod.compute_wait = original_wait
        ctrl_mod.asyncio.sleep = REAL_SLEEP


def check_xss() -> None:
    """验证 Markdown 链接的 javascript: 协议被过滤。"""
    from app.ui.answer_window import AnswerWindow

    tmp = Path(tempfile.mkdtemp(prefix="bb-xss-"))
    storage = Storage(db_path=tmp / "assistant.db", data_dir=tmp)
    app = QApplication.instance() or QApplication([])
    window = AnswerWindow(storage)
    window.show_answer(AnswerView(
        number=1, question_type="choice",
        answer="[click](javascript:window.__xss=2)  ![img](javascript:alert(1))",
        explanation="普通链接 [ok](https://example.com)",
        status="success", screenshot_time="t", ai_complete_time="t",
    ))
    captured: dict[str, str] = {}

    def read_html() -> None:
        window.web_view.page().toHtml(lambda text: captured.setdefault("html", text))

    def finish() -> None:
        html = captured.get("html", "")
        has_js_href = 'href="javascript:' in html or 'src="javascript:' in html
        blocked = "blocked-link" in html or "blocked-image" in html or 'data-blocked="1"' in html
        print(f"[XSS] javascript: 协议链接被过滤={not has_js_href} 拦截标记存在={blocked}")
        assert not has_js_href, "javascript: 链接必须被过滤"
        app.quit()

    QTimer.singleShot(1500, read_html)
    QTimer.singleShot(2000, finish)
    app.exec()


if __name__ == "__main__":
    run_case("闭环", [
        _biz("题目1", "答案A", "1"),
        _biz("题目1", "忽略此答案", "1", duplicate=True),
        _biz("题目2", "答案B", "2"),
    ])
    run_case("异常与暂停", [
        "RAW_MARKER_ZZZ 非法 JSON",
        "RAW_MARKER_ZZZ 非法 JSON",
    ], pause_test=True)
    check_xss()
    print("BLACKBOX_SMOKE_OK")
