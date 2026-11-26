"""SQLite 连接管理与建表。

设计要点：
- 所有写操作走同一个全局写锁 + ``BEGIN IMMEDIATE``，保证多线程下事务串行化，
  避免 SQLite 的 "database is locked" 与写写冲突。
- 开启 WAL，读写互不阻塞。
- 月报/配对表为预计算结果，查询接口只读取这些表，不重扫 source_records。
- 短信核查同样使用版本化预计算表（verification_*），查询不重扫原始日志；
  换版的全课次扫描只在写事务外进行，写事务内只做版本元数据切换。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config

# 写操作串行化锁；SQLite 同库多写连接需要应用层排队
_write_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_records (
    record_id   TEXT PRIMARY KEY,
    record_type TEXT NOT NULL CHECK (record_type IN ('reminder', 'checkin')),
    student_id  TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    ts          INTEGER NOT NULL,          -- UTC 秒
    channel     TEXT,                      -- 仅 reminder 有值
    created_at  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_source_student_session
    ON source_records (student_id, session_id, ts, record_id);
CREATE INDEX IF NOT EXISTS idx_source_reminder_cell
    ON source_records (record_type, ts, channel);

CREATE TABLE IF NOT EXISTS pairings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id       TEXT NOT NULL,
    session_id       TEXT NOT NULL,
    reminder_record  TEXT NOT NULL REFERENCES source_records(record_id),
    checkin_record   TEXT NOT NULL REFERENCES source_records(record_id),
    reminder_ts      INTEGER NOT NULL,
    checkin_ts       INTEGER NOT NULL,
    channel          TEXT NOT NULL,
    report_month     TEXT NOT NULL,        -- 提醒发送 UTC 月 YYYY-MM
    UNIQUE (checkin_record)                -- 一个学员课次只有一次有效签到
);

CREATE INDEX IF NOT EXISTS idx_pairings_cell
    ON pairings (report_month, channel);

CREATE TABLE IF NOT EXISTS monthly_report (
    report_month      TEXT NOT NULL,
    channel           TEXT NOT NULL,
    reminders_sent    INTEGER NOT NULL DEFAULT 0,
    attributed_count  INTEGER NOT NULL DEFAULT 0,
    pairing_ids       TEXT NOT NULL DEFAULT '',   -- 逗号分隔的 pairings.id
    PRIMARY KEY (report_month, channel)
);

-- ---------------------------------------------------------------------------
-- 按课次短信核查（版本化名单 + 预计算结果，查询只读预计算表，不重扫日志）
-- ---------------------------------------------------------------------------

-- 全局数据版：每批改报在同一写事务内 +1，核查结果以它标注新鲜度
CREATE TABLE IF NOT EXISTS kv_meta (
    key    TEXT PRIMARY KEY,
    value  INTEGER NOT NULL
);

-- 一个课次的一个核查版（名单快照 + 窗口 + 预计算状态/结果元数据）
CREATE TABLE IF NOT EXISTS verification_versions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     TEXT NOT NULL,
    version        INTEGER NOT NULL,            -- 课次内严格递增，>0
    window_start   INTEGER NOT NULL,            -- UTC 秒，含起
    window_end     INTEGER NOT NULL,            -- UTC 秒，不含止
    status         TEXT NOT NULL CHECK (status IN ('building', 'active', 'superseded')),
    data_seq       INTEGER,                     -- 结果对应的全局数据版；未算出为 NULL
    computed_at    INTEGER,
    created_at     INTEGER NOT NULL,
    UNIQUE (session_id, version)
);

-- 同一课次至多一个现行（active）版
CREATE UNIQUE INDEX IF NOT EXISTS idx_verify_one_active
    ON verification_versions (session_id) WHERE status = 'active';

-- 版本化名单：每人只归一组（sms=短信组 / silent=静默组）
CREATE TABLE IF NOT EXISTS verification_roster (
    version_rowid  INTEGER NOT NULL REFERENCES verification_versions(id),
    student_id     TEXT NOT NULL,
    grp            TEXT NOT NULL CHECK (grp IN ('sms', 'silent')),
    PRIMARY KEY (version_rowid, student_id)
);

-- 漏发：短信组且窗内未见短信发送记录的学员
CREATE TABLE IF NOT EXISTS verification_missing (
    version_rowid  INTEGER NOT NULL REFERENCES verification_versions(id),
    student_id     TEXT NOT NULL,
    PRIMARY KEY (version_rowid, student_id)
);

-- 核查命中/异常记录：窗内短信提醒的记录号按名单归属分开列
-- grp=sms：名单内短信组的正常发送；silent：静默组误发；outside：名单外误发
CREATE TABLE IF NOT EXISTS verification_hits (
    version_rowid  INTEGER NOT NULL REFERENCES verification_versions(id),
    record_id      TEXT NOT NULL,
    student_id     TEXT NOT NULL,
    grp            TEXT NOT NULL CHECK (grp IN ('sms', 'silent', 'outside')),
    PRIMARY KEY (version_rowid, record_id)
);

CREATE INDEX IF NOT EXISTS idx_verify_hits_lookup
    ON verification_hits (version_rowid, grp, student_id);
CREATE INDEX IF NOT EXISTS idx_verify_versions_session
    ON verification_versions (session_id, status);
"""


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(db_path),
        timeout=30,
        isolation_level=None,  # 手工管理事务
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db(db_path: Path | None = None) -> None:
    """建表（幂等）。"""
    path = db_path or config.DB_PATH
    conn = _connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def get_connection() -> sqlite3.Connection:
    """只读/短连接，供查询接口使用（WAL 下不阻塞写）。"""
    return _connect(config.DB_PATH)


@contextmanager
def write_transaction() -> Iterator[sqlite3.Connection]:
    """串行化的立即写事务；异常回滚，成功提交。

    来源记录、配对、月报在同一事务内一起生效，失败整体保留原状。
    """
    with _write_lock:
        conn = _connect(config.DB_PATH)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
