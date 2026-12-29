"""SQLite 持久化层：license_keys / usage_logs / request_ledger 三张表。

并发策略：WAL 模式 + busy_timeout + 模块级 RLock 串行化写操作；
每次操作新开连接，DDL 与列迁移仅在 init_db() 启动时执行一次。
所有时间统一为 UTC ISO8601 字符串，便于直接做字典序比较。
额度用尽（次数或 Token 任一用尽）时记录 exhausted_at，满 30 天由后台清理物理删除。
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import (
    DB_BUSY_TIMEOUT_MS,
    FROZEN_NOTICE_LIMIT,
    VERIFY_CHECK_WINDOW_SECONDS,
    get_cleanup_every_n_writes,
    get_cleanup_interval_minutes,
    get_cleanup_startup_grace_seconds,
    get_db_path,
    get_exhausted_key_retention_days,
    get_log_retention_days,
)

_LOCK = threading.RLock()
logger = logging.getLogger(__name__)

_DDL_LICENSE_KEYS = """
CREATE TABLE IF NOT EXISTS license_keys (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key_hash    TEXT NOT NULL UNIQUE,
    label       TEXT NOT NULL DEFAULT '',
    issued_at   TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    quota       INTEGER NOT NULL,
    used        INTEGER NOT NULL DEFAULT 0,
    revoked     INTEGER NOT NULL DEFAULT 0,
    token_quota INTEGER NOT NULL DEFAULT 0,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    exhausted_at TEXT,
    frozen      INTEGER NOT NULL DEFAULT 0
)
"""

_DDL_KEY_ABUSE_STATE = """
CREATE TABLE IF NOT EXISTS key_abuse_state (
    key_hash       TEXT PRIMARY KEY,
    hour_start     TEXT NOT NULL,
    check_count    INTEGER NOT NULL DEFAULT 0,
    frozen_notices INTEGER NOT NULL DEFAULT 0,
    silenced       INTEGER NOT NULL DEFAULT 0
)
"""

_DDL_USAGE_LOGS = """
CREATE TABLE IF NOT EXISTS usage_logs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    key_hash     TEXT NOT NULL,
    ts           TEXT NOT NULL,
    image_count  INTEGER NOT NULL DEFAULT 0,
    latency_ms   INTEGER,
    status       TEXT NOT NULL,
    error_type   TEXT
)
"""

_DDL_REQUEST_LEDGER = """
CREATE TABLE IF NOT EXISTS request_ledger (
    request_id   TEXT NOT NULL,
    key_hash     TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    response_raw TEXT,
    attempts     INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'in_flight',
    PRIMARY KEY (key_hash, request_id)
)
"""

# 单条响应缓存上限 64 KB（UTF-8 字节数），防止 response_raw 撑爆 SQLite。
MAX_RESPONSE_RAW_BYTES = 64 * 1024

# S3 防御性断言：request_id 长度上限与 app.py 的 X-Request-Id 正则保持一致。
MAX_REQUEST_ID_LENGTH = 128


def _assert_request_id(request_id: str) -> None:
    """防止超长/非字符串的 request_id 撑大 request_ledger 主键与索引。"""
    if not isinstance(request_id, str) or not request_id or len(request_id) > MAX_REQUEST_ID_LENGTH:
        raise ValueError(f"request_id 必须为 1..{MAX_REQUEST_ID_LENGTH} 字符的字符串")

_DDL_INDEX = "CREATE INDEX IF NOT EXISTS idx_usage_logs_key_hash ON usage_logs(key_hash)"
_DDL_USAGE_LOGS_TS_INDEX = "CREATE INDEX IF NOT EXISTS idx_usage_logs_ts ON usage_logs(ts)"
_DDL_REQUEST_LEDGER_CREATED_AT_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_request_ledger_created_at ON request_ledger(created_at)"
)

# S4 确定性清理：后台守护线程 + LIMIT 分批 DELETE，绝不在请求关键路径批量删除。
CLEANUP_BATCH_SIZE = 1000

_CLEANUP_LOCK = threading.Lock()
_cleanup_state: dict[str, Any] = {"writes": 0, "last_cleanup": time.monotonic(), "running": False}


def utc_now_iso() -> str:
    """当前 UTC 时间的 ISO8601 文本。"""
    return datetime.now(timezone.utc).isoformat()


def _connect() -> sqlite3.Connection:
    path = get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={DB_BUSY_TIMEOUT_MS}")
    return conn


def _license_key_columns(conn: sqlite3.Connection) -> set[str]:
    """已存在的 license_keys 表列名集合；表不存在时返回空集合。"""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='license_keys'"
    ).fetchone()
    if row is None:
        return set()
    return {r["name"] for r in conn.execute("PRAGMA table_info(license_keys)")}


def _needs_exhausted_at_migration(conn: sqlite3.Connection) -> bool:
    """已有 license_keys 缺少 exhausted_at 或 frozen 列时需要补列迁移（新库无需）。"""
    existing = _license_key_columns(conn)
    if not existing:
        return False
    return not {"exhausted_at", "frozen"}.issubset(existing)


def _ensure_license_key_columns(conn: sqlite3.Connection) -> None:
    """迁移旧库：license_keys 缺少 token 计费列、exhausted_at 或 frozen 时补上。"""
    existing = _license_key_columns(conn)
    if "token_quota" not in existing:
        conn.execute(
            "ALTER TABLE license_keys "
            "ADD COLUMN token_quota INTEGER NOT NULL DEFAULT 0"
        )
    if "tokens_used" not in existing:
        conn.execute(
            "ALTER TABLE license_keys "
            "ADD COLUMN tokens_used INTEGER NOT NULL DEFAULT 0"
        )
    if "exhausted_at" not in existing:
        conn.execute("ALTER TABLE license_keys ADD COLUMN exhausted_at TEXT")
    if "frozen" not in existing:
        conn.execute(
            "ALTER TABLE license_keys ADD COLUMN frozen INTEGER NOT NULL DEFAULT 0"
        )


def _backfill_exhausted_at(conn: sqlite3.Connection) -> int:
    """补列迁移后执行一次：历史已用尽密钥按最后 success 日志时间起算 30 天倒计时。

    无 status='success' 的 usage_logs 记录时回退 issued_at；回填后不再改动。
    返回回填行数。
    """
    with conn:
        cur = conn.execute(
            "UPDATE license_keys SET exhausted_at = COALESCE("
            "(SELECT ts FROM usage_logs WHERE key_hash = license_keys.key_hash "
            "AND status = 'success' ORDER BY ts DESC, id DESC LIMIT 1), issued_at) "
            "WHERE exhausted_at IS NULL "
            "AND (used >= quota OR (token_quota > 0 AND tokens_used >= token_quota))"
        )
        return cur.rowcount


_REQUEST_LEDGER_NEW_COLUMNS = {
    "response_raw": "ALTER TABLE request_ledger ADD COLUMN response_raw TEXT",
    "attempts": "ALTER TABLE request_ledger ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
    "status": "ALTER TABLE request_ledger ADD COLUMN status TEXT NOT NULL DEFAULT 'in_flight'",
}


def _request_ledger_columns(conn: sqlite3.Connection) -> set[str]:
    """已存在的 request_ledger 表列名集合；表不存在时返回空集合。"""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='request_ledger'"
    ).fetchone()
    if row is None:
        return set()
    return {r["name"] for r in conn.execute("PRAGMA table_info(request_ledger)")}


def _needs_request_ledger_column_migration(conn: sqlite3.Connection) -> bool:
    """已有 request_ledger 缺少 S1 新增列时需要幂等补列（不重建表）。"""
    existing = _request_ledger_columns(conn)
    if not existing:
        return False
    return not set(_REQUEST_LEDGER_NEW_COLUMNS).issubset(existing)


def _ensure_request_ledger_columns(conn: sqlite3.Connection) -> None:
    """迁移已有 request_ledger：补齐响应缓存/重试计数/状态列，可重复执行。"""
    existing = _request_ledger_columns(conn)
    if not existing:
        return
    for name, ddl in _REQUEST_LEDGER_NEW_COLUMNS.items():
        if name not in existing:
            conn.execute(ddl)


@contextmanager
def _transaction() -> Iterator[sqlite3.Connection]:
    """加锁事务 + 保证连接关闭；建表与列迁移已收敛到 init_db()。"""
    with _LOCK:
        conn = _connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()


def _ledger_pk_columns(create_sql: str) -> list[str]:
    """从建表 SQL 解析主键列名，兼容表级与列级 PRIMARY KEY。"""
    text = create_sql.lower()
    match = re.search(r"\bprimary\s+key\s*\(([^)]*)\)", text)
    if match:
        columns: list[str] = []
        for part in match.group(1).split(","):
            name = part.strip().strip("\"'`[]").split()
            if name:
                columns.append(name[0])
        return columns
    match = re.search(r"\b(request_id|key_hash)\b[^,\n]*\bprimary\s+key\b", text)
    return [match.group(1)] if match else []


def _needs_ledger_pk_migration(conn: sqlite3.Connection) -> bool:
    """旧表主键不是 (key_hash, request_id) 复合主键时需要安全迁移。"""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='request_ledger'"
    ).fetchone()
    if row is None or not row["sql"]:
        return False
    return set(_ledger_pk_columns(row["sql"])) != {"key_hash", "request_id"}


def _backup_db_before_ledger_migration(conn: sqlite3.Connection) -> Path:
    """用 sqlite3.Connection.backup() 做一致性备份；只记录路径，不记录任何密钥。"""
    db_path = get_db_path()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = db_path.with_name(f"{db_path.name}.bak-ledger-{stamp}.db")
    backup_conn = sqlite3.connect(str(backup_path))
    try:
        conn.backup(backup_conn)
    except Exception:
        backup_conn.close()
        backup_path.unlink(missing_ok=True)
        raise
    backup_conn.close()
    logger.warning(
        "检测到数据库结构迁移需求，迁移前已一致性备份数据库: %s", backup_path
    )
    return backup_path


def _migrate_request_ledger_pk(conn: sqlite3.Connection) -> None:
    """单事务安全重建 request_ledger；全量归并旧记录，绝不触碰 license_keys。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "CREATE TABLE request_ledger_new ("
            "request_id TEXT NOT NULL, "
            "key_hash TEXT NOT NULL, "
            "created_at TEXT NOT NULL, "
            "PRIMARY KEY (key_hash, request_id))"
        )
        conn.execute(
            "INSERT OR IGNORE INTO request_ledger_new "
            "SELECT request_id, key_hash, created_at FROM request_ledger"
        )
        conn.execute("DROP TABLE request_ledger")
        conn.execute("ALTER TABLE request_ledger_new RENAME TO request_ledger")
        conn.execute(_DDL_REQUEST_LEDGER_CREATED_AT_INDEX)
        _ensure_request_ledger_columns(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    logger.info("request_ledger 复合主键迁移完成")


def init_db() -> None:
    """启动时一次性开启 WAL、初始化三张表并迁移旧库；幂等可重复调用。"""
    with _LOCK:
        conn = _connect()
        try:
            # PRAGMA 在事务外执行，避免 journal_mode 切换受事务限制。
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(f"PRAGMA busy_timeout={DB_BUSY_TIMEOUT_MS}")
            legacy_ledger = _needs_ledger_pk_migration(conn)
            legacy_columns = _needs_request_ledger_column_migration(conn)
            legacy_exhausted = _needs_exhausted_at_migration(conn)
            if legacy_ledger or legacy_columns or legacy_exhausted:
                # 备份失败立即中止迁移，保留原始库不动；一次迁移只做一份一致性备份。
                _backup_db_before_ledger_migration(conn)
            with conn:
                conn.execute(_DDL_LICENSE_KEYS)
                conn.execute(_DDL_USAGE_LOGS)
                conn.execute(_DDL_REQUEST_LEDGER)
                conn.execute(_DDL_KEY_ABUSE_STATE)
                conn.execute(_DDL_INDEX)
                conn.execute(_DDL_USAGE_LOGS_TS_INDEX)
                conn.execute(_DDL_REQUEST_LEDGER_CREATED_AT_INDEX)
                _ensure_license_key_columns(conn)
                _ensure_request_ledger_columns(conn)
            if legacy_exhausted:
                _backfill_exhausted_at(conn)
            if legacy_ledger:
                _migrate_request_ledger_pk(conn)
        finally:
            conn.close()
    # ① 启动时执行一次全量清理（后台守护线程，不阻塞启动与请求关键路径）
    schedule_startup_cleanup()


def create_key(
    key_hash: str,
    label: str,
    expires_at: str,
    quota: int,
    token_quota: int = 0,
) -> str:
    """新增一把密钥（只接收 hash）；返回 key_hash。token_quota=0 表示不限。"""
    with _transaction() as conn:
        conn.execute(
            "INSERT INTO license_keys"
            "(key_hash, label, issued_at, expires_at, quota, used, revoked, "
            "token_quota, tokens_used, exhausted_at) "
            "VALUES (?, ?, ?, ?, ?, 0, 0, ?, 0, NULL)",
            (
                key_hash,
                label or "",
                utc_now_iso(),
                expires_at,
                int(quota),
                int(token_quota),
            ),
        )
    return key_hash


def find_by_hash(key_hash: str) -> sqlite3.Row | None:
    """按 hash 查询密钥记录，不存在返回 None。"""
    with _transaction() as conn:
        return conn.execute(
            "SELECT * FROM license_keys WHERE key_hash = ?", (key_hash,)
        ).fetchone()


def list_keys() -> list[sqlite3.Row]:
    """列出全部历史密钥（含完整字段），按签发时间倒序。

    只读查询，沿用 _transaction 的加锁/关连接流程；返回的行仅供
    受信任的管理端读取，调用方须自行脱敏后再对外输出（绝不回传 key_hash）。
    """
    with _transaction() as conn:
        return conn.execute(
            "SELECT * FROM license_keys ORDER BY issued_at DESC"
        ).fetchall()


def find_by_prefix(prefix: str) -> sqlite3.Row | None:
    """按 key_hash 前 8 位精确查询密钥记录（最多一行），未匹配返回 None。"""
    if not prefix:
        return None
    with _transaction() as conn:
        return conn.execute(
            "SELECT * FROM license_keys WHERE substr(key_hash, 1, 8) = ? LIMIT 1",
            (prefix,),
        ).fetchone()


def delete_by_prefix(prefix: str) -> bool:
    """按 key_hash 前 8 位精确物理删除密钥；最多删除一行，未匹配返回 False。

    C6：使用 substr(key_hash, 1, 8) = ? 精确匹配，杜绝 LIKE '{prefix}%'
    中 % / _ 通配符造成的误删；调用方（admin_delete_key）另做严格 hex 校验。
    删除后该密钥立即 invalid_key，且不可恢复。
    """
    if not prefix:
        return False
    with _transaction() as conn:
        row = conn.execute(
            "SELECT key_hash FROM license_keys "
            "WHERE substr(key_hash, 1, 8) = ? LIMIT 1",
            (prefix,),
        ).fetchone()
        cur = conn.execute(
            "DELETE FROM license_keys WHERE rowid IN ("
            "SELECT rowid FROM license_keys WHERE substr(key_hash, 1, 8) = ? LIMIT 1)",
            (prefix,),
        )
        if cur.rowcount > 0 and row is not None:
            conn.execute(
                "DELETE FROM key_abuse_state WHERE key_hash = ?", (row["key_hash"],)
            )
        return cur.rowcount > 0


def renew_by_prefix(prefix: str, add_quota: int, add_token_quota: int) -> bool:
    """按 key_hash 前 8 位原子增加次数/Token 额度；最多更新一行，未匹配返回 False。

    SQLite 同一 UPDATE 右侧表达式使用旧值：续费后不再用尽（次数未用尽且
    Token 未用尽或仍不限）时清空 exhausted_at，否则保留原倒计时。
    token_quota=0 表示不限，续费后仍保持 0。
    """
    if not prefix:
        return False
    add_quota = int(add_quota)
    add_token_quota = int(add_token_quota)
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE license_keys SET "
            "quota = quota + ?, "
            "token_quota = CASE WHEN token_quota = 0 THEN 0 ELSE token_quota + ? END, "
            "exhausted_at = CASE WHEN ("
            "quota + ? > used AND ("
            "token_quota = 0 OR (token_quota > 0 AND token_quota + ? > tokens_used))"
            ") THEN NULL ELSE exhausted_at END "
            "WHERE rowid IN ("
            "SELECT rowid FROM license_keys WHERE substr(key_hash, 1, 8) = ? LIMIT 1)",
            (add_quota, add_token_quota, add_quota, add_token_quota, prefix),
        )
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# 授权查询防滥用与密钥冻结（按 key_hash 持久化，重启不重置计数）
# ---------------------------------------------------------------------------


