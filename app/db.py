"""SQLite 数据访问层。

写操作统一走 BEGIN IMMEDIATE 事务：两页同时记分/改判时，
第二个请求会阻塞到第一个提交，再按提交后的赛况核对，
从而保证“每次叫号只收一笔”。
"""

from __future__ import annotations

import sqlite3
import uuid

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS athlete (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    ord  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS height (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    value REAL NOT NULL,
    ord   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS attempt (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    athlete_id INTEGER NOT NULL REFERENCES athlete(id),
    height_id  INTEGER NOT NULL REFERENCES height(id),
    result     TEXT NOT NULL CHECK (result IN ('clear', 'fail', 'pass'))
);
-- 每场比赛一个随机令牌：清空重开后令牌轮换，
-- 上一场页面里迟到的录像上传凭旧令牌会被拒绝（即使新场已有相同笔号）。
CREATE TABLE IF NOT EXISTS meet_meta (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    meet_uuid  TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- 每笔试跳当前生效的录像（一个场次内一笔最多一条，换片即更新指向）。
CREATE TABLE IF NOT EXISTS attempt_video (
    meet_uuid   TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    file_name   TEXT NOT NULL,
    orig_name   TEXT,
    size        INTEGER NOT NULL,
    sha256      TEXT,
    uploaded_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (meet_uuid, seq)
);
"""


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(
            current_app.config["DATABASE"],
            timeout=30,
            isolation_level=None,  # 手动管理事务
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        g.db = conn
    return g.db


def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(app):
    with app.app_context():
        db = get_db()
        db.executescript(SCHEMA)
        ensure_meet_uuid(db)


def ensure_meet_uuid(db):
    """确保当前场次令牌存在（新库首次启动时生成），返回令牌。

    gunicorn 多 worker 可能在全新卷上同时首启，两个进程都可能走到插入，
    故对主键冲突做一次回查，保证拿到同一条令牌。
    """
    row = db.execute("SELECT meet_uuid FROM meet_meta WHERE id = 1").fetchone()
    if row is not None:
        return row["meet_uuid"]
    mu = uuid.uuid4().hex
    try:
        db.execute(
            "INSERT INTO meet_meta(id, meet_uuid) VALUES (1, ?)", (mu,)
        )
    except sqlite3.IntegrityError:
        row = db.execute("SELECT meet_uuid FROM meet_meta WHERE id = 1").fetchone()
        return row["meet_uuid"]
    return mu


def get_meet_uuid(db):
    row = db.execute("SELECT meet_uuid FROM meet_meta WHERE id = 1").fetchone()
    return row["meet_uuid"] if row is not None else ensure_meet_uuid(db)


def rotate_meet_uuid(db):
    """清空重开时调用：轮换场次令牌并清掉旧场录像索引（须在写事务内）。"""
    new_uuid = uuid.uuid4().hex
    db.execute("DELETE FROM meet_meta WHERE id = 1")
    db.execute(
        "INSERT INTO meet_meta(id, meet_uuid, started_at) "
        "VALUES (1, ?, datetime('now'))",
        (new_uuid,),
    )
    db.execute("DELETE FROM attempt_video")
    return new_uuid


def load_videos(db, meet_uuid):
    """返回 {seq: video_row_dict}，仅当前场次。"""
    return {
        r["seq"]: dict(r)
        for r in db.execute(
            "SELECT meet_uuid, seq, file_name, orig_name, size, sha256, "
            "uploaded_at FROM attempt_video WHERE meet_uuid = ?",
            (meet_uuid,),
        )
    }


def get_video(db, meet_uuid, seq):
    row = db.execute(
        "SELECT meet_uuid, seq, file_name, orig_name, size, sha256, uploaded_at "
        "FROM attempt_video WHERE meet_uuid = ? AND seq = ?",
        (meet_uuid, seq),
    ).fetchone()
    return dict(row) if row is not None else None


def upsert_video(db, meet_uuid, seq, file_name, orig_name, size, sha256):
    """登记/替换某笔试跳当前生效的录像指针（调用方已持写事务）。"""
    db.execute(
        "INSERT INTO attempt_video"
        "(meet_uuid, seq, file_name, orig_name, size, sha256, uploaded_at) "
        "VALUES (?, ?, ?, ?, ?, ?, datetime('now')) "
        "ON CONFLICT(meet_uuid, seq) DO UPDATE SET "
        "file_name = excluded.file_name, orig_name = excluded.orig_name, "
        "size = excluded.size, sha256 = excluded.sha256, "
        "uploaded_at = datetime('now')",
        (meet_uuid, seq, file_name, orig_name, size, sha256),
    )


def begin_immediate():
    """开启写事务，必要时等待其它写者释放锁。"""
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    return db


def load_athletes(db):
    return [dict(r) for r in db.execute("SELECT * FROM athlete ORDER BY ord, id")]


def load_heights(db):
    return [dict(r) for r in db.execute("SELECT * FROM height ORDER BY ord, id")]


def load_attempts(db):
    return [
        dict(r)
        for r in db.execute(
            "SELECT seq, athlete_id, height_id, result FROM attempt ORDER BY seq"
        )
    ]


def replace_roster(db, names, height_values):
    """重置并写入新名单/高度（仅允许在无试跳记录时由路由层调用）。"""
    db.execute("DELETE FROM attempt")
    db.execute("DELETE FROM athlete")
    db.execute("DELETE FROM height")
    _reset_autoincrement(db)
    db.executemany(
        "INSERT INTO athlete(name, ord) VALUES (?, ?)",
        [(n, i) for i, n in enumerate(names)],
    )
    db.executemany(
        "INSERT INTO height(value, ord) VALUES (?, ?)",
        [(v, i) for i, v in enumerate(height_values)],
    )


def wipe_all(db):
    """清空全部比赛数据并轮换场次令牌。

    返回旧场次令牌，路由层在事务提交后据此删除旧场录像目录。
    调用方必须已开启 BEGIN IMMEDIATE。
    """
    old_uuid = get_meet_uuid(db)
    db.execute("DELETE FROM attempt")
    db.execute("DELETE FROM athlete")
    db.execute("DELETE FROM height")
    db.execute("DELETE FROM attempt_video")
    _reset_autoincrement(db)
    rotate_meet_uuid(db)
    return old_uuid


def _reset_autoincrement(db):
    # DELETE 不重置 AUTOINCREMENT，清 sqlite_sequence 让笔号/编号从 1 重新开始
    db.execute(
        "DELETE FROM sqlite_sequence WHERE name IN ('attempt','athlete','height')"
    )
