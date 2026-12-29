"""log-first 结构化日志（Python stdlib 实现，零新增依赖）。

产出 logs/app.jsonl（JSON Lines），字段遵循 log-first schema：
必填 ts / level / module / location / code / trace_id / msg；
可选 duration_ms / status / error / extra / biz_id / span_id。
ERROR 必带 error.type / error.message / error.stack。
敏感信息（API Key、Bearer、token、密码）强制脱敏。

用法：
    from .logging_conf import get_logger, new_trace_id, bind_trace
    log = get_logger()
    bind_trace(trace_id)                # 一轮任务绑定一次，全链路透传
    log.info("模块", "Controller.run", "开始", module="controller", status="start")
"""
from __future__ import annotations

import inspect
import json
import os
import re
import threading
import traceback
import uuid
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = PROJECT_ROOT / "logs"
LOG_FILE = LOG_DIR / "app.jsonl"

VALID_LEVELS = ("DEBUG", "INFO", "WARN", "ERROR")
trace_id_var: ContextVar[str] = ContextVar("log_trace_id", default="-")
_location_var: ContextVar[str] = ContextVar("log_location", default="-")

# C2 日志轮转：单文件上限 10 MiB，保留当前 + 3 个备份（app.jsonl.1～.3）
MAX_LOG_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 3

_lock = threading.Lock()
_configured = False
_sink = LOG_FILE

# 脱敏：API Key（sk- 开头）、Bearer token、常见 key= 形式
_SENSITIVE_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{6,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9_\-.]{6,}"),
    re.compile(r"(?i)\b(api[_-]?key|token|password|secret)\s*[:=]\s*[\"']?[^\s,;}\"']+"),
]


def mask_sensitive(text: str) -> str:
    """对字符串做脱敏，保留可定位性但去掉凭证。"""
    if not isinstance(text, str):
        return text
    out = text
    for pattern in _SENSITIVE_PATTERNS:
        out = pattern.sub(lambda m: (m.group(1) if m.lastindex else "") + "***", out)
    return out


def configure_logging(log_path: str | Path | None = None) -> None:
    """应用启动时调用一次；重复调用安全。"""
    global _configured, _sink
    if _configured:
        return
    _sink = Path(log_path) if log_path else LOG_FILE
    _sink.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        _sink.open("a", encoding="utf-8").close()
    _configured = True


def new_trace_id() -> str:
    return uuid.uuid4().hex[:12]


def bind_trace(trace_id: str) -> Any:
    """绑定当前上下文的 trace_id，返回 token 供 reset。"""
    return trace_id_var.set(str(trace_id))


def reset_trace(token: Any) -> None:
    trace_id_var.reset(token)


def set_location(location: str) -> None:
    _location_var.set(str(location))


def _callsite() -> str:
    """从调用栈找到第一个非本模块的帧，产出 file:line。"""
    frame = inspect.currentframe()
    try:
        while frame is not None:
            code = frame.f_code
            if "logging_conf.py" not in code.co_filename:
                name = Path(code.co_filename).name
                return f"{name}:{frame.f_lineno}"
            frame = frame.f_back
    finally:
        del frame
    return "unknown:0"


def _emit(level: str, module: str, location: str, msg: str, **fields: Any) -> None:
    if level not in VALID_LEVELS:
        level = "INFO"
    configure_logging()

    entry: dict[str, Any] = {
        "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "level": level,
        "module": str(module or "-"),
        "location": str(location or _location_var.get() or "-"),
        "code": _callsite(),
        "trace_id": trace_id_var.get(),
        "msg": mask_sensitive(str(msg)),
    }
    for key, value in fields.items():
        if key == "error" and isinstance(value, dict):
            entry["error"] = {
                "type": str(value.get("type", "")),
                "message": mask_sensitive(str(value.get("message", ""))),
                "stack": mask_sensitive(str(value.get("stack", ""))),
            }
        elif key == "extra" and isinstance(value, dict):
            entry["extra"] = {k: mask_sensitive(str(v)) if isinstance(v, str) else v
                              for k, v in value.items()}
        elif isinstance(value, str):
            entry[key] = mask_sensitive(value)
        else:
            entry[key] = value
    if level == "ERROR" and "error" not in entry:
        entry["error"] = {
            "type": "UnknownError", "message": entry["msg"],
            "stack": "".join(traceback.format_stack()[-4:]),
        }

    line = _fit_line(entry, MAX_LOG_BYTES)
    line_bytes = line.encode("utf-8")
    with _lock:
        # 写入句柄在轮转前已关闭（每次 _emit 打开-追加-关闭），Windows 下 os.replace 可行
        size = _sink.stat().st_size if _sink.exists() else 0
        if size + len(line_bytes) > MAX_LOG_BYTES:
            _rotate_locked()
        with _sink.open("ab") as handle:
            handle.write(line_bytes)