def _parse_utc(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def record_verify_check(key_hash: str, now: str | None = None) -> dict[str, Any]:
    """原子记录一次 /v1/auth/verify 查询，返回当前小时窗口与冻结提示计数。

    窗口按「首次查询起 1 小时」滚动；超过 1 小时或时钟回拨则重置窗口。
    """
    current = now or utc_now_iso()
    now_dt = _parse_utc(current)
    with _transaction() as conn:
        row = conn.execute(
            "SELECT * FROM key_abuse_state WHERE key_hash = ?", (key_hash,)
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO key_abuse_state"
                "(key_hash, hour_start, check_count, frozen_notices, silenced) "
                "VALUES (?, ?, 1, 0, 0)",
                (key_hash, current),
            )
            return {
                "hour_start": current,
                "check_count": 1,
                "frozen_notices": 0,
                "silenced": 0,
            }
        start_dt = _parse_utc(row["hour_start"])
        elapsed = (
            (now_dt - start_dt).total_seconds()
            if now_dt is not None and start_dt is not None
            else VERIFY_CHECK_WINDOW_SECONDS
        )
        if elapsed >= VERIFY_CHECK_WINDOW_SECONDS or elapsed < 0:
            hour_start = current
            check_count = 1
        else:
            hour_start = row["hour_start"]
            check_count = int(row["check_count"]) + 1
        conn.execute(
            "UPDATE key_abuse_state SET hour_start = ?, check_count = ? "
            "WHERE key_hash = ?",
            (hour_start, check_count, key_hash),
        )
        return {
            "hour_start": hour_start,
            "check_count": check_count,
            "frozen_notices": int(row["frozen_notices"]),
            "silenced": int(row["silenced"]),
        }


def get_abuse_state(key_hash: str) -> dict[str, Any] | None:
    """读取防滥用状态；不存在返回 None。"""
    with _transaction() as conn:
        row = conn.execute(
            "SELECT * FROM key_abuse_state WHERE key_hash = ?", (key_hash,)
        ).fetchone()
        return dict(row) if row is not None else None


def is_frozen(key_hash: str) -> bool:
    """密钥是否已被自动或管理员冻结。"""
    with _transaction() as conn:
        row = conn.execute(
            "SELECT frozen FROM license_keys WHERE key_hash = ?", (key_hash,)
        ).fetchone()
        return row is not None and int(row["frozen"]) != 0


def is_silenced(key_hash: str) -> bool:
    """密钥是否已进入「不再响应任何请求」状态。"""
    with _transaction() as conn:
        row = conn.execute(
            "SELECT silenced FROM key_abuse_state WHERE key_hash = ?", (key_hash,)
        ).fetchone()
        return row is not None and int(row["silenced"]) != 0


def freeze_by_hash(key_hash: str) -> bool:
    """冻结指定 hash 的密钥（幂等）；返回是否命中一行。"""
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE license_keys SET frozen = 1 WHERE key_hash = ?", (key_hash,)
        )
        return cur.rowcount > 0


