"""SQLite 连接管理与建表。

裁决规则（与 matching.py 对应）：
- 一条路线由有序的控制站站号构成，允许同一站号重复出现（重过同站）。
- 指卡/备份读数各带编号、站号、发令后秒数；多余的读数可跳过不用。
- 按路线认定的每一次过站必须引用不同的读数，且时间严格递增。
- 每卡只能确认一次（verdict 中每卡至多一条 confirmed 记录）。
- 路线内容每变化一次就推进 course_state.version；补判页携带该版本，
  确认时版本不符即退回（换线后旧页面不再能入账）。
- 确认时把当时的路线与版本固化进 verdict（course_json / course_version），
  补判页与留痕页都按确认时的站序展示。
"""
import json
import os
import sqlite3
from contextlib import contextmanager

from flask import Flask, current_app, g


SCHEMA = """
CREATE TABLE IF NOT EXISTS course_control (
    position INTEGER PRIMARY KEY,   -- 站次，从 1 开始
    station  TEXT NOT NULL          -- 站号（字符串，兼容数字/字母代码）
);

-- 路线版本：每次路线内容真正变化时 +1。补判页携带版本，
-- 确认事务在写锁内比对，换线先入库后旧页提交即被识别为过期。
CREATE TABLE IF NOT EXISTS course_state (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    version    INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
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
    course_json      TEXT,                  -- 确认时的站号顺序（站序快照）
    course_version   INTEGER,               -- 确认时的路线版本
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

# 旧库升级：verdict 后加的两列。course_json 用裁决记录里的站号回填，
# 从而“升级前已确认的卡”也能按确认当时的站序查阅。
VERDICT_NEW_COLUMNS = (
    ("course_json", "TEXT"),
    ("course_version", "INTEGER"),
)


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        path = current_app.config["DATABASE"]
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        # timeout：并发时让后到的写事务等待前一个提交，而不是直接报 locked
        conn = sqlite3.connect(path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        g.db = conn
    return g.db


def close_db(exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _version_from_assignment(raw: str) -> list[str]:
    """从旧 assignment_json 取回确认时的站号顺序（无法解析时返回空）。"""
    try:
        assignment = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(assignment, list):
        return []
    return [r.get("station", "") for r in assignment if isinstance(r, dict)]


def _migrate(db: sqlite3.Connection) -> None:
    """幂等地补齐旧库结构并回填历史裁决的站序快照。"""
    db.execute(
        """CREATE TABLE IF NOT EXISTS course_state (
               id         INTEGER PRIMARY KEY CHECK (id = 1),
               version    INTEGER NOT NULL DEFAULT 0,
               updated_at TEXT NOT NULL DEFAULT (datetime('now'))
           )"""
    )
    db.execute(
        "INSERT OR IGNORE INTO course_state (id, version) VALUES (1, 0)"
    )

    existing = {row["name"] for row in db.execute("PRAGMA table_info(verdict)").fetchall()}
    for name, decl in VERDICT_NEW_COLUMNS:
        if name in existing:
            continue
        # SQLite 的 ALTER TABLE ADD COLUMN 不接受带默认值的非空列；这里本来就允许 NULL
        db.execute(f"ALTER TABLE verdict ADD COLUMN {name} {decl}")

    # 无论列是否刚加，都回填缺失的快照（幂等）：用旧 assignment_json 里
    # 已认定的站号还原“确认当时”的站序。
    rows = db.execute(
        "SELECT id, assignment_json FROM verdict WHERE course_json IS NULL"
    ).fetchall()
    for row in rows:
        snapshot = _version_from_assignment(row["assignment_json"])
        db.execute(
            "UPDATE verdict SET course_json = ? WHERE id = ?",
            (json.dumps(snapshot), row["id"]),
        )
    db.commit()


@contextmanager
def write_transaction(db: sqlite3.Connection):
    """拿到 SQLite 写锁再读-算-写，避免换线与确认并发交错时读到半旧状态。

    使用 BEGIN IMMEDIATE：进入即取写锁；块内抛出异常则整体回滚。
    注意块内不得调用 db.commit()（由本上下文统一提交）。
    """
    if db.in_transaction:
        raise RuntimeError("write_transaction 不能嵌套或用于已有事务的连接")
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    else:
        db.commit()


def init_db(app: Flask) -> None:
    app.teardown_appcontext(close_db)
    with app.app_context():
        db = get_db()
        db.executescript(SCHEMA)
        db.commit()
        _migrate(db)
