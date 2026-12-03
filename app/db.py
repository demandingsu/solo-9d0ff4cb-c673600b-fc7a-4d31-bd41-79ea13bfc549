"""SQLite 数据访问层。

写操作统一走 BEGIN IMMEDIATE 事务：两页同时记分/改判时，
第二个请求会阻塞到第一个提交，再按提交后的赛况核对，
从而保证“每次叫号只收一笔”。
"""

from __future__ import annotations

import sqlite3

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
    db.execute("DELETE FROM attempt")
    db.execute("DELETE FROM athlete")
    db.execute("DELETE FROM height")
    _reset_autoincrement(db)


def _reset_autoincrement(db):
    # DELETE 不重置 AUTOINCREMENT，清 sqlite_sequence 让笔号/编号从 1 重新开始
    db.execute(
        "DELETE FROM sqlite_sequence WHERE name IN ('attempt','athlete','height')"
    )