def freeze_by_prefix(prefix: str) -> bool:
    """按 key_hash 前 8 位精确冻结一把密钥；使用 substr 精确匹配。"""
    if not prefix:
        return False
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE license_keys SET frozen = 1 WHERE rowid IN ("
            "SELECT rowid FROM license_keys WHERE substr(key_hash, 1, 8) = ? LIMIT 1)",
            (prefix,),
        )
        return cur.rowcount > 0


def reset_abuse_state(key_hash: str) -> None:
    """清空查询计数、冻结提示与静默标记（解冻/删除时调用）。"""
    with _transaction() as conn:
        conn.execute("DELETE FROM key_abuse_state WHERE key_hash = ?", (key_hash,))


def unfreeze_by_prefix(prefix: str) -> bool:
    """管理员解冻：清除 frozen 并重置该密钥的查询限频/静默状态。"""
    if not prefix:
        return False
    with _transaction() as conn:
        row = conn.execute(
            "SELECT key_hash FROM license_keys "
            "WHERE substr(key_hash, 1, 8) = ? LIMIT 1",
            (prefix,),
        ).fetchone()
        if row is None:
            return False
        conn.execute("UPDATE license_keys SET frozen = 0 WHERE key_hash = ?", (row["key_hash"],))
        conn.execute("DELETE FROM key_abuse_state WHERE key_hash = ?", (row["key_hash"],))
        return True


