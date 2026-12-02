"""SQLite 连接管理与建表。

裁决规则（与 matching.py 对应）：
- 一条路线由有序的控制站站号构成，允许同一站号重复出现（重过同站）。
- 指卡/备份读数各带编号、站号、发令后秒数；多余的读数可跳过不用。
- 按路线认定的每一次过站必须引用不同的读数，且时间严格递增。
- 每卡只能确认一次（verdict 中每卡至多一条 confirmed 记录）。
"""
import os
import sqlite3

from flask import Flask, current_app, g


SCHEMA = """
CREATE TABLE IF NOT EXISTS course_control (
    position INTEGER PRIMARY KEY,   -- 站次，从 1 开始
    station  TEXT NOT NULL          -- 站号（字符串，兼容数字/字母代码）
);

CREATE TABLE IF NOT EXISTS card (
    card_no      TEXT PRIMARY KEY,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS reading (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no     TEXT NOT NULL,
    source      TEXT NOT NULL CHECK (source IN ('card', 'backup')),
    seq_no      INTEGER NOT NULL,           -- 编号（该来源下的录入序号）
    station     TEXT NOT NULL,
    seconds     INTEGER NOT NULL,           -- 发令后的秒数
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (card_no) REFERENCES card(card_no)
);

-- 同一卡、同一来源内编号唯一
CREATE UNIQUE INDEX IF NOT EXISTS uq_reading_source_seq
    ON reading(card_no, source, seq_no);

CREATE TABLE IF NOT EXISTS verdict (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no          TEXT NOT NULL UNIQUE,  -- 每卡只能确认一次
    selected_backup_id INTEGER,             -- 使用的备份读数，纯指卡为 NULL
    filled_position  INTEGER,               -- 备份补在哪个站次
    assignment_json  TEXT NOT NULL,         -- 各站次 -> 读数的完整认定
    confirmed_at     TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (card_no) REFERENCES card(card_no)
);

CREATE TABLE IF NOT EXISTS adjudication_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no     TEXT NOT NULL,
    action      TEXT NOT NULL,              -- confirm / reject
    reason      TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        path = current_app.config["DATABASE"]
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        g.db = conn
    return g.db


def close_db(exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(app: Flask) -> None:
    app.teardown_appcontext(close_db)
    with app.app_context():
        db = get_db()
        db.executescript(SCHEMA)
        db.commit()
