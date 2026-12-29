"""SQLite 持久化：建表、增删改查、事务与数据清理。

所有运行数据保存在 data/ 下，config.json 单独存放，清理逻辑绝不触碰配置。
"""

from __future__ import annotations

import json
import re
import sqlite3
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .logging_conf import get_logger
from .models import ErrorRecord, Question, Run, Screenshot

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DEFAULT_DB_PATH = DATA_DIR / "assistant.db"
SCREENSHOT_ROOT = DATA_DIR / "screenshots"

# C1 路径安全白名单：仅允许 run_id 作为 screenshot_root 的直接子目录名
_RUN_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PRUNE_PENDING_FILE = ".prune_pending.json"
# C8 批量查询单批参数上限（SQLite 默认 SQLITE_MAX_VARIABLE_NUMBER=999，留余量）
_SQL_PARAM_BATCH = 900

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id           TEXT UNIQUE NOT NULL,
    start_time       TEXT,
    end_time         TEXT,
    status           TEXT,
    question_count   INTEGER DEFAULT 0,
    screenshot_count INTEGER DEFAULT 0,
    success_count    INTEGER DEFAULT 0,
    failure_count    INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS questions (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id               TEXT NOT NULL,
    number               INTEGER NOT NULL,
    content              TEXT,
    options              TEXT,
    screen_number        TEXT,
    question_type        TEXT,
    answer               TEXT,
    explanation          TEXT,
    first_screenshot_time TEXT,
    ai_complete_time     TEXT,
    status               TEXT,
    uncertain_flag       INTEGER DEFAULT 0,
    is_complete          INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS screenshots (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            TEXT NOT NULL,
    round             INTEGER NOT NULL,
    screenshot_time   TEXT,
    file_path         TEXT,
    question_number   INTEGER,
    is_duplicate      INTEGER DEFAULT 0,
    duplicate_result  TEXT,
    recognition_status TEXT,
    processing_status TEXT
);

CREATE TABLE IF NOT EXISTS errors (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    error_id          TEXT UNIQUE NOT NULL,
    occur_time        TEXT,
    run_id            TEXT,
    round             INTEGER,
    question_number   INTEGER,
    error_type        TEXT,
    error_description TEXT,
    handling_result   TEXT,
    raw_response      TEXT
);

CREATE INDEX IF NOT EXISTS idx_questions_run ON questions(run_id);
CREATE INDEX IF NOT EXISTS idx_screenshots_run ON screenshots(run_id);
CREATE INDEX IF NOT EXISTS idx_errors_run ON errors(run_id);
"""


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _row_to_run(row: sqlite3.Row | None) -> Run | None:
    if row is None:
        return None
    return Run(
        id=row["id"], run_id=row["run_id"], start_time=row["start_time"],
        end_time=row["end_time"] or "", status=row["status"] or "",
        question_count=row["question_count"] or 0,
        screenshot_count=row["screenshot_count"] or 0,
        success_count=row["success_count"] or 0,
        failure_count=row["failure_count"] or 0,
    )


def _row_to_question(row: sqlite3.Row | None) -> Question | None:
    if row is None:
        return None
    return Question(
        id=row["id"], run_id=row["run_id"], number=row["number"],
        content=row["content"] or "", options=row["options"] or "[]",
        screen_number=row["screen_number"], question_type=row["question_type"] or "unknown",
        answer=row["answer"] or "", explanation=row["explanation"] or "",
        first_screenshot_time=row["first_screenshot_time"] or "",
        ai_complete_time=row["ai_complete_time"] or "", status=row["status"] or "",
        uncertain_flag=row["uncertain_flag"] or 0,
        is_complete=row["is_complete"] or 0,
    )


def _row_to_screenshot(row: sqlite3.Row) -> Screenshot:
    return Screenshot(
        id=row["id"], run_id=row["run_id"], round=row["round"],
        screenshot_time=row["screenshot_time"] or "", file_path=row["file_path"] or "",
        question_number=row["question_number"] or 0,
        is_duplicate=row["is_duplicate"] or 0,
        duplicate_result=row["duplicate_result"] or "{}",
        recognition_status=row["recognition_status"] or "unknown",
        processing_status=row["processing_status"] or "success",
    )


def _row_to_error(row: sqlite3.Row) -> ErrorRecord:
    return ErrorRecord(
        id=row["id"], error_id=row["error_id"], occur_time=row["occur_time"] or "",
        run_id=row["run_id"] or "", round=row["round"] or 0,
        question_number=row["question_number"] or 0,
        error_type=row["error_type"] or "", error_description=row["error_description"] or "",
        handling_result=row["handling_result"] or "",
        raw_response=(row["raw_response"] if "raw_response" in row.keys() else "") or "",
    )


class Storage:
    """可注入 db_path / data_dir 的持久化门面。"""

    def __init__(self, db_path: str | Path | None = None, data_dir: str | Path | None = None):
        self.data_dir = Path(data_dir) if data_dir is not None else DATA_DIR
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        self.screenshot_root = self.data_dir / "screenshots"
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.screenshot_root.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            # 旧版本数据库迁移：CREATE TABLE IF NOT EXISTS 不会补列
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(errors)")}
            if "raw_response" not in columns:
                conn.execute("ALTER TABLE errors ADD COLUMN raw_response TEXT")
            # 旧库迁移：questions 补 is_complete 列（CREATE TABLE IF NOT EXISTS 不会补列）
            question_columns = {row["name"] for row in conn.execute("PRAGMA table_info(questions)")}
            if "is_complete" not in question_columns:
                conn.execute("ALTER TABLE questions ADD COLUMN is_complete INTEGER DEFAULT 1")

    # ---------- 路径管理 ----------
    def screenshot_dir(self, run_id: str, round_no: int) -> Path:
        """截图按 运行ID/轮次 分目录存放。"""
        path = self.screenshot_root / run_id / str(int(round_no))
        path.mkdir(parents=True, exist_ok=True)
        return path

    def screenshot_path(self, run_id: str, round_no: int) -> Path:
        return self.screenshot_dir(run_id, round_no) / "screen.png"

    # ---------- runs ----------
    def create_run(self, run: Run) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO runs (run_id, start_time, end_time, status, question_count, "
                "screenshot_count, success_count, failure_count) VALUES (?,?,?,?,?,?,?,?)",
                (run.run_id, run.start_time, run.end_time, run.status, run.question_count,
                 run.screenshot_count, run.success_count, run.failure_count),
            )
            return int(cur.lastrowid)

    def finish_run(self, run_id: str, status: str = "stopped", end_time: str | None = None) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET status=?, end_time=?, question_count=?, screenshot_count=?, "
                "success_count=?, failure_count=? WHERE run_id=?",
                (status, end_time or now_text(), self._count_questions(run_id, conn),
                 self._count("screenshots", run_id, conn),
                 self._count_success(run_id, conn), self._count_failure(run_id, conn),
                 run_id),
            )

    @staticmethod
    def _count(table: str, run_id: str, conn: sqlite3.Connection) -> int:
        row = conn.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE run_id=?", (run_id,)).fetchone()
        return int(row["n"])

    @staticmethod
    def _count_questions(run_id: str, conn: sqlite3.Connection) -> int:
        return Storage._count("questions", run_id, conn)

    @staticmethod
    def _count_success(run_id: str, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM questions WHERE run_id=? AND status='success'", (run_id,)
        ).fetchone()
        return int(row["n"])

    @staticmethod
    def _count_failure(run_id: str, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM questions WHERE run_id=? AND status='failed'", (run_id,)
        ).fetchone()
        return int(row["n"])

    def refresh_run_stats(self, run_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET question_count=?, screenshot_count=?, success_count=?, "
                "failure_count=? WHERE run_id=?",
                (self._count_questions(run_id, conn), self._count("screenshots", run_id, conn),
                 self._count_success(run_id, conn), self._count_failure(run_id, conn), run_id),
            )

    def get_run(self, run_id: str) -> Run | None:
        with self._connect() as conn:
            return _row_to_run(conn.execute(
                "SELECT * FROM runs WHERE run_id=?", (run_id,)
            ).fetchone())

    def get_all_runs(self) -> list[Run]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY start_time DESC, id DESC").fetchall()
        return [_row_to_run(r) for r in rows]  # type: ignore[misc]

    # ---------- questions ----------
    def insert_question(self, q: Question) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO questions (run_id, number, content, options, screen_number, "
                "question_type, answer, explanation, first_screenshot_time, ai_complete_time, "
                "status, uncertain_flag, is_complete) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (q.run_id, q.number, q.content, q.options, q.screen_number, q.question_type,
                 q.answer, q.explanation, q.first_screenshot_time, q.ai_complete_time,
                 q.status, q.uncertain_flag, q.is_complete),
            )
            return int(cur.lastrowid)

    def get_last_question(self, run_id: str) -> Question | None:
        """判重上下文：只取本任务最后一条题目主记录（BR-02）。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM questions WHERE run_id=? ORDER BY number DESC, id DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        return _row_to_question(row)

    def get_questions(self, run_id: str) -> list[Question]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM questions WHERE run_id=? ORDER BY number", (run_id,)
            ).fetchall()
        return [_row_to_question(r) for r in rows]  # type: ignore[misc]

    def get_question_by_number(self, run_id: str, number: int) -> Question | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM questions WHERE run_id=? AND number=? ORDER BY id DESC LIMIT 1",
                (run_id, number),
            ).fetchone()
        return _row_to_question(row)

    # ---------- screenshots ----------
    def insert_screenshot(self, s: Screenshot) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO screenshots (run_id, round, screenshot_time, file_path, "
                "question_number, is_duplicate, duplicate_result, recognition_status, "
                "processing_status) VALUES (?,?,?,?,?,?,?,?,?)",
                (s.run_id, s.round, s.screenshot_time, s.file_path, s.question_number,
                 s.is_duplicate, s.duplicate_result, s.recognition_status, s.processing_status),
            )
            return int(cur.lastrowid)

    def get_screenshots(self, run_id: str) -> list[Screenshot]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM screenshots WHERE run_id=? ORDER BY round", (run_id,)
            ).fetchall()
        return [_row_to_screenshot(r) for r in rows]

    def _rows_by_run_ids(self, table: str, run_ids: list[str], order_by: str, converter) -> dict:
        """按 run_id 批量查询单张表并分组；空列表直接返回空 dict，超 900 个 id 分批。"""
        unique_ids = list(dict.fromkeys(run_ids))
        grouped: dict[str, list] = {rid: [] for rid in unique_ids}
        if not unique_ids:
            return grouped
        with self._connect() as conn:
            for start in range(0, len(unique_ids), _SQL_PARAM_BATCH):
                batch = unique_ids[start:start + _SQL_PARAM_BATCH]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"SELECT * FROM {table} WHERE run_id IN ({placeholders}) "
                    f"ORDER BY run_id, {order_by}",
                    batch,
                ).fetchall()
                for row in rows:
                    grouped.setdefault(row["run_id"], []).append(converter(row))
        return grouped

    def get_questions_by_run_ids(self, run_ids: list[str]) -> dict[str, list[Question]]:
        """C8：一次批量取多个 run 的题目并按 run_id 分组。"""
        return self._rows_by_run_ids("questions", run_ids, "number", _row_to_question)

    def get_screenshots_by_run_ids(self, run_ids: list[str]) -> dict[str, list[Screenshot]]:
        """C8：一次批量取多个 run 的截图并按 run_id 分组（超 900 个 id 分批）。"""
        return self._rows_by_run_ids("screenshots", run_ids, "round", _row_to_screenshot)

    def get_errors_by_run_ids(self, run_ids: list[str]) -> dict[str, list[ErrorRecord]]:
        """C8：一次批量取多个 run 的错误记录并按 run_id 分组。"""
        return self._rows_by_run_ids("errors", run_ids, "occur_time, id", _row_to_error)

    # ---------- errors ----------
    def insert_error(self, e: ErrorRecord) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO errors (error_id, occur_time, run_id, round, question_number, "
                "error_type, error_description, handling_result, raw_response) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (e.error_id, e.occur_time, e.run_id, e.round, e.question_number,
                 e.error_type, e.error_description, e.handling_result, e.raw_response),
            )
            return int(cur.lastrowid)

    def get_errors(self, run_id: str) -> list[ErrorRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM errors WHERE run_id=? ORDER BY occur_time, id", (run_id,)
            ).fetchall()
        return [_row_to_error(r) for r in rows]

    # ---------- 数据清理（绝不触碰 config.json）----------
    def _safe_screenshot_target(self, run_id: str) -> Path | None:
        """路径安全双保险：run_id 正则白名单 + resolve 后限定为 screenshot_root 直接子目录。"""
        if not isinstance(run_id, str) or not _RUN_ID_SAFE_RE.fullmatch(run_id):
            return None
        root = self.screenshot_root.resolve()
        target = (self.screenshot_root / run_id).resolve()
        if not target.is_relative_to(root) or target.parent != root or target == root:
            return None
        return target

    def _load_prune_pending(self) -> list[str]:
        try:
            data = json.loads((self.data_dir / _PRUNE_PENDING_FILE).read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(item) for item in data if isinstance(item, str)]
        except (OSError, ValueError):
            pass
        return []

    def _save_prune_pending(self, run_ids: list[str]) -> None:
        path = self.data_dir / _PRUNE_PENDING_FILE
        if not run_ids:
            path.unlink(missing_ok=True)
            return
        try:
            path.write_text(json.dumps(run_ids, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            get_logger().warn("storage", "Storage._save_prune_pending",
                              "待重试清理清单写入失败，目录将在下次清理时重新收集",
                              module="storage", status="fail", extra={"error": type(exc).__name__})

    def prune_old_data(self, keep_runs: int = 20, keep_days: int = 3) -> dict[str, int]:
        """按写死的 OR 保留 / AND 删除语义清理过期 run 数据；绝不触碰 config.json。

        保留：排名 <= keep_runs 或 start_time >= now - keep_days；
        删除：既不在最近 keep_runs 个、又早于 keep_days，且 end_time 非空（已结束）的 run。
        任一参数为 0 表示关闭该维度；两者都为 0 则不清理。
        先删 DB 行并收集待删目录清单，再删文件；文件失败记 WARN 并保留目录供下次重试。
        """
        keep_runs = max(int(keep_runs), 0)
        keep_days = max(int(keep_days), 0)
        if keep_runs == 0 and keep_days == 0:
            return {}
        removed: dict[str, int] = {
            "runs": 0, "questions": 0, "screenshots": 0, "errors": 0,
            "dirs": 0, "dir_errors": 0,
        }
        cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d %H:%M:%S")

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT run_id, start_time, end_time FROM runs "
                "ORDER BY start_time DESC, id DESC"
            ).fetchall()
        expired_ids: list[str] = []
        for rank, row in enumerate(rows, start=1):
            end_time = row["end_time"]
            if not end_time or not str(end_time).strip():
                continue  # 运行中 run 绝不删除
            by_rank = keep_runs > 0 and rank > keep_runs
            start_time = row["start_time"]
            by_days = keep_days > 0 and bool(start_time) and str(start_time) < cutoff
            if (keep_runs == 0 or by_rank) and (keep_days == 0 or by_days):
                expired_ids.append(row["run_id"])

        pending = self._load_prune_pending()
        candidates: list[str] = []
        for run_id in dict.fromkeys(expired_ids + pending):
            if self._safe_screenshot_target(run_id) is None:
                get_logger().warn("storage", "Storage.prune_old_data",
                                  "拒绝非法或越界 run_id 的目录删除",
                                  module="storage", status="fail",
                                  extra={"run_id": str(run_id)[:64]})
                continue
            candidates.append(run_id)
        safe_expired = set(candidates) & set(expired_ids)

        # 先删数据库行（单事务），再按收集到的清单删文件
        if safe_expired:
            with self._connect() as conn:
                with conn:
                    for run_id in safe_expired:
                        for table in ("runs", "questions", "screenshots", "errors"):
                            cur = conn.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
                            removed[table] += cur.rowcount

        still_pending: list[str] = []
        for run_id in candidates:
            target = self._safe_screenshot_target(run_id)
            if target is None or not target.is_dir():
                continue
            try:
                shutil.rmtree(target)
                removed["dirs"] += 1
            except OSError as exc:
                removed["dir_errors"] += 1
                still_pending.append(run_id)
                get_logger().warn("storage", "Storage.prune_old_data",
                                  "截图目录删除失败，保留目录供下次重试",
                                  module="storage", status="fail",
                                  extra={"run_id": run_id, "error": type(exc).__name__})
        self._save_prune_pending(still_pending)
        return removed

    def clear_data(self, scope: str, run_id: str | None = None) -> dict[str, int]:
        """清理运行数据。scope 取值：run / all / screenshots / questions / errors。"""
        scope = scope.lower()
        removed: dict[str, int] = {}
        if scope not in {"run", "all", "screenshots", "questions", "errors"}:
            raise ValueError(f"未知清理范围: {scope}")
        if scope in {"run", "all"} and not run_id and scope == "run":
            raise ValueError("按运行任务清理必须指定 run_id")

        with self._connect() as conn:
            if scope == "run":
                assert run_id is not None
                for table in ("runs", "questions", "screenshots", "errors"):
                    cur = conn.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
                    removed[table] = cur.rowcount
            elif scope == "all":
                for table in ("runs", "questions", "screenshots", "errors"):
                    cur = conn.execute(f"DELETE FROM {table}")
                    removed[table] = cur.rowcount
            elif scope == "screenshots":
                cur = conn.execute("DELETE FROM screenshots")
                removed["screenshots"] = cur.rowcount
            elif scope == "questions":
                cur = conn.execute("DELETE FROM questions")
                removed["questions"] = cur.rowcount
            elif scope == "errors":
                cur = conn.execute("DELETE FROM errors")
                removed["errors"] = cur.rowcount

        # 文件清理与数据库清理分开，避免文件被占用导致数据库事务失败
        try:
            if scope == "run" and run_id:
                target = self.screenshot_root / run_id
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
            elif scope in {"all", "screenshots"}:
                if self.screenshot_root.exists():
                    shutil.rmtree(self.screenshot_root, ignore_errors=True)
                self.screenshot_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            removed["file_error"] = 1
            print(f"[清理警告] 截图文件删除失败：{type(exc).__name__}", file=__import__("sys").stderr)
        return removed

    def stats(self) -> dict[str, Any]:
        """全局概览，供状态栏或历史页使用。"""
        with self._connect() as conn:
            result: dict[str, Any] = {}
            for table in ("runs", "questions", "screenshots", "errors"):
                result[table] = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        return result