def bump_frozen_notice(key_hash: str) -> int:
    """记录一次「请联系管理员解冻」提示；超过 3 次后置 silenced=1。

    返回累计提示次数（第 4 次起调用方应直接静默丢弃，不再发响应）。
    """
    current = utc_now_iso()
    with _transaction() as conn:
        row = conn.execute(
            "SELECT frozen_notices, silenced FROM key_abuse_state WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO key_abuse_state"
                "(key_hash, hour_start, check_count, frozen_notices, silenced) "
                "VALUES (?, ?, 0, 1, 0)",
                (key_hash, current),
            )
            return 1
        count = int(row["frozen_notices"]) + 1
        silenced = 1 if count > FROZEN_NOTICE_LIMIT else int(row["silenced"])
        conn.execute(
            "UPDATE key_abuse_state SET frozen_notices = ?, silenced = ? "
            "WHERE key_hash = ?",
            (count, silenced, key_hash),
        )
        return count


def cleanup_abuse_state() -> int:
    """清理已删除密钥或过期窗口的防滥用状态行（分批，绝不触碰活跃冻结态）。"""
    cutoff = _cutoff_iso(1)
    limit = CLEANUP_BATCH_SIZE
    removed = 0
    try:
        while True:
            with _LOCK:
                conn = _connect()
                try:
                    with conn:
                        cur = conn.execute(
                            "DELETE FROM key_abuse_state WHERE rowid IN ("
                            "SELECT rowid FROM key_abuse_state "
                            "WHERE (silenced = 0 AND hour_start < ?) "
                            "OR key_hash NOT IN (SELECT key_hash FROM license_keys) "
                            "LIMIT ?)",
                            (cutoff, limit),
                        )
                    deleted = cur.rowcount
                finally:
                    conn.close()
            removed += deleted
            if deleted < limit:
                break
    except Exception:
        logger.warning("防滥用状态清理失败（不影响主请求）", exc_info=True)
    return removed


