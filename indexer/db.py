"""SQLite 连接与通用读写。"""

from __future__ import annotations

import sqlite3
from pathlib import Path


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False：FastAPI 的同步依赖跑在线程池，异步端点跑在事件循环线程，
    # 同一条连接会在两者之间传递。每次 connect 都是新连接、请求内顺序使用，不共享。
    conn = sqlite3.connect(
        str(db_path), timeout=30.0, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    sql = (Path(__file__).resolve().parent / "schema.sql").read_text(encoding="utf-8")
    conn.executescript(sql)
    _migrate(conn)


# 老库升级：schema.sql 里的 CREATE TABLE IF NOT EXISTS 不会给已存在的表补列，
# 所以新增字段在这里补一遍。加列是幂等的，跑多少次都一样。
_ADDED_COLUMNS: list[tuple[str, str, str]] = [
    ("party", "applied_at", "INTEGER"),
    ("party", "reviewed_at", "INTEGER"),
    ("tender", "doc_hash", "TEXT"),
    ("tender", "addenda_count", "INTEGER NOT NULL DEFAULT 0"),
    ("tender", "fund_deadline", "INTEGER NOT NULL DEFAULT 0"),
    ("tender", "cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
    ("tender", "compensation_pool", "TEXT NOT NULL DEFAULT '0'"),
    ("tender", "aborted", "INTEGER NOT NULL DEFAULT 0"),
    ("milestone", "submitted_at", "INTEGER"),
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, ddl in _ADDED_COLUMNS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not cols:
            continue  # 表还不存在，CREATE TABLE 已经带上了这一列
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO sync_state(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    names = [
        "party", "tender", "lot", "commitment", "reveal", "bond",
        "milestone", "acceptance", "payment", "event_log", "document",
        "proposal", "proposal_sign",
    ]
    return {
        n: conn.execute(f"SELECT COUNT(*) AS c FROM {n}").fetchone()["c"] for n in names
    }
