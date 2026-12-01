"""SQLite 持久化层：建表、旧库迁移、连接与资格核对。

设计要点：
- features.ever_published 一旦置 1 永不回退（撤下只改 is_public），
  公开过的类别永久退出认领核对，收回失物也不改变这一事实。
- 每件失物、每份认领的特征类别唯一；补报按 (claim_id, category) 覆盖。
- 失物按“轮次（round）”管理：每收回一次进入新一轮，只受理新认领，
  旧认领（round 较早）不能补报、不能再办交还；一件失物一轮最多一次交还。
- takebacks.return_id 唯一，保证同一交还号重复登记收回返回首次收回记录，
  不重开认领、不改变现状。
- 旧库（returns.item_id UNIQUE 的 v1 结构）启动时自动迁移，历史数据保留，
  旧库里已经办结的交还同样可以登记收回。
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from typing import Iterable

DEFAULT_DB_PATH = os.environ.get(
    "LOST_AND_FOUND_DB", os.path.join("data", "lostandfound.db")
)

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS lost_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    description   TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    returned_at   TEXT,
    returned_claim_id INTEGER,
    round         INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS features (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id        INTEGER NOT NULL REFERENCES lost_items(id),
    category       TEXT NOT NULL,
    value          TEXT NOT NULL,
    ever_published INTEGER NOT NULL DEFAULT 0,
    is_public      INTEGER NOT NULL DEFAULT 0,
    published_at   TEXT,
    unpublished_at TEXT,
    UNIQUE(item_id, category)
);

CREATE TABLE IF NOT EXISTS claims (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id    INTEGER NOT NULL REFERENCES lost_items(id),
    claimant   TEXT NOT NULL,
    contact    TEXT,
    note       TEXT,
    created_at TEXT NOT NULL,
    round      INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS claim_features (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id   INTEGER NOT NULL REFERENCES claims(id),
    category   TEXT NOT NULL,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(claim_id, category)
);

-- 一件失物一轮最多办成一次交还（不再是整库只能交还一次）
CREATE TABLE IF NOT EXISTS returns (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id             INTEGER NOT NULL REFERENCES lost_items(id),
    claim_id            INTEGER NOT NULL REFERENCES claims(id),
    matched_count       INTEGER NOT NULL,
    required_count      INTEGER NOT NULL,
    returned_at         TEXT NOT NULL,
    claimant            TEXT NOT NULL,
    round               INTEGER NOT NULL DEFAULT 1,
    UNIQUE(item_id, round)
);

-- 保管员凭原交还号登记收回；同一交还号只能收回一次
CREATE TABLE IF NOT EXISTS takebacks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    return_id     INTEGER NOT NULL UNIQUE REFERENCES returns(id),
    item_id       INTEGER NOT NULL REFERENCES lost_items(id),
    taken_back_at TEXT NOT NULL,
    note          TEXT
);
"""

# 答对多少类“从未公开”的特征才具备交还资格
REQUIRED_MATCHED_CATEGORIES = 2


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or DEFAULT_DB_PATH
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _column_names(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _migrate_legacy_returns(conn: sqlite3.Connection) -> None:
    """v1 旧库的 returns.item_id 为 UNIQUE，无法支持再次交还。

    重建为 UNIQUE(item_id, round)，保留原交还记录与原交还号（id 不变），
    历史交还的 round 取 1，使其同样可以被登记收回。
    """
    if not _table_exists(conn, "returns"):
        return
    cols = _column_names(conn, "returns")
    if "round" in cols:
        return  # 已是新结构
    conn.executescript(
        """
        PRAGMA foreign_keys=OFF;
        ALTER TABLE returns RENAME TO returns_legacy;
        CREATE TABLE returns (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id             INTEGER NOT NULL REFERENCES lost_items(id),
            claim_id            INTEGER NOT NULL REFERENCES claims(id),
            matched_count       INTEGER NOT NULL,
            required_count      INTEGER NOT NULL,
            returned_at         TEXT NOT NULL,
            claimant            TEXT NOT NULL,
            round               INTEGER NOT NULL DEFAULT 1,
            UNIQUE(item_id, round)
        );
        INSERT INTO returns
            (id, item_id, claim_id, matched_count, required_count,
             returned_at, claimant, round)
        SELECT id, item_id, claim_id, matched_count, required_count,
               returned_at, claimant, 1 FROM returns_legacy;
        DROP TABLE returns_legacy;
        PRAGMA foreign_keys=ON;
        """
    )


def init_db(db_path: str | None = None) -> None:
    conn = connect(db_path)
    try:
        # 先迁移旧库的 returns，再执行 SCHEMA 建新表：
        # 否则 takebacks 先建外键、returns 后改名重建，外键会被 SQLite
        # 重写指向临时表 returns_legacy，留下悬空引用。
        _migrate_legacy_returns(conn)
        conn.executescript(SCHEMA)
        # 旧库的 lost_items / claims 没有 round 列，补齐并默认第 1 轮
        if "round" not in _column_names(conn, "lost_items"):
            conn.execute("ALTER TABLE lost_items ADD COLUMN round INTEGER NOT NULL DEFAULT 1")
        if "round" not in _column_names(conn, "claims"):
            conn.execute("ALTER TABLE claims ADD COLUMN round INTEGER NOT NULL DEFAULT 1")
        conn.commit()
    finally:
        conn.close()


def normalize(text: str) -> str:
    """特征类别/值统一去首尾空白后原样比较（大小写敏感）。"""
    return text.strip()


def count_never_published_matches(conn: sqlite3.Connection, claim_id: int) -> int:
    """认领特征中，与失物特征同类别同值、且该类别从未公开过的类别数。"""
    row = conn.execute(
        """
        SELECT COUNT(*) AS n
        FROM claim_features cf
        JOIN features f
          ON f.item_id = (SELECT item_id FROM claims WHERE id = ?)
         AND f.category = cf.category
         AND f.value = cf.value
         AND f.ever_published = 0
        WHERE cf.claim_id = ?
        """,
        (claim_id, claim_id),
    ).fetchone()
    return int(row["n"])


def is_eligible(matched: int) -> bool:
    return matched >= REQUIRED_MATCHED_CATEGORIES


def public_feature_rows(conn: sqlite3.Connection, item_id: int) -> Iterable[sqlite3.Row]:
    return conn.execute(
        "SELECT category, value FROM features WHERE item_id = ? AND is_public = 1 "
        "ORDER BY category",
        (item_id,),
    ).fetchall()