def consume_quota(key_hash: str) -> bool:
    """原子扣 1 次配额并同步写入 exhausted_at；未生效/已撤销/已过期/配额耗尽时 False。

    同一 UPDATE 内用旧值推导扣费后的用尽状态，满足任一用尽且倒计时未启动时
    写入 utc_now_iso()，否则保留 exhausted_at 不变。
    """
    now = utc_now_iso()
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE license_keys SET used = used + 1, "
            "exhausted_at = CASE WHEN exhausted_at IS NULL AND ("
            "used + 1 >= quota OR (token_quota > 0 AND tokens_used >= token_quota)"
            ") THEN ? ELSE exhausted_at END "
            "WHERE key_hash = ? AND used < quota AND revoked = 0 AND frozen = 0 "
            "AND expires_at > ?",
            (now, key_hash, now),
        )
        return cur.rowcount > 0


def refund_quota(key_hash: str) -> bool:
    """上游失败时退还 1 次配额，used 不会低于 0。"""
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE license_keys "
            "SET used = CASE WHEN used > 0 THEN used - 1 ELSE 0 END "
            "WHERE key_hash = ?",
            (key_hash,),
        )
        return cur.rowcount > 0


def add_tokens(key_hash: str, total_tokens: int) -> bool:
    """累加调用消耗的 token 数；total_tokens < 0 时直接返回 False。"""
    amount = int(total_tokens)
    if amount < 0:
        return False
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE license_keys SET tokens_used = tokens_used + ?, "
            "exhausted_at = CASE WHEN exhausted_at IS NULL AND ("
            "used >= quota OR (token_quota > 0 AND tokens_used + ? >= token_quota)"
            ") THEN ? ELSE exhausted_at END "
            "WHERE key_hash = ?",
            (amount, amount, utc_now_iso(), key_hash),
        )
        return cur.rowcount > 0


