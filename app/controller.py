"""任务控制状态机：单 QThread 串行循环。

状态：IDLE / WAITING / PROCESSING / PAUSED / QUOTA_PAUSED / STOPPING / STOPPED
关键约束：
- 额度耗尽进入 QUOTA_PAUSED：不再截图/请求，只能由 Ctrl+Alt+K 重新激活（不清 run/题号/上下文/衰减）；
- 暂停冻结剩余等待时间（U-02），继续时从剩余倒计时恢复，不重建 run/不重置编号/上下文/衰减；
- 停止置取消标志并递增 generation token，取消 httpx 请求，迟到响应因 token 不匹配直接丢弃（U-03）；
- 每次循环先完成保存与 UI 更新，再进入等待（BR-03 串行执行）；
- 倒计时使用 100ms 分段可中断 sleep；
- 判重只与上一道主记录比较；高置信重复复用答案，不创建主记录；低置信按新题并标记 pending（U-01）。
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from datetime import datetime
from typing import Any

from PySide6.QtCore import QThread, Signal

from . import ai_client, screenshot, service_client
from .config import AppConfig, decrypt_api_key
from .logging_conf import bind_trace, get_logger, new_trace_id, reset_trace
from .models import AnswerView, ErrorRecord, Question, Run, Screenshot
from .scheduler import BASE_WAIT, INCOMPLETE_RETRY_WAIT, compute_wait
from .storage import Storage, now_text

STATE_IDLE = "IDLE"
STATE_WAITING = "WAITING"
STATE_PROCESSING = "PROCESSING"
STATE_PAUSED = "PAUSED"
STATE_QUOTA_PAUSED = "QUOTA_PAUSED"  # 额度耗尽后的自动流程暂停，等待 Ctrl+Alt+K 重新激活
STATE_STOPPING = "STOPPING"
STATE_STOPPED = "STOPPED"

# 截图模式：自动（默认，倒计时到点截图）/ 手动（仅 Ctrl+Alt+K 触发，按键后仍等 3 秒）
MODE_AUTO = "auto"
MODE_MANUAL = "manual"

_TICK = 0.1  # 倒计时分段粒度（秒）
SKIP_WAIT_DELAY_SECONDS = 3.0  # 全局热键 Ctrl+Alt+K 跳过后固定等待秒数
MAX_RAW_CHARS = 100000  # 原始 AI 响应落库上限，防止异常巨大响应撑爆数据库
QUOTA_PAUSED_TIP = (
    "授权额度已用尽，自动流程已暂停。请到服务端管理页续期/更换密钥后，"
    "按 Ctrl+Alt+K 恢复。"
)


def _parse_is_complete(value: Any) -> bool:
    """题目完整性缺省按 True；只认 Python bool False 或字符串 'false'（忽略大小写）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() == "false":
        return False
    return True


