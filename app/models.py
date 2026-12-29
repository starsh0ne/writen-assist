"""数据模型：与主需求规格说明书第 12 章的数据记录字段一一对齐。"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any


@dataclass
class Run:
    """运行任务记录（runs 表）。"""

    run_id: str
    start_time: str
    end_time: str = ""
    status: str = "running"
    question_count: int = 0
    screenshot_count: int = 0
    success_count: int = 0
    failure_count: int = 0
    id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Question:
    """题目主记录（questions 表）。重复题不创建本记录。"""

    run_id: str
    number: int
    content: str = ""
    options: str = "[]"          # JSON 字符串
    screen_number: str | None = None
    question_type: str = "unknown"
    answer: str = ""
    explanation: str = ""
    first_screenshot_time: str = ""
    ai_complete_time: str = ""
    status: str = "success"      # success / failed / pending
    uncertain_flag: int = 0
    id: int | None = None
    is_complete: int = 1         # 1=题目完整，0=题目不完整（重试链最终出答案时强制为 1）

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Screenshot:
    """每轮截图记录（screenshots 表）。重复题同样保存。"""

    run_id: str
    round: int
    screenshot_time: str
    file_path: str
    question_number: int = 0
    is_duplicate: int = 0
    duplicate_result: str = "{}"  # JSON 字符串
    recognition_status: str = "unknown"
    processing_status: str = "success"  # success / failed
    id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ErrorRecord:
    """错误记录（errors 表）。"""

    error_id: str
    occur_time: str
    run_id: str
    round: int
    question_number: int
    error_type: str
    error_description: str = ""
    handling_result: str = ""
    raw_response: str = ""  # AI 原始响应体（完整保留，供排错/检索）
    id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AnswerView:
    """答案窗展示用的轻量视图对象，不落库。"""

    number: int
    question_type: str
    answer: str
    explanation: str
    status: str
    screenshot_time: str
    ai_complete_time: str
    content: str = ""
    screen_number: str | None = None
    is_duplicate: bool = False
    repeat_count: int = 0
    uncertain_flag: int = 0
    extra: dict[str, Any] = field(default_factory=dict)
    incomplete_retry: int = 0    # 完整性重试进度（第 n/3 张），仅用于悬浮窗提示