def refund_tokens(key_hash: str, total_tokens: int) -> bool:
    """退还已累加的 token 数，tokens_used 不会低于 0。"""
    amount = max(int(total_tokens), 0)
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE license_keys "
            "SET tokens_used = CASE WHEN tokens_used > ? THEN tokens_used - ? ELSE 0 END "
            "WHERE key_hash = ?",
            (amount, amount, key_hash),
        )
        return cur.rowcount > 0


def _cutoff_iso(older_than_days: int) -> str:
    """按 UTC 计算保留期边界；与 utc_now_iso() 同格式，可直接字典序比较。"""
    return (datetime.now(timezone.utc) - timedelta(days=max(int(older_than_days), 0))).isoformat()


def cleanup_expired_records(
    older_than_days: int | None = None,
    *,
    batch_size: int = CLEANUP_BATCH_SIZE,
) -> dict[str, int]:
    """按同一 cutoff 分批清理 usage_logs 与 request_ledger；绝不触碰 license_keys。

    request_ledger 的占位、response_raw 缓存、attempts、status 随同一行删除，TTL 一致。
    每批 DELETE 均通过 _LOCK 串行化并立即提交，避免长时间占用 SQLite 写锁。
    返回 {"usage_logs": 删除行数, "request_ledger": 删除行数}；失败仅记 WARN。
    """
    days = get_log_retention_days() if older_than_days is None else int(older_than_days)
    removed = {"usage_logs": 0, "request_ledger": 0}
    if days <= 0:
        return removed
    cutoff = _cutoff_iso(days)
    limit = max(int(batch_size), 1)
    try:
        for table, column in (("usage_logs", "ts"), ("request_ledger", "created_at")):
            while True:
                with _LOCK:
                    conn = _connect()
                    try:
                        with conn:
                            cur = conn.execute(
                                f"DELETE FROM {table} WHERE rowid IN ("
                                f"SELECT rowid FROM {table} WHERE {column} < ? LIMIT ?)",
                                (cutoff, limit),
                            )
                        deleted = cur.rowcount
                    finally:
                        conn.close()
                removed[table] += deleted
                if deleted < limit:
                    break
    except Exception:
        logger.warning("确定性清理失败（不影响主请求）", exc_info=True)
    return removed


def cleanup_request_ledger(older_than_days: int | None = None) -> int:
    """兼容入口：确定性清理过期 ledger，返回删除行数；默认与统一保留期一致。"""
    return cleanup_expired_records(older_than_days)["request_ledger"]


def cleanup_exhausted_keys(
    retention_days: int | None = None,
    *,
    batch_size: int = CLEANUP_BATCH_SIZE,
) -> int:
    """物理删除额度用尽已满保留期（默认 30 天）的 license_keys 行。

    仅删除 exhausted_at IS NOT NULL AND exhausted_at < cutoff 的行，绝不触碰
    未用尽或未满 30 天的密钥；按 LIMIT 1000 分批且每批经 _LOCK 串行化。
    不删 usage_logs / request_ledger（由 S4 处理）；返回删除行数。
    """
    days = (
        get_exhausted_key_retention_days()
        if retention_days is None
        else max(int(retention_days), 0)
    )
    cutoff = _cutoff_iso(days)
    limit = max(int(batch_size), 1)
    removed = 0
    try:
        while True:
            with _LOCK:
                conn = _connect()
                try:
                    with conn:
                        cur = conn.execute(
                            "DELETE FROM license_keys WHERE rowid IN ("
                            "SELECT rowid FROM license_keys "
                            "WHERE exhausted_at IS NOT NULL AND exhausted_at < ? "
                            "LIMIT ?)",
                            (cutoff, limit),
                        )
                    deleted = cur.rowcount
                finally:
                    conn.close()
            removed += deleted
            if deleted < limit:
                break
    except Exception:
        logger.warning("用尽密钥清理失败（不影响主请求）", exc_info=True)
    return removed