class Controller(QThread):
    """后台工作线程。所有控制方法可由 GUI 线程安全调用。"""

    stateChanged = Signal(str)
    statusUpdated = Signal(dict)
    answerReady = Signal(object)     # AnswerView
    errorOccurred = Signal(str)
    runFinished = Signal(str)

    def __init__(self, storage: Storage, parent=None):
        super().__init__(parent)
        self.storage = storage
        self._lock = threading.RLock()
        self._state = STATE_IDLE
        self._stop_flag = False
        self._pause_flag = False
        self._skip_wait_flag = False  # 全局热键触发的跳过标志，由 _lock 保护
        self._quota_paused = False  # 额度耗尽暂停标志，由 _lock 保护
        self._capture_mode = MODE_AUTO  # 截图模式，由 _lock 保护
        self._reset_wait_flag = False  # 模式切换后等待恢复初始值，由 _lock 保护
        self._generation = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._current_task: asyncio.Task | None = None
        self._config: AppConfig = AppConfig()
        self._api_key = ""
        self._run_id = ""
        # 题目不完整重试链；仅由 controller 线程访问
        self._incomplete_chain: dict | None = None

    # ---------- 线程安全控制接口 ----------
    def start_run(self, config: AppConfig, api_key: str) -> None:
        """新建运行任务：题号归 001、清空判重上下文、重置衰减、读取最新配置。"""
        if self.isRunning():
            return
        self._config = config
        # 强制服务模式：始终使用服务端派发的授权密钥（DPAPI 解密），不再直连 DeepSeek。
        # api_key 参数仅为签名兼容而保留，运行时忽略；self._api_key 仅内存持有，绝不打印或落日志。
        self._api_key = decrypt_api_key(config.license_key_encrypted)
        self._incomplete_chain = None  # 新一轮任务清空上一轮的重试链
        with self._lock:
            # 新一轮任务读取配置中的截图模式；非法配置一律回落自动，不继承上一轮模式
            mode = str(getattr(config, "capture_mode", MODE_AUTO))
            self._capture_mode = mode if mode in (MODE_AUTO, MODE_MANUAL) else MODE_AUTO
            self._generation += 1
            self._stop_flag = False
            self._pause_flag = False
            self._skip_wait_flag = False  # 新一轮任务干净开始，不继承上一轮的跳过
            self._quota_paused = False  # 新一轮任务不继承上一轮的额度耗尽暂停
            self._reset_wait_flag = False  # 新一轮任务干净开始，不继承上一轮的模式切换重置
            gen = self._generation
        run = Run(
            run_id=f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}",
            start_time=now_text(),
            status="running",
        )
        self._run_id = run.run_id
        try:
            self.storage.create_run(run)
        except Exception as exc:
            self.errorOccurred.emit(f"创建运行任务失败：{type(exc).__name__}")
            return
        self._set_state(STATE_WAITING)
        self.start()

    def _analyze_transport(self) -> ai_client.Transport:
        """强制服务模式：始终返回服务传输，绝不回退到直连 DeepSeek。"""
        url = (self._config.service_url or "").strip() or service_client.DEFAULT_SERVICE_URL
        return service_client.make_service_transport(url, self._api_key)

    def pause(self) -> None:
        with self._lock:
            # 额度耗尽暂停态只能由 Ctrl+Alt+K 重新激活；此处不能被普通「暂停」
            # 覆盖成 PAUSED，否则 _wait_for_reactivation 会与 UI 状态脱节形成死局。
            if self._state in (STATE_IDLE, STATE_STOPPED, STATE_STOPPING, STATE_QUOTA_PAUSED):
                return
            self._pause_flag = True
        self._set_state(STATE_PAUSED)

    def resume(self) -> None:
        with self._lock:
            self._pause_flag = False
            state = STATE_PROCESSING if self._current_task is not None else STATE_WAITING
        self._set_state(state)

    def trigger_skip_wait(self) -> bool:
        """全局热键 Ctrl+Alt+K：三态置位跳过标志，返回是否真正置位。

        - WAITING：跳过当前等待，下一轮 _wait_interruptible 把等待重置为 3 秒；
        - PROCESSING：预约一次「快速下一张」——只置位、不打断在途请求；_process_round
          不消费该标志，故自然保留到本轮返回后的下一轮 WAITING 才被消费（等 3 秒）；
        - QUOTA_PAUSED：重新激活自动流程，由 _wait_for_reactivation 消费标志。

        由 GUI 线程（nativeEventFilter）调用，与 controller 线程的
        _wait_interruptible / _wait_for_reactivation 通过 _lock 同步；
        其它状态仍返回 False。PROCESSING 期间连按多次仍只有一个布尔标志，只生效一次。
        """
        with self._lock:
            if self._state not in (STATE_WAITING, STATE_PROCESSING, STATE_QUOTA_PAUSED):
                return False
            self._skip_wait_flag = True
            return True

    def stop(self) -> None:
        """请求停止：递增 token、取消请求、中断等待；迟到响应将被丢弃。"""
        with self._lock:
            if self._state in (STATE_IDLE, STATE_STOPPED):
                return
            self._stop_flag = True
            self._generation += 1  # token 递增，使所有在途响应失效
            loop, task = self._loop, self._current_task
        self._set_state(STATE_STOPPING)
        if loop is not None and task is not None and not task.done():
            try:
                loop.call_soon_threadsafe(self._cancel_task, task)
            except RuntimeError:
                pass  # loop 已关闭

    @staticmethod
    def _cancel_task(task: asyncio.Task) -> None:
        if not task.done():
            task.cancel()

    def current_state(self) -> str:
        with self._lock:
            return self._state

    def current_capture_mode(self) -> str:
        """返回当前截图模式（auto / manual），可由 GUI 线程安全调用。"""
        with self._lock:
            return self._capture_mode

    def set_capture_mode(self, mode: str) -> bool:
        """切换截图模式；非法值返回 False 且不改变任何状态。

        合法切换一律置位 _reset_wait_flag：下一 tick 的 _wait_interruptible
        会把等待恢复为 config.first_wait_seconds（与快捷键的 3 秒重置区分）。
        """
        if mode not in (MODE_AUTO, MODE_MANUAL):
            return False
        with self._lock:
            self._capture_mode = mode
            self._reset_wait_flag = True
        return True

    def toggle_capture_mode(self) -> str:
        """auto <-> manual 切换，复用 set_capture_mode，返回切换后的模式。"""
        with self._lock:
            current = self._capture_mode
        target = MODE_MANUAL if current == MODE_AUTO else MODE_AUTO
        self.set_capture_mode(target)
        return target

    def _set_state(self, state: str) -> None:
        with self._lock:
            self._state = state
        self.stateChanged.emit(state)

    def _stopped(self, gen: int) -> bool:
        with self._lock:
            return self._stop_flag or gen != self._generation

    def _is_paused(self) -> bool:
        with self._lock:
            return self._pause_flag

    def _is_quota_paused(self) -> bool:
        with self._lock:
            return self._quota_paused

    def _set_quota_paused(self, value: bool) -> None:
        with self._lock:
            self._quota_paused = value

    def _consume_skip_wait(self) -> bool:
        """原子读取并清除跳过标志，保证一次触发只被消费一次。"""
        with self._lock:
            if not self._skip_wait_flag:
                return False
            self._skip_wait_flag = False
            return True

    def _consume_reset_wait(self) -> bool:
        """原子读取并清除模式切换重置标志，保证一次切换只重置一次等待。"""
        with self._lock:
            if not self._reset_wait_flag:
                return False
            self._reset_wait_flag = False
            return True

    # ---------- 线程主循环 ----------
    def run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        with self._lock:
            self._loop = loop
            gen = self._generation
        try:
            loop.run_until_complete(self._run_loop(gen))
        except asyncio.CancelledError:
            get_logger().warn("controller", "Controller.run", "任务线程被取消",
                              module="controller", status="fail", span_id="thread")
        except Exception as exc:
            # 不输出任何 API Key 相关内容
            get_logger().exception("controller", "Controller.run", "任务线程异常",
                                   exc=exc, module="controller", status="fail", span_id="thread")
            self.errorOccurred.emit(f"任务线程异常：{type(exc).__name__}")
        finally:
            with self._lock:
                self._loop = None
                self._current_task = None
            try:
                loop.close()
            except Exception:
                pass

    async def _run_loop(self, gen: int) -> None:
        run_id = self._run_id
        trace_token = bind_trace(new_trace_id())
        log = get_logger()
        log.info("controller", "Controller._run_loop", "任务循环启动",
                 module="controller", status="start", biz_id=run_id,
                 extra={"generation": gen, "model": self._config.model})
        # C4 兜底：即使直接构造的配置含 0/负值/NaN，首次等待也至少 1.0 秒
        first_wait = max(1.0, float(self._config.first_wait_seconds))
        max_screenshots = max(1, int(self._config.max_screenshots_per_run or 500))

        round_no = 0
        last_question: Question | None = None
        repeat_count = 0
        previous_wait = 0.0
        has_previous = False
        wait_seconds = compute_wait("unknown", 0, 0.0, False, first_wait, is_first=True)
        stopped_by_user = False

        try:
            while not self._stopped(gen):
                # 暂停期间保持 PAUSED，绝不能用 WAITING 覆盖，
                # 否则 GUI 的「继续」按钮会变为不可用（D3）。
                if not self._is_paused():
                    self._set_state(STATE_WAITING)
                if not await self._wait_interruptible(wait_seconds, gen):
                    stopped_by_user = True
                    break

                # 暂停时冻结在等待结束处，不启动下一轮截图
                while self._is_paused() and not self._stopped(gen):
                    await asyncio.sleep(_TICK)
                if self._stopped(gen):
                    stopped_by_user = True
                    break

                round_no += 1
                get_logger().info("controller", "Controller._run_loop", "开始新一轮处理",
                                  module="controller", status="start", biz_id=run_id,
                                  span_id=f"round-{round_no}", extra={"round": round_no})
                if round_no > max_screenshots:
                    self._record_error(
                        run_id, round_no, 0, "max_screenshots_reached",
                        f"已达到单任务截图上限 {max_screenshots}，自动停止",
                        "停止任务",
                    )
                    self.errorOccurred.emit(f"已达到单任务截图上限 {max_screenshots}，任务结束")
                    break

                self._set_state(STATE_PROCESSING)
                context = await self._process_round(
                    gen, run_id, round_no, last_question, repeat_count,
                    previous_wait, has_previous, wait_seconds,
                )
                if context is None:  # 停止/取消：迟到响应与未完成数据一律丢弃
                    stopped_by_user = True
                    break
                (last_question, repeat_count, previous_wait,
                 has_previous, wait_seconds) = context
                self._refresh_stats(run_id, round_no)

                # 额度耗尽：停在本等待，绝不再截图/请求；Ctrl+Alt+K 才恢复。
                if self._is_quota_paused():
                    if not await self._wait_for_reactivation(gen):
                        stopped_by_user = True
                        break
                    # 重新激活不清 run/题号/上下文/衰减，只把下一轮等待设为 3 秒
                    wait_seconds = SKIP_WAIT_DELAY_SECONDS
                    continue
        finally:
            final_status = "stopped" if stopped_by_user or self._stopped(gen) else "completed"
            self.storage.finish_run(run_id, status=final_status)
            log.info("controller", "Controller._run_loop", "任务循环结束",
                     module="controller", status=final_status, biz_id=run_id,
                     extra={"rounds": round_no, "stopped_by_user": stopped_by_user})
            self._set_state(STATE_STOPPED)
            self.runFinished.emit(run_id)
            reset_trace(trace_token)

    async def _wait_interruptible(self, total: float, gen: int) -> bool:
        """可中断倒计时：暂停时剩余时间冻结，继续时从剩余恢复。

        每 tick 开头依次处理两类一次性标志（原子消费）：
        1. 模式切换：剩余时间与进度总量恢复为 config.first_wait_seconds；
        2. 全局热键 Ctrl+Alt+K：剩余时间与进度总量重置为
           SKIP_WAIT_DELAY_SECONDS(3 秒)，优先级更高。
        手动模式下挂起等待：绝不递减 remaining、绝不因 total<=0 自动返回 True，
        只有热键把 armed 置位后才走 3 秒倒计时；自动模式行为与原来完全一致。
        """
        remaining = max(0.0, float(total))
        armed = False          # 已被 Ctrl+Alt+K 唤醒，进入 3 秒倒计时
        manual_wait_emitted = False  # {"manual_wait": True} 只在首次挂起发一次
        while True:
            if self._stopped(gen):
                return False
            # 顺序：先 reset_wait，再 skip_wait（skip 命中仍重置为 3 秒，优先级更高）
            if self._consume_reset_wait():
                remaining = float(self._config.first_wait_seconds)
                total = remaining
            if self._consume_skip_wait():
                remaining = SKIP_WAIT_DELAY_SECONDS
                total = SKIP_WAIT_DELAY_SECONDS
                armed = True
            # 手动模式挂起：所有截图（含 15 秒重抓、额度恢复后）都必须等按键
            if self.current_capture_mode() == MODE_MANUAL and not armed:
                if not manual_wait_emitted:
                    self.statusUpdated.emit({"manual_wait": True})
                    manual_wait_emitted = True
                await asyncio.sleep(_TICK)
                continue
            # 自动模式或 armed=True：原有可中断倒计时逻辑
            if remaining <= 1e-6:
                return not self._stopped(gen)
            if self._is_paused():
                await asyncio.sleep(_TICK)
                continue
            step = min(_TICK, remaining)
            await asyncio.sleep(step)
            remaining -= step
            self.statusUpdated.emit({"countdown": round(remaining, 1), "total": float(total)})

    async def _wait_for_reactivation(self, gen: int) -> bool:
        """额度耗尽暂停：每 _TICK 检查停止/代次变化或 Ctrl+Alt+K 重新激活。

        返回 True 表示已重新激活（调用方继续下一轮，等待 3 秒）；
        返回 False 表示用户停止/代次变化，调用方结束循环。
        """
        self._set_state(STATE_QUOTA_PAUSED)
        get_logger().info("controller", "Controller._wait_for_reactivation",
                          "额度耗尽，自动流程已暂停，等待 Ctrl+Alt+K 重新激活",
                          module="controller", status="fail", span_id="quota-paused")
        while not self._stopped(gen):
            if self._consume_skip_wait():
                self._set_quota_paused(False)
                self._set_state(STATE_WAITING)
                get_logger().info("controller", "Controller._wait_for_reactivation",
                                  "Ctrl+Alt+K 重新激活自动流程，3 秒后恢复截图",
                                  module="controller", status="success", span_id="quota-reactivate")
                return True
            await asyncio.sleep(_TICK)
        return False

    # ---------- 单轮处理 ----------
    async def _process_round(
        self, gen: int, run_id: str, round_no: int,
        last_question: Question | None, repeat_count: int,
        previous_wait: float, has_previous: bool, wait_seconds: float,
    ) -> tuple[Question | None, int, float, bool, float] | None:
        # 1) 截图
        shot_time = now_text()
        shot_path = self.storage.screenshot_path(run_id, round_no)
        ok, reason = screenshot.capture_primary_png(shot_path, self._config.capture_region)
        if not ok:
            self._record_error(run_id, round_no, self._number_of(last_question),
                               "screenshot_failed", reason, "按未知题型调度，继续下一轮")
            self._insert_snapshot(
                run_id, round_no, shot_time, "", self._number_of(last_question),
                0, {}, "failed", "failed",
            )
            self.errorOccurred.emit(f"第 {round_no} 轮截图失败：{reason}")
            self._emit_view(AnswerView(
                number=self._number_of(last_question), question_type="unknown",
                answer="", explanation="", status="failed",
                screenshot_time=shot_time, ai_complete_time=now_text(),
            ))
            # 重试链中截图失败：不清空已累计截图，等待固定 15 秒后重抓
            nxt = (INCOMPLETE_RETRY_WAIT if self._incomplete_chain is not None
                   else compute_wait("unknown", 0, wait_seconds, has_previous,
                                     self._config.first_wait_seconds))
            return last_question, repeat_count, wait_seconds, has_previous, nxt

        # 2) 构造上一题上下文（唯一判重基准，BR-02）
        previous_context = self._previous_context(last_question)
        image_b64 = screenshot.read_png_base64(shot_path)
        if not image_b64:
            self._record_error(run_id, round_no, self._number_of(last_question),
                               "empty_image", "截图文件为空，未发起 AI 请求",
                               "按未知题型调度，继续下一轮")
            # 每轮都必须有一条采集记录（SRS 12.3）：文件为空时留空路径并明确标注失败
            self._insert_snapshot(
                run_id, round_no, shot_time, "", self._number_of(last_question),
                0, {}, "failed", "failed",
            )
            self.errorOccurred.emit(f"第 {round_no} 轮截图为空，未发起 AI 请求")
            self._emit_view(AnswerView(
                number=self._number_of(last_question), question_type="unknown",
                answer="", explanation="", status="failed",
                screenshot_time=shot_time, ai_complete_time=now_text(),
            ))
            nxt = (INCOMPLETE_RETRY_WAIT if self._incomplete_chain is not None
                   else compute_wait("unknown", 0, wait_seconds, has_previous,
                                     self._config.first_wait_seconds))
            return last_question, repeat_count, wait_seconds, has_previous, nxt

        # 重试链累计本轮有效截图（空图轮不入链，不占用「最多 3 张」额度；
        # 第一次判不完整时 chain 尚不存在，在判定处补录）
        if self._incomplete_chain is not None:
            self._incomplete_chain["paths"].append(str(shot_path))
            self._incomplete_chain["times"].append(shot_time)
            self._incomplete_chain["rounds"].append(round_no)

        # 重试链中的历史截图（本轮之前，按采集时间从早到晚）
        chain = self._incomplete_chain
        extra_images: list[str] = []
        if chain is not None:
            # 过滤读取为空的历史截图：既不进入 extra_images 形成非法 data URL，
            # 也从链中剔除以免占用累计张数（times/rounds 同步剔除）
            valid_history: list[int] = []
            for idx, p in enumerate(chain["paths"][:-1]):
                b64 = screenshot.read_png_base64(p)
                if b64:
                    extra_images.append(b64)
                    valid_history.append(idx)
            if len(valid_history) < len(chain["paths"]) - 1:
                kept = valid_history + [len(chain["paths"]) - 1]
                chain["paths"] = [chain["paths"][i] for i in kept]
                chain["times"] = [chain["times"][i] for i in kept]
                chain["rounds"] = [chain["rounds"][i] for i in kept]

        # 3) 一次综合 AI 调用
        task = asyncio.create_task(ai_client.analyze_once(
            base_url=self._config.api_base_url,
            api_key=self._api_key,
            model=self._config.model,
            system_prompt=self._config.system_prompt,
            previous_context=previous_context,
            image_b64=image_b64,
            extra_images=extra_images,
            force_answer=False,
            timeout=float(self._config.timeout or 60),
            transport=self._analyze_transport(),
        ))
        with self._lock:
            self._current_task = task
        try:
            ai_result = await task
        except asyncio.CancelledError:
            return None  # 停止导致取消，不补写任何数据
        finally:
            with self._lock:
                self._current_task = None

        # 迟到响应：generation 不匹配（停止或新一轮）直接丢弃
        if self._stopped(gen):
            return None

        # 额度耗尽：结构化 reason 命中后立即暂停，不再重试/不再发 force_answer
        if service_client.is_quota_exhausted(ai_result):
            return self._handle_quota_exhausted(
                gen, run_id, round_no, shot_time, shot_path, ai_complete=now_text(),
                last_question=last_question, repeat_count=repeat_count,
                previous_wait=previous_wait, has_previous=has_previous,
                wait_seconds=wait_seconds, ai_result=ai_result,
            )

        ai_complete = now_text()
        # 重试链中 AI 失败且已累计满 3 张：不再等 15 秒，直接走本轮末尾的
        # force_answer 兜底（同样 3 张图 + 强制出答案指令），避免丢弃已判完整的答案。
        force_after_failure = False
        if not ai_result.ok:
            if self._incomplete_chain is None:
                return self._handle_ai_failure(
                    gen, run_id, round_no, shot_time, shot_path, ai_complete,
                    last_question, previous_wait, has_previous, wait_seconds, ai_result,
                )
            # 重试链中的 AI 失败：如实记为 AI 失败，不再误报"题目不完整"；
            # error_type 保持 ai_*，题号基准与链均不变。
            base = self._incomplete_chain["base_number"]
            n = len(self._incomplete_chain["paths"])
            handling = (
                f"AI 失败后重试，15 秒后重新截图，累计第 {n}/3 张"
                if n < 3 else f"AI 失败后直接强制出答案，累计第 {n}/3 张"
            )
            self._record_error(
                run_id, round_no, base, f"ai_{ai_result.error_type or 'failed'}",
                ai_result.error_detail or "AI 调用失败（原始响应已保留在 raw_response）",
                handling,
                raw_response=ai_result.raw,
            )
            if n < 3:
                self._insert_snapshot(
                    run_id, round_no, shot_time, str(shot_path), base,
                    0, {}, "failed", "failed",
                )
                self._emit_view(AnswerView(
                    number=base, question_type="unknown", answer="",
                    explanation=f"AI 识别/解析失败，15 秒后重新截图（第 {n}/3 张）",
                    status="failed", screenshot_time=shot_time,
                    ai_complete_time=ai_complete, incomplete_retry=n,
                ))
                return last_question, repeat_count, wait_seconds, has_previous, INCOMPLETE_RETRY_WAIT
            # n >= 3：跳过 15 秒重试，继续往下走 force_answer 兜底
            force_after_failure = True

        if not force_after_failure:
            # 题目相同区分：is_complete=false 优先进入重试链，完全不走判重/新建分支
            data = ai_result.data or {}
            rec = data.get("recognition") if isinstance(data.get("recognition"), dict) else {}
            if _parse_is_complete(rec.get("is_complete", True)):
                self._incomplete_chain = None
                return self._handle_ai_success(
                    gen, run_id, round_no, shot_time, shot_path, ai_complete,
                    last_question, repeat_count, previous_wait, has_previous,
                    wait_seconds, ai_result,
                )

            # 题目不完整：无条件重试，忽略判重结果，不建题号、不新建主记录
            chain = self._incomplete_chain
            if chain is None:
                chain = {
                    "paths": [str(shot_path)],
                    "times": [shot_time],
                    "rounds": [round_no],
                    "base_number": self._number_of(last_question) + 1,
                }
                self._incomplete_chain = chain

            n = len(chain["paths"])
            if n < 3:
                return self._handle_incomplete(
                    gen, run_id, round_no, shot_time, shot_path, ai_complete,
                    last_question, wait_seconds, has_previous, chain["base_number"], n,
                )

        # 第 3 张仍不完整 / 第 3 张解析失败：额外再发一次 AI（同样 3 张图 + 强制出答案指令）
        task2 = asyncio.create_task(ai_client.analyze_once(
            base_url=self._config.api_base_url,
            api_key=self._api_key,
            model=self._config.model,
            system_prompt=self._config.system_prompt,
            previous_context=previous_context,
            image_b64=image_b64,
            extra_images=extra_images,
            force_answer=True,
            timeout=float(self._config.timeout or 60),
            transport=self._analyze_transport(),
        ))
        with self._lock:
            self._current_task = task2
        try:
            forced_result = await task2
        except asyncio.CancelledError:
            return None  # 停止导致取消，不补写任何数据
        finally:
            with self._lock:
                self._current_task = None
            self._incomplete_chain = None  # 无论成功失败都清链

        if self._stopped(gen):
            return None

        # 强制出答案那次同样可能是额度耗尽：立即暂停，不再走失败/建题分支
        if service_client.is_quota_exhausted(forced_result):
            return self._handle_quota_exhausted(
                gen, run_id, round_no, shot_time, shot_path, ai_complete=now_text(),
                last_question=last_question, repeat_count=repeat_count,
                previous_wait=previous_wait, has_previous=has_previous,
                wait_seconds=wait_seconds, ai_result=forced_result,
            )

        forced_complete = now_text()
        if not forced_result.ok:
            return self._handle_ai_failure(
                gen, run_id, round_no, shot_time, shot_path, forced_complete,
                last_question, previous_wait, has_previous, wait_seconds, forced_result,
            )

        # 强制按完整题处理：recognition_status 成功、is_complete true，再走正常建题路径
        forced_data = forced_result.data or {}
        forced_rec = forced_data.get("recognition")
        if not isinstance(forced_rec, dict):
            forced_rec = {}
        forced_rec["is_complete"] = True
        forced_rec["recognition_status"] = "success"
        forced_data["recognition"] = forced_rec
        forced_ai = ai_client.AIResult(True, forced_data, forced_result.raw)
        return self._handle_ai_success(
            gen, run_id, round_no, shot_time, shot_path, forced_complete,
            last_question, repeat_count, previous_wait, has_previous,
            wait_seconds, forced_ai,
        )

    # ---------- 结果分支 ----------
    def _handle_quota_exhausted(
        self, gen: int, run_id: str, round_no: int, shot_time: str, shot_path,
        *, ai_complete: str, last_question: Question | None, repeat_count: int,
        previous_wait: float, has_previous: bool, wait_seconds: float,
        ai_result: ai_client.AIResult,
    ) -> tuple[Question | None, int, float, bool, float] | None:
        """额度耗尽：明确提示 + 落错误记录 + 清理重试链 + 置暂停标志。

        不建题、不判重、不写题目快照；题号/上下文/衰减全部原样返回，
        由 _run_loop 进入 _wait_for_reactivation 等待 Ctrl+Alt+K。
        """
        if self._stopped(gen):
            return None
        number = self._number_of(last_question)
        self._record_error(
            run_id, round_no, number, "auth_quota_exhausted",
            ai_result.error_detail or "服务端返回授权额度已用尽",
            "已暂停自动流程，等待 Ctrl+Alt+K 重新激活",
            raw_response=ai_result.raw,
        )
        self._incomplete_chain = None  # 额度耗尽不再重试
        self._set_quota_paused(True)
        self._emit_view(AnswerView(
            number=number, question_type="unknown", answer="",
            explanation=QUOTA_PAUSED_TIP, status="quota_exhausted",
            screenshot_time=shot_time, ai_complete_time=ai_complete,
        ))
        get_logger().error("controller", "Controller._handle_quota_exhausted",
                           "授权额度已用尽，自动流程暂停",
                           module="controller", status="fail", span_id="quota-exhausted",
                           extra={"auth_reason": ai_result.auth_reason})
        return last_question, repeat_count, previous_wait, has_previous, wait_seconds

    def _handle_incomplete(
        self, gen: int, run_id: str, round_no: int, shot_time: str, shot_path,
        ai_complete: str, last_question: Question | None, wait_seconds: float,
        has_previous: bool, base_number: int, n: int,
    ) -> tuple[Question | None, int, float, bool, float] | None:
        """题目不完整：不建题、不判重复用，仅落采集/错误记录并等待 15 秒重抓。"""
        if self._stopped(gen):
            return None
        tip = f"题目不完整，15 秒后重新截图（第 {n}/3 张）"
        handling = f"15 秒后重新截图，累计第 {n}/3 张"
        self._insert_snapshot(
            run_id, round_no, shot_time, str(shot_path), base_number,
            0, {}, "success", "incomplete",
        )
        self._record_error(
            run_id, round_no, base_number, "question_incomplete",
            f"题目不完整，累计第 {n}/3 张", handling,
        )
        self._emit_view(AnswerView(
            number=base_number, question_type="unknown", answer="",
            explanation=tip, status="incomplete",
            screenshot_time=shot_time, ai_complete_time=ai_complete,
            incomplete_retry=n,
        ))
        return last_question, 0, wait_seconds, has_previous, INCOMPLETE_RETRY_WAIT

    def _handle_ai_failure(
        self, gen: int, run_id: str, round_no: int, shot_time: str, shot_path,
        ai_complete: str, last_question: Question | None, previous_wait: float,
        has_previous: bool, wait_seconds: float, ai_result: ai_client.AIResult,
    ) -> tuple[Question | None, int, float, bool, float] | None:
        """AI 失败：存截图+失败记录、按未知题型调度、题号照常递增（U-05）。"""
        if self._stopped(gen):
            return None
        number = self._number_of(last_question) + 1
        handling = "按未知题型调度，题号照常递增，继续下一轮"
        self._record_error(
            run_id, round_no, number, f"ai_{ai_result.error_type or 'failed'}",
            ai_result.error_detail or "AI 调用失败（原始响应已保留在 raw_response）",
            handling,
            raw_response=ai_result.raw,
        )
        failed = Question(
            run_id=run_id, number=number, content="", options="[]",
            screen_number=None, question_type="unknown", answer="", explanation="",
            first_screenshot_time=shot_time, ai_complete_time=ai_complete,
            status="failed", uncertain_flag=0,
        )
        self._insert_question(failed)
        self._insert_snapshot(
            run_id, round_no, shot_time, str(shot_path), number,
            0, {}, "failed", "failed",
        )
        self._emit_view(AnswerView(
            number=number, question_type="unknown", answer="", explanation="",
            status="failed", screenshot_time=shot_time, ai_complete_time=ai_complete,
        ))
        nxt = compute_wait("unknown", 0, wait_seconds, has_previous,
                           self._config.first_wait_seconds)
        return failed, 0, wait_seconds, True, nxt

    def _handle_ai_success(
        self, gen: int, run_id: str, round_no: int, shot_time: str, shot_path,
        ai_complete: str, last_question: Question | None, repeat_count: int,
        previous_wait: float, has_previous: bool, wait_seconds: float,
        ai_result: ai_client.AIResult,
    ) -> tuple[Question | None, int, float, bool, float] | None:
        if self._stopped(gen):
            return None
        data = ai_result.data or {}
        rec = data.get("recognition") if isinstance(data.get("recognition"), dict) else {}
        # 题目完整性缺省按 True；_process_round 已对 false 分流，这里仅用于落库标记
        is_complete = _parse_is_complete(rec.get("is_complete", True))
        is_complete_value = 1 if is_complete else 0
        dup = data.get("duplicate") if isinstance(data.get("duplicate"), dict) else {}
        ans = data.get("answer") if isinstance(data.get("answer"), dict) else {}

        content = str(rec.get("content") or "")
        options = rec.get("options") if isinstance(rec.get("options"), list) else []
        safe_options = [
            {"mark": str(o.get("mark") or ""), "text": str(o.get("text") or "")}
            for o in options if isinstance(o, dict)
        ]
        screen_number = rec.get("screen_number")
        if screen_number is not None:
            screen_number = str(screen_number)
        qtype = str(rec.get("question_type") or "unknown")
        if qtype not in BASE_WAIT:
            qtype = "unknown"
        recognition_status = str(rec.get("recognition_status") or "failed")
        answer = str(ans.get("answer") or "")
        explanation = str(ans.get("explanation") or "")
        is_duplicate = bool(dup.get("is_duplicate", False))
        confidence = str(dup.get("confidence") or "low").lower()
        reason = str(dup.get("reason") or "")
        duplicate_result = {
            "is_duplicate": is_duplicate, "confidence": confidence, "reason": reason,
        }

        # 识别失败：保存截图+失败记录，不猜题型、不造假题号（BR-01）
        if recognition_status == "failed" or not content.strip():
            number = self._number_of(last_question) + 1
            self._record_error(
                run_id, round_no, number, "recognition_failed",
                f"识别状态={recognition_status}，题干为空或识别失败",
                "保存部分识别内容、按未知题型调度，题号照常递增",
                raw_response=ai_result.raw,
            )
            failed = Question(
                run_id=run_id, number=number, content=content,
                options=json.dumps(safe_options, ensure_ascii=False),
                screen_number=screen_number, question_type="unknown",
                answer=answer, explanation=explanation,
                first_screenshot_time=shot_time, ai_complete_time=ai_complete,
                status="failed", uncertain_flag=0, is_complete=is_complete_value,
            )
            self._insert_question(failed)
            self._insert_snapshot(
                run_id, round_no, shot_time, str(shot_path), number,
                int(is_duplicate), duplicate_result, recognition_status, "success",
            )
            self._emit_view(AnswerView(
                number=number, question_type="unknown", answer=answer,
                explanation=explanation, status="failed",
                screenshot_time=shot_time, ai_complete_time=ai_complete,
                content=content, screen_number=screen_number,
            ))
            nxt = compute_wait("unknown", 0, wait_seconds, has_previous,
                               self._config.first_wait_seconds)
            return failed, 0, wait_seconds, True, nxt

        # 高置信重复：忽略返回答案，复用上一题主记录（BR-02）
        if is_duplicate and confidence == "high" and last_question is not None:
            number = last_question.number
            reused_answer = last_question.answer
            reused_explanation = last_question.explanation
            reused_type = last_question.question_type
            new_repeat = repeat_count + 1
            self._insert_snapshot(
                run_id, round_no, shot_time, str(shot_path), number,
                1, duplicate_result, recognition_status, "success",
            )
            self._emit_view(AnswerView(
                number=number, question_type=reused_type, answer=reused_answer,
                explanation=reused_explanation, status=last_question.status,
                screenshot_time=shot_time, ai_complete_time=ai_complete,
                content=last_question.content,
                screen_number=screen_number, is_duplicate=True,
                repeat_count=new_repeat,
            ))
            # BR-03：T(n)=max(下限, T(n-1)*0.8)；下限按题型：question/programming=120s，其余=5s；T(n-1) 是本轮实际等待时间
            nxt = compute_wait(reused_type, new_repeat, wait_seconds, True,
                               self._config.first_wait_seconds)
            return last_question, new_repeat, wait_seconds, True, nxt

        # 低置信 / 新题：创建新主记录（U-01 不确定按新题并标记 pending）
        uncertain = is_duplicate and confidence != "high" or confidence == "low"
        status = "pending" if uncertain else "success"
        number = self._number_of(last_question) + 1
        question = Question(
            run_id=run_id, number=number, content=content,
            options=json.dumps(safe_options, ensure_ascii=False),
            screen_number=screen_number, question_type=qtype,
            answer=answer, explanation=explanation,
            first_screenshot_time=shot_time, ai_complete_time=ai_complete,
            status=status, uncertain_flag=1 if uncertain else 0,
            is_complete=is_complete_value,
        )
        self._insert_question(question)
        self._insert_snapshot(
            run_id, round_no, shot_time, str(shot_path), number,
            int(is_duplicate), duplicate_result, recognition_status, "success",
        )
        self._emit_view(AnswerView(
            number=number, question_type=qtype, answer=answer,
            explanation=explanation, status=status,
            screenshot_time=shot_time, ai_complete_time=ai_complete,
            content=content, screen_number=screen_number,
            is_duplicate=bool(is_duplicate), uncertain_flag=question.uncertain_flag,
        ))
        nxt = compute_wait(qtype, 0, wait_seconds, True,
                           self._config.first_wait_seconds)
        return question, 0, wait_seconds, True, nxt

    # ---------- 辅助 ----------
    @staticmethod
    def _number_of(question: Question | None) -> int:
        return question.number if question is not None else 0

    @staticmethod
    def _previous_context(question: Question | None) -> dict[str, Any]:
        if question is None:
            return {}
        try:
            options = json.loads(question.options) if question.options else []
        except (ValueError, TypeError):
            options = []
        return {
            "number": question.number,
            "content": question.content,
            "options": options,
            "screen_number": question.screen_number,
            "question_type": question.question_type,
            "answer": question.answer,
            "explanation": question.explanation,
            "status": question.status,
        }

    def _insert_question(self, question: Question) -> None:
        try:
            self.storage.insert_question(question)
        except Exception as exc:
            self._record_error(question.run_id, 0, question.number, "storage_question_failed",
                               type(exc).__name__, "保存失败已记录，继续运行")
            self.errorOccurred.emit(f"题目记录保存失败：{type(exc).__name__}")

    def _insert_snapshot(
        self, run_id: str, round_no: int, shot_time: str, file_path: str,
        number: int, is_duplicate: int, duplicate_result: dict[str, Any],
        recognition_status: str, processing_status: str,
    ) -> None:
        shot = Screenshot(
            run_id=run_id, round=round_no, screenshot_time=shot_time,
            file_path=file_path, question_number=number,
            is_duplicate=is_duplicate,
            duplicate_result=json.dumps(duplicate_result, ensure_ascii=False),
            recognition_status=recognition_status,
            processing_status=processing_status,
        )
        try:
            self.storage.insert_screenshot(shot)
        except Exception as exc:
            self._record_error(run_id, round_no, number, "storage_screenshot_failed",
                               type(exc).__name__, "保存失败已记录，继续运行")
            self.errorOccurred.emit(f"截图记录保存失败：{type(exc).__name__}")

    def _record_error(
        self, run_id: str, round_no: int, number: int,
        error_type: str, description: str, handling: str,
        raw_response: str = "",
    ) -> None:
        record = ErrorRecord(
            error_id=uuid.uuid4().hex, occur_time=now_text(), run_id=run_id,
            round=round_no, question_number=number, error_type=error_type,
            error_description=str(description)[:2000], handling_result=handling,
            raw_response=str(raw_response or "")[:MAX_RAW_CHARS],
        )
        try:
            self.storage.insert_error(record)
        except Exception:
            pass  # 错误记录自身失败不能中断任务

    def _emit_view(self, view: AnswerView) -> None:
        try:
            self.storage.refresh_run_stats(self._run_id)
            run = self.storage.get_run(self._run_id)
            self.statusUpdated.emit({
                "number": view.number,
                "success": run.success_count if run else 0,
                "failure": run.failure_count if run else 0,
                "screenshots": run.screenshot_count if run else 0,
            })
        except Exception:
            pass
        self.answerReady.emit(view)

    def _refresh_stats(self, run_id: str, round_no: int) -> None:
        try:
            self.storage.refresh_run_stats(run_id)
            run = self.storage.get_run(run_id)
            self.statusUpdated.emit({
                "round": round_no,
                "success": run.success_count if run else 0,
                "failure": run.failure_count if run else 0,
                "screenshots": run.screenshot_count if run else 0,
            })
        except Exception:
            pass
