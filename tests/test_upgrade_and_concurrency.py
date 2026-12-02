"""升级旧数据卷 + 并发交错 + 并发写不互相阻塞 的回归测试。

旧数据卷模拟：先按修复前的建表语句建库并写入历史裁决，
再用当前版本的 create_app 打开同一个文件，验证：
- 旧表结构被幂等升级（course_state 与 verdict 新列补齐）；
- 升级前已确认的卡按“确认当时”的站序查阅，而不是现行路线；
- 升级后新确认仍按现行路线版本。
"""
import json
import os
import sqlite3
import tempfile
import threading

import pytest

from app import create_app
from app.db import get_db
from app.matching import finger_only_match

# 修复前（提交基线）的建表语句，用于造旧库
LEGACY_SCHEMA = """
CREATE TABLE course_control (
    position INTEGER PRIMARY KEY,
    station  TEXT NOT NULL
);
CREATE TABLE card (
    card_no    TEXT PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE reading (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no    TEXT NOT NULL,
    source     TEXT NOT NULL CHECK (source IN ('card', 'backup')),
    seq_no     INTEGER NOT NULL,
    station    TEXT NOT NULL,
    seconds    INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (card_no) REFERENCES card(card_no)
);
CREATE UNIQUE INDEX uq_reading_source_seq ON reading(card_no, source, seq_no);
CREATE TABLE verdict (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no            TEXT NOT NULL UNIQUE,
    selected_backup_id INTEGER,
    filled_position    INTEGER,
    assignment_json    TEXT NOT NULL,
    confirmed_at       TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (card_no) REFERENCES card(card_no)
);
CREATE TABLE adjudication_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no    TEXT NOT NULL,
    action     TEXT NOT NULL,
    reason     TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

ROUTE_LEGACY = ["31", "32", "31", "33"]


def build_legacy_db(path: str) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.executemany(
        "INSERT INTO course_control (position, station) VALUES (?, ?)",
        list(enumerate(ROUTE_LEGACY, start=1)),
    )
    conn.executemany(
        "INSERT INTO card (card_no) VALUES (?)", [("old1",), ("old2",), ("new1",)]
    )

    def add_readings(card_no, source, rows):
        for seq, (station, seconds) in enumerate(rows, start=1):
            conn.execute(
                "INSERT INTO reading (card_no, source, seq_no, station, seconds) "
                "VALUES (?, ?, ?, ?, ?)",
                (card_no, source, seq, station, seconds),
            )

    # old1：纯指卡，末站 33
    add_readings("old1", "card", [("31", 20), ("32", 40), ("31", 60), ("33", 80)])
    # old2：备份补第 3 站次，末站 33
    add_readings("old2", "card", [("31", 20), ("32", 40), ("33", 80)])
    add_readings("old2", "backup", [("31", 55)])

    def reading(rid, source, seq, station, seconds):
        return {"id": rid, "source": source, "seq_no": seq,
                "station": station, "seconds": seconds}

    assignment1 = finger_only_match(ROUTE_LEGACY, [
        reading(1, "card", 1, "31", 20), reading(2, "card", 2, "32", 40),
        reading(3, "card", 3, "31", 60), reading(4, "card", 4, "33", 80),
    ])
    assignment2 = [
        reading(5, "card", 1, "31", 20), reading(6, "card", 2, "32", 40),
        reading(8, "backup", 1, "31", 55), reading(7, "card", 3, "33", 80),
    ]
    conn.execute(
        "INSERT INTO verdict (card_no, selected_backup_id, filled_position, assignment_json) "
        "VALUES ('old1', NULL, NULL, ?)", (json.dumps(assignment1),),
    )
    conn.execute(
        "INSERT INTO verdict (card_no, selected_backup_id, filled_position, assignment_json) "
        "VALUES ('old2', 8, 3, ?)", (json.dumps(assignment2),),
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def legacy_app():
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "legacy.db")
    build_legacy_db(path)
    app = create_app(db_path=path)
    app.config["TESTING"] = True
    with app.app_context():
        yield app, path


def test_legacy_volume_upgraded_in_place(legacy_app):
    app, path = legacy_app
    with app.app_context():
        db = get_db()
        cols = {r["name"] for r in db.execute("PRAGMA table_info(verdict)").fetchall()}
        assert {"course_json", "course_version"} <= cols
        state = db.execute("SELECT * FROM course_state WHERE id = 1").fetchone()
        assert state is not None and state["version"] == 0
        # 旧裁决被回填为确认当时的站序快照（末站 33）
        for card_no in ("old1", "old2"):
            row = db.execute(
                "SELECT course_json FROM verdict WHERE card_no = ?", (card_no,)
            ).fetchone()
            assert json.loads(row["course_json"]) == ROUTE_LEGACY
        # 历史读数、裁决、日志原样保留
        assert db.execute("SELECT COUNT(*) c FROM reading").fetchone()["c"] == 8


def test_legacy_verdicts_keep_their_route_after_course_change(legacy_app):
    app, _ = legacy_app
    client = app.test_client()
    # 换线：末站 33 -> 34
    client.post("/course", data={"stations": "31 32 31 34"}, follow_redirects=True)
    with app.app_context():
        assert get_db().execute(
            "SELECT version FROM course_state"
        ).fetchone()["version"] == 1

    for card_no in ("old1", "old2"):
        detail = client.get(f"/cards/{card_no}").data.decode()
        verdict = client.get(f"/cards/{card_no}/verdict").data.decode()
        # 升级前已确认的卡按确认当时的站序（末站 33）展示
        assert "<td>33</td>" in detail
        assert "<td>34</td>" not in detail
        assert "<td>33</td>" in verdict
        assert "<td>34</td>" not in verdict
        assert "确认时" in detail and "确认时" in verdict


def test_legacy_verdict_backup_position_unchanged(legacy_app):
    app, _ = legacy_app
    client = app.test_client()
    client.post("/course", data={"stations": "31 32 31 34"}, follow_redirects=True)
    text = client.get("/cards/old2/verdict").data.decode()
    assert "补在第 <b>3</b> 站次" in text
    assert "备份站号 31" in client.get("/").data.decode()


def test_new_confirmation_after_upgrade_uses_current_route(legacy_app):
    app, _ = legacy_app
    client = app.test_client()
    client.post("/course", data={"stations": "31 32 31 34"}, follow_redirects=True)
    client.post("/cards/new1/readings", data={
        "source": "card", "bulk": "31 20\n32 40\n31 60\n34 80",
    }, follow_redirects=True)
    client.post("/role/referee")
    version = int(client.get("/cards/new1").data.decode().split(
        'name="course_version" value="'
    )[1].split('"')[0])
    rv = client.post("/cards/new1/adjudicate",
                     data={"course_version": version}, follow_redirects=True)
    assert "确认成功".encode() in rv.data
    text = client.get("/cards/new1/verdict").data.decode()
    assert "<td>34</td>" in text
    with app.app_context():
        row = get_db().execute(
            "SELECT course_json, course_version FROM verdict WHERE card_no='new1'"
        ).fetchone()
    assert json.loads(row["course_json"]) == ["31", "32", "31", "34"]
    assert row["course_version"] == 1


def test_reopening_same_legacy_volume_is_idempotent(legacy_app):
    """重复启动（容器重建）不应重复迁移或改动数据。"""
    app, path = legacy_app
    create_app(db_path=path)
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) c FROM course_state").fetchone()["c"] == 1
        assert db.execute("SELECT COUNT(*) c FROM verdict").fetchone()["c"] == 2
        cols = {r["name"] for r in db.execute("PRAGMA table_info(verdict)").fetchall()}
        assert {"course_json", "course_version"} <= cols


# ---------- 并发 ----------

def _direct_confirm(app, card_no, version):
    """绕过页面，直接在独立连接上模拟“另一个请求”的确认提交。"""
    with app.app_context():
        db = get_db()
        route = [r["station"] for r in db.execute(
            "SELECT station FROM course_control ORDER BY position"
        ).fetchall()]
        readings = [dict(r) for r in db.execute(
            "SELECT * FROM reading WHERE card_no=? AND source='card'", (card_no,)
        ).fetchall()]
        assignment = finger_only_match(route, readings)
        if assignment is None:
            return "no-assignment"
        try:
            db.execute(
                "INSERT INTO verdict (card_no, selected_backup_id, filled_position, "
                "assignment_json, course_json, course_version) VALUES (?, NULL, NULL, ?, ?, ?)",
                (card_no, json.dumps(assignment), json.dumps(route), version),
            )
            db.commit()
        except sqlite3.IntegrityError:
            return "already-confirmed"
        return "confirmed"


def test_course_swap_and_confirm_interleaved(tmp_path):
    """换线与确认并发：旧页确认要么先入账（快照旧路线），要么被换线挡下。

    两个真实连接、真实 SQLite 文件并发起跑，重复多轮以覆盖两种先后。

    说明：这里确认用“带 version 的直连写入”模拟路由内的事务，如果换线先提交，
    确认必须看到新版本而不能把旧站序写进 verdict。
    """
    path = os.path.join(str(tmp_path), "race.db")
    app = create_app(db_path=path)
    app.config["TESTING"] = True

    for round_no in range(10):
        with app.app_context():
            db = get_db()
            db.executescript(
                "DELETE FROM verdict; DELETE FROM reading; DELETE FROM card; "
                "DELETE FROM course_control; DELETE FROM adjudication_log;"
            )
            db.execute("UPDATE course_state SET version = 0 WHERE id = 1")
            db.executemany(
                "INSERT INTO course_control (position, station) VALUES (?, ?)",
                [(1, "31"), (2, "32"), (3, "31"), (4, "33")],
            )
            db.execute("INSERT INTO card (card_no) VALUES ('race1')")
            db.execute(
                "INSERT INTO reading (card_no, source, seq_no, station, seconds) "
                "VALUES ('race1','card',1,'31',20)"
            )
            db.execute(
                "INSERT INTO reading (card_no, source, seq_no, station, seconds) "
                "VALUES ('race1','card',2,'32',40)"
            )
            db.execute(
                "INSERT INTO reading (card_no, source, seq_no, station, seconds) "
                "VALUES ('race1','card',3,'31',60)"
            )
            db.execute(
                "INSERT INTO reading (card_no, source, seq_no, station, seconds) "
                "VALUES ('race1','card',4,'33',80)"
            )
            db.commit()

        results = []
        barrier = threading.Barrier(2)

        def do_confirm():
            barrier.wait()
            results.append(("confirm", _direct_confirm(app, "race1", 0)))

        def do_swap():
            barrier.wait()
            cl = app.test_client()
            cl.post("/course", data={"stations": "31 32 31 34"})
            results.append(("swap", "done"))

        t1 = threading.Thread(target=do_confirm)
        t2 = threading.Thread(target=do_swap)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        outcome = dict(results)["confirm"]
        with app.app_context():
            db = get_db()
            rows = db.execute(
                "SELECT course_json, course_version FROM verdict "
                "WHERE card_no='race1'"
            ).fetchall()
            version = db.execute(
                "SELECT version FROM course_state"
            ).fetchone()["version"]
        assert outcome in ("confirmed", "already-confirmed")
        assert len(rows) <= 1
        assert version == 1  # 换线一定入库
        if rows:
            # 确认若先入库，快照为旧路线且版本为 0；随后换线不改写历史裁决
            assert json.loads(rows[0]["course_json"]) == ["31", "32", "31", "33"]
            assert rows[0]["course_version"] == 0
            assert outcome == "confirmed"
        else:
            assert outcome == "already-confirmed"


def test_writes_do_not_fail_under_concurrent_load(tmp_path):
    """多线程同时确认不同卡 + 并发原样保存路线 + 补录：不应出现 database is locked。

    原样保存同一路线不推进版本，因此不会有“旧页过期”干扰；
    本用例只验证写事务串行化后每个请求都能完成，确认与日志一一对应。
    """
    path = os.path.join(str(tmp_path), "load.db")
    app = create_app(db_path=path)
    app.config["TESTING"] = True
    c = app.test_client()
    c.post("/course", data={"stations": "31"})
    cards = [f"load{i}" for i in range(8)]
    for card_no in cards:
        c.post("/cards", data={"card_no": card_no})
        c.post(f"/cards/{card_no}/readings",
               data={"source": "card", "station": "31", "seconds": "10"})

    errors = []

    def confirm(i):
        try:
            cl = app.test_client()
            cl.post("/role/referee")
            cl.get(f"/cards/{cards[i]}")
            cl.post(f"/cards/{cards[i]}/adjudicate",
                    data={"course_version": 1}, follow_redirects=True)
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    def resave(i):
        try:
            cl = app.test_client()
            cl.post("/course", data={"stations": "31"})
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    def append(i):
        try:
            cl = app.test_client()
            cl.post(f"/cards/{cards[i]}/readings",
                    data={"source": "backup", "station": "31", "seconds": "5"})
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=confirm, args=(i,)) for i in range(len(cards))]
    threads += [threading.Thread(target=resave, args=(i,)) for i in range(6)]
    threads += [threading.Thread(target=append, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with app.app_context():
        db = get_db()
        confirmed = db.execute(
            "SELECT COUNT(*) c FROM verdict WHERE card_no LIKE 'load%'"
        ).fetchone()["c"]
        assert confirmed == len(cards)
        assert db.execute(
            "SELECT COUNT(*) c FROM adjudication_log WHERE action='confirm'"
        ).fetchone()["c"] == confirmed
        assert db.execute(
            "SELECT version FROM course_state"
        ).fetchone()["version"] == 1