def _cleanup_worker(older_than_days: int | None) -> None:
    try:
        cleanup_expired_records(older_than_days)
        cleanup_exhausted_keys()
        cleanup_abuse_state()
    except Exception:
        logger.warning("后台确定性清理异常（不影响主请求）", exc_info=True)
    finally:
        with _CLEANUP_LOCK:
            _cleanup_state["running"] = False
            _cleanup_state["writes"] = 0
            _cleanup_state["last_cleanup"] = time.monotonic()


def trigger_cleanup_async(
    older_than_days: int | None = None,
    *,
    delay_seconds: float = 0.0,
) -> threading.Thread | None:
    """可控的后台清理触发辅助；返回守护线程，已有清理在跑时返回 None。

    单测可直接 join() 返回的线程，不依赖真实等待；
    生产路径全部在后台守护线程执行批量删除，不在请求关键路径阻塞。
    """
    # 日志保留期 0 仅关闭 usage_logs/request_ledger 清理（内部已早退）；
    # 只要密钥生命周期清理仍启用，后台调度就必须照常运行。
    if (
        older_than_days is None
        and get_log_retention_days() <= 0
        and get_exhausted_key_retention_days() <= 0
    ):
        return None

    def _run() -> None:
        # 延迟期间不占用 running 标志，避免阻塞写入计数/周期触发的清理
        try:
            if delay_seconds > 0:
                time.sleep(delay_seconds)
            with _CLEANUP_LOCK:
                if _cleanup_state["running"]:
                    return
                _cleanup_state["running"] = True
            _cleanup_worker(older_than_days)
        except Exception:
            logger.warning("后台确定性清理异常（不影响主请求）", exc_info=True)
            with _CLEANUP_LOCK:
                _cleanup_state["running"] = False

    thread = threading.Thread(target=_run, name="store-cleanup", daemon=True)
    thread.start()
    return thread


def schedule_startup_cleanup(delay_seconds: float | None = None) -> threading.Thread | None:
    """① init_db() 每次调用按当前 db_path 调度一次后台即刻全量清理。

    宽限秒数取自 SERVER_CLEANUP_STARTUP_GRACE（默认 0），无进程内单次开关。
    """
    grace = get_cleanup_startup_grace_seconds() if delay_seconds is None else float(delay_seconds)
    return trigger_cleanup_async(delay_seconds=max(grace, 0.0))


def note_write() -> None:
    """usage_logs / request_ledger 写入成功后计数；② 满 N 条 / ③ 超周期且有新写入时触发。"""
    if get_log_retention_days() <= 0 and get_exhausted_key_retention_days() <= 0:
        return
    with _CLEANUP_LOCK:
        _cleanup_state["writes"] += 1
        threshold = get_cleanup_every_n_writes()
        interval_sec = get_cleanup_interval_minutes() * 60
        elapsed = time.monotonic() - _cleanup_state["last_cleanup"]
        should_run = (
            _cleanup_state["writes"] >= threshold
            or (elapsed >= interval_sec and _cleanup_state["writes"] > 0)
        )
    if should_run:
        trigger_cleanup_async()


def request_recorded(key_hash: str, request_id: str) -> bool:
    """该 request_id 是否已由同一把 key 记入 ledger（幂等命中）。"""
    _assert_request_id(request_id)
    with _transaction() as conn:
        row = conn.execute(
            "SELECT 1 FROM request_ledger WHERE request_id = ? AND key_hash = ?",
            (request_id, key_hash),
        ).fetchone()
        return row is not None


def record_request(key_hash: str, request_id: str) -> None:
    """记录一次已扣费的轮次；按复合主键 (key_hash, request_id) 判重。

    同一租户重复 request_id 不覆盖；不同租户相同 request_id 各自独立记录。
    保留供兼容/测试使用；app.py 主路径已改用 claim_request 做原子占位。
    """
    _assert_request_id(request_id)
    with _transaction() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO request_ledger"
            "(request_id, key_hash, created_at) VALUES (?, ?, ?)",
            (request_id, key_hash, utc_now_iso()),
        )
        written = cur.rowcount > 0
    if written:
        note_write()


