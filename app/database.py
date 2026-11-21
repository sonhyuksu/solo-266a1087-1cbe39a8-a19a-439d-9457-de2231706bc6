"""SQLite 连接、建表与事务管理。

并发模型：
* 启用 WAL，允许读写并发；
* 每个写请求以 ``BEGIN IMMEDIATE`` 立即取得保留锁，写事务之间完全串行；
* 锁等待由 ``busy_timeout`` 阻塞，而不是直接报 SQLITE_BUSY；
* 任何校验失败都会回滚，原始读数/校准单与已落地的小时结果保持原状；
* 成功提交时原始数据与受影响小时的重算结果在同一个事务里一起生效。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .config import BUSY_TIMEOUT_MS, get_db_path

SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY,
    number      TEXT NOT NULL UNIQUE,
    point       TEXT NOT NULL,
    role        TEXT NOT NULL CHECK (role IN ('primary', 'backup')),
    start_ts    INTEGER NOT NULL,
    end_ts      INTEGER NOT NULL,
    db_value    REAL NOT NULL,
    created_at  INTEGER NOT NULL
);

-- 同一仪器（测点 + 主备角色）的区间互不重叠，靠该索引做排他检查与取数。
CREATE INDEX IF NOT EXISTS idx_readings_instrument
    ON readings(point, role, start_ts, end_ts);

CREATE TABLE IF NOT EXISTS calibrations (
    id          INTEGER PRIMARY KEY,
    number      TEXT NOT NULL UNIQUE,
    point       TEXT NOT NULL,
    role        TEXT NOT NULL CHECK (role IN ('primary', 'backup')),
    start_ts    INTEGER NOT NULL,
    end_ts      INTEGER NOT NULL,
    offset_db   REAL NOT NULL,
    withdrawn   INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);

-- 区间重叠检查只针对未撤回的校准单。
CREATE INDEX IF NOT EXISTS idx_calibrations_active
    ON calibrations(point, role, start_ts, end_ts, withdrawn);

CREATE TABLE IF NOT EXISTS hourly_results (
    point           TEXT NOT NULL,
    hour_start      INTEGER NOT NULL,
    leq_db          REAL NOT NULL,
    covered_seconds INTEGER NOT NULL,
    primary_seconds INTEGER NOT NULL,
    backup_seconds  INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL,
    PRIMARY KEY (point, hour_start)
);

-- 每个测点的数据版本号：任何原始读数 / 校准变更都会递增。
-- 背景点切换在事务外完成全天核算，提交前用它确认核算期间没有漏掉已提交的变更。
CREATE TABLE IF NOT EXISTS point_revisions (
    point       TEXT PRIMARY KEY,
    revision    INTEGER NOT NULL
);

-- 施工测点 + UTC 日期 与背景测点的绑定关系。
-- 更换背景点时旧绑定置为 active = 0 保留历史，查询始终读取 active = 1 的绑定。
CREATE TABLE IF NOT EXISTS background_bindings (
    id                  INTEGER PRIMARY KEY,
    construction_point  TEXT NOT NULL,
    day_start           INTEGER NOT NULL,
    background_point    TEXT NOT NULL,
    active              INTEGER NOT NULL DEFAULT 1,
    created_at          INTEGER NOT NULL
);

-- 同一施工测点同一天最多只有一个生效绑定。
CREATE UNIQUE INDEX IF NOT EXISTS idx_background_binding_active
    ON background_bindings(construction_point, day_start) WHERE active = 1;

CREATE INDEX IF NOT EXISTS idx_background_binding_points
    ON background_bindings(construction_point, background_point, active);

-- 按日保存的背景点逐小时结果。
-- 同时保存两点的单测点小时结果快照、共同覆盖秒数与扣除背景后的估算值，
-- 使查询无需在读取时重新扫描原始读数。
CREATE TABLE IF NOT EXISTS background_hourly_results (
    construction_point             TEXT NOT NULL,
    day_start                      INTEGER NOT NULL,
    background_point               TEXT NOT NULL,
    hour_start                     INTEGER NOT NULL,
    construction_leq_db            REAL,
    construction_covered_seconds   INTEGER NOT NULL,
    construction_primary_seconds   INTEGER NOT NULL,
    construction_backup_seconds    INTEGER NOT NULL,
    background_leq_db              REAL,
    background_covered_seconds     INTEGER NOT NULL,
    background_primary_seconds     INTEGER NOT NULL,
    background_backup_seconds      INTEGER NOT NULL,
    construction_common_leq_db     REAL,
    background_common_leq_db       REAL,
    common_covered_seconds         INTEGER NOT NULL,
    leq_db                         REAL,
    estimated                      INTEGER NOT NULL,
    reason                         TEXT,
    updated_at                     INTEGER NOT NULL,
    PRIMARY KEY (construction_point, day_start, background_point, hour_start)
);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开一个数据库连接（每请求独立连接）。"""
    path = db_path or str(get_db_path())
    conn = sqlite3.connect(
        path,
        timeout=BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,  # 关闭自动事务，手工 BEGIN/COMMIT
        # 每个请求通过依赖取得自己的连接，不会被多线程共享；
        # 但 FastAPI 线程池可能在不同工作线程中使用同一依赖对象，
        # 因此关闭同线程限制，跨线程安全由“每请求一连接”保证。
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(db_path: str | None = None) -> None:
    """初始化数据库文件与表结构（幂等）。"""
    path = db_path or str(get_db_path())
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """开启立即写事务，异常时回滚，正常退出时提交。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()
