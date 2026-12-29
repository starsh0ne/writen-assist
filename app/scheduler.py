"""纯函数时间调度模块（BR-03），无副作用、便于单测。"""

from __future__ import annotations

# 四种题型的基础等待时间（秒），冻结规则 BR-01 / BR-03
BASE_WAIT: dict[str, float] = {
    "choice": 15.0,
    "judgment": 15.0,
    "question": 180.0,
    "programming": 300.0,
}

MIN_WAIT = 5.0
DECAY_FACTOR = 0.8
DEFAULT_UNKNOWN_WAIT = 15.0
# 题目不完整重试固定等待，与可配置的首次等待解耦（B5）
INCOMPLETE_RETRY_WAIT = 15.0

# 重复题最小截图间隔（秒）：编程题/问答题不低于 120s；其余题型沿用 MIN_WAIT。
REPEAT_MIN_WAIT: dict[str, float] = {
    "question": 120.0,
    "programming": 120.0,
}


def compute_wait(
    question_type: str,
    repeat_count: int,
    previous_wait: float,
    has_previous: bool,
    first_wait: float = 15.0,
    is_first: bool = False,
) -> float:
    """计算下一轮截图等待时间（秒）。

    优先级：
    1. 首次等待：is_first=True -> first_wait，与题型及后续间隔独立。
    2. 未知题型（含非法类型）：沿用上一轮等待时间；没有上一题则 15 秒（U-10）。
    3. 新题（repeat_count <= 0）：使用题型基础等待时间。
    4. 重复题：T(n) = max(下限, T(n-1) * 0.8)；重复题下限 question/programming=120s，其余=MIN_WAIT。

    :param question_type: choice/judgment/question/programming/unknown
    :param repeat_count: 当前题连续重复次数，新题为 0
    :param previous_wait: 上一轮实际使用的等待时间（秒）
    :param has_previous: 本任务是否已有上一题
    :param first_wait: 可配置的首次等待秒数
    :param is_first: 是否为任务启动后的第一轮等待
    """
    if is_first:
        return float(first_wait)

    if question_type not in BASE_WAIT:
        # unknown 与任何非法类型都按未知题型处理，不猜题型。
        # 必须施加 5 秒下限：调用方误传 0 时绝不能形成 0 秒忙循环。
        if has_previous:
            return max(MIN_WAIT, float(previous_wait))
        return DEFAULT_UNKNOWN_WAIT

    if repeat_count <= 0:
        return BASE_WAIT[question_type]

    floor = REPEAT_MIN_WAIT.get(question_type, MIN_WAIT)
    return max(floor, float(previous_wait) * DECAY_FACTOR)