def claim_request(key_hash: str, request_id: str) -> bool:
    """原子占位：按复合主键 (key_hash, request_id) 判重，消除 check-then-act 竞态。

    返回 True  = 该租户首次占位成功，应由它扣费（跨租户相同 request_id 互不影响）；
    返回 False = 同一 key_hash 的该 request_id 已存在（并发/重放幂等命中），不扣费。
    首次占位写入 attempts=1, status='in_flight'；清理由确定性计数/周期触发。
    """
    _assert_request_id(request_id)
    with _transaction() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO request_ledger"
            "(request_id, key_hash, created_at, attempts, status) "
            "VALUES (?, ?, ?, 1, 'in_flight')",
            (request_id, key_hash, utc_now_iso()),
        )
        claimed = cur.rowcount > 0
    if claimed:
        note_write()
    return claimed


def save_request_response(key_hash: str, request_id: str, raw: str) -> bool:
    """仅当 status='in_flight' 时原子写入响应缓存并置 done；超 64 KB 不缓存并记 WARN。"""
    _assert_request_id(request_id)
    text = raw if isinstance(raw, str) else str(raw or "")
    size = len(text.encode("utf-8"))
    if size > MAX_RESPONSE_RAW_BYTES:
        logger.warning(
            "request_ledger 响应缓存超长，跳过缓存: key_hash=%s request_id=%s bytes=%d limit=%d",
            key_hash[:8],
            request_id[:64],
            size,
            MAX_RESPONSE_RAW_BYTES,
        )
        return False
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE request_ledger SET response_raw = ?, status = 'done' "
            "WHERE key_hash = ? AND request_id = ? AND status = 'in_flight'",
            (text, key_hash, request_id),
        )
        written = cur.rowcount > 0
    if written:
        note_write()
    return written


def try_claim_retry(key_hash: str, request_id: str) -> bool:
    """原子抢占唯一一次打回重试额度：status='done' 且 attempts < 2 时置 in_flight。"""
    _assert_request_id(request_id)
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE request_ledger SET attempts = 2, status = 'in_flight' "
            "WHERE key_hash = ? AND request_id = ? AND status = 'done' AND attempts < 2",
            (key_hash, request_id),
        )
        claimed = cur.rowcount > 0
    if claimed:
        note_write()
    return claimed


def restore_retry_done(key_hash: str, request_id: str) -> bool:
    """打回重试上游失败时回退 status='done'，保留首次缓存与 attempts=2 上限。"""
    _assert_request_id(request_id)
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE request_ledger SET status = 'done' "
            "WHERE key_hash = ? AND request_id = ? AND status = 'in_flight' AND attempts >= 2",
            (key_hash, request_id),
        )
        written = cur.rowcount > 0
    if written:
        note_write()
    return written


def get_request_response(key_hash: str, request_id: str) -> str | None:
    """返回缓存的上游原始响应；无缓存或不存在返回 None。"""
    _assert_request_id(request_id)
    with _transaction() as conn:
        row = conn.execute(
            "SELECT response_raw FROM request_ledger WHERE key_hash = ? AND request_id = ?",
            (key_hash, request_id),
        ).fetchone()
        return row["response_raw"] if row is not None else None


def release_request(key_hash: str, request_id: str) -> bool:
    """释放本轮占位；仅删除 key_hash 与 request_id 都匹配的行（含缓存与计数）。"""
    _assert_request_id(request_id)
    with _transaction() as conn:
        cur = conn.execute(
            "DELETE FROM request_ledger WHERE request_id = ? AND key_hash = ?",
            (request_id, key_hash),
        )
        deleted = cur.rowcount > 0
    if deleted:
        note_write()
    return deleted


def log_usage(
    key_hash: str,
    *,
    status: str,
    image_count: int = 0,
    latency_ms: int | None = None,
    error_type: str | None = None,
    ts: str | None = None,
) -> None:
    """记录一次调用结果。status 建议为 success / fail。"""
    with _transaction() as conn:
        conn.execute(
            "INSERT INTO usage_logs"
            "(key_hash, ts, image_count, latency_ms, status, error_type) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (key_hash, ts or utc_now_iso(), int(image_count), latency_ms, status, error_type),
        )
    note_write()


def get_stats(key_hash: str) -> dict[str, Any] | None:
    """返回配额与 token 统计；不存在返回 None。

    token_quota=0 表示不限 token，此时 token_remaining 返回 0（与 quota
    的 remaining 口径一致，不出现负数；"不限"由 token_quota=0 自身表达）。
    """
    with _transaction() as conn:
        row = conn.execute(
            "SELECT quota, used, expires_at, token_quota, tokens_used "
            "FROM license_keys WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        if row is None:
            return None
        token_quota = int(row["token_quota"])
        tokens_used = int(row["tokens_used"])
        return {
            "quota": int(row["quota"]),
            "used": int(row["used"]),
            "remaining": max(int(row["quota"]) - int(row["used"]), 0),
            "expires_at": row["expires_at"],
            "token_quota": token_quota,
            "tokens_used": tokens_used,
            "token_remaining": max(token_quota - tokens_used, 0),
        }