def _backup_path(index: int) -> Path:
    return Path(f"{_sink}.{index}")


def _rotate_locked() -> None:
    """在 _lock 内从旧到新 os.replace，保留当前 + 3 个备份，最旧自动丢弃。"""
    for index in range(LOG_BACKUP_COUNT, 0, -1):
        src = _sink if index == 1 else _backup_path(index - 1)
        dst = _backup_path(index)
        if src.exists():
            os.replace(src, dst)


def _truncate_utf8(text: str, limit: int) -> str:
    """按 UTF-8 字节上限截断，不切断多字节字符并保留截断标记。"""
    if limit <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    suffix = "...[truncated]"
    suffix_bytes = len(suffix.encode("utf-8"))
    head = encoded[: max(0, limit - suffix_bytes)].decode("utf-8", errors="ignore")
    return head + suffix


def _fit_line(entry: dict[str, Any], max_bytes: int) -> str:
    """保证单行序列化后 UTF-8 字节数 <= max_bytes，优先裁剪可变长字段。"""
    def _dump() -> str:
        return json.dumps(entry, ensure_ascii=False, default=str) + "\n"

    line = _dump()
    if len(line.encode("utf-8")) <= max_bytes:
        return line

    budget = max(max_bytes - 4096, max_bytes // 2)
    if isinstance(entry.get("msg"), str):
        entry["msg"] = _truncate_utf8(entry["msg"], budget)
    err = entry.get("error")
    if isinstance(err, dict):
        for key in ("stack", "message"):
            if isinstance(err.get(key), str):
                err[key] = _truncate_utf8(err[key], budget)
    extra = entry.get("extra")
    if isinstance(extra, dict):
        for key, value in list(extra.items()):
            if isinstance(value, str):
                extra[key] = _truncate_utf8(value, budget)
    line = _dump()
    if len(line.encode("utf-8")) <= max_bytes:
        return line

    # 多字段叠加或超大非标准字段：逐轮减半最长字符串字段直至满足上限
    for _ in range(128):
        strings: list[tuple[dict[str, Any], str]] = []
        if isinstance(entry.get("msg"), str):
            strings.append((entry, "msg"))
        if isinstance(err, dict):
            for key in ("stack", "message"):
                if isinstance(err.get(key), str):
                    strings.append((err, key))
        if isinstance(extra, dict):
            for key, value in extra.items():
                if isinstance(value, str):
                    strings.append((extra, key))
        for key, value in entry.items():
            if isinstance(value, str) and key != "msg":
                strings.append((entry, key))
        if not strings:
            break
        container, key = max(strings, key=lambda item: len(item[0][item[1]].encode("utf-8")))
        current = container[key]
        if not current:
            break
        container[key] = _truncate_utf8(current, len(current.encode("utf-8")) // 2)
        line = _dump()
        if len(line.encode("utf-8")) <= max_bytes:
            return line
    return _dump()


class _Logger:
    """轻量 logger：log.info("业务模块", "Location.name", "消息", **字段)。

    位置参数用下划线前缀命名，允许调用方顺带写 module= 作为冗余提示，
    该关键字会落入 fields 后被剔除，不产生重复绑定错误。
    """

    @staticmethod
    def _clean(fields: dict[str, Any]) -> dict[str, Any]:
        fields.pop("module", None)
        fields.pop("location", None)
        return fields

    def debug(self, _module: str, _location: str, _msg: str, **fields: Any) -> None:
        _emit("DEBUG", _module, _location, _msg, **self._clean(fields))

    def info(self, _module: str, _location: str, _msg: str, **fields: Any) -> None:
        _emit("INFO", _module, _location, _msg, **self._clean(fields))

    def warn(self, _module: str, _location: str, _msg: str, **fields: Any) -> None:
        _emit("WARN", _module, _location, _msg, **self._clean(fields))

    def warning(self, _module: str, _location: str, _msg: str, **fields: Any) -> None:
        self.warn(_module, _location, _msg, **fields)

    def error(self, _module: str, _location: str, _msg: str, **fields: Any) -> None:
        _emit("ERROR", _module, _location, _msg, **self._clean(fields))

    def exception(self, _module: str, _location: str, _msg: str, exc: BaseException | None = None,
                  **fields: Any) -> None:
        if exc is None:
            exc = inspect.sys.exc_info()[1]
        fields = self._clean(fields)
        fields["error"] = {
            "type": type(exc).__name__ if exc else "UnknownError",
            "message": str(exc) if exc else _msg,
            "stack": "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                     if exc else traceback.format_exc(),
        }
        _emit("ERROR", _module, _location, _msg, **fields)


_logger = _Logger()


def get_logger() -> _Logger:
    return _logger
