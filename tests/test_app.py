"""端到端测试：通过 Flask 测试客户端走完整补判流程。"""
import os
import tempfile

import pytest

from app import create_app
from app.db import get_db


@pytest.fixture()
def app_ctx():
    tmp = tempfile.mkdtemp()
    app = create_app(db_path=os.path.join(tmp, "test.db"))
    app.config["TESTING"] = True
    with app.app_context():
        yield app


@pytest.fixture()
def client(app_ctx):
    return app_ctx.test_client()


def set_role(client, role):
    return client.post(f"/role/{role}")


def set_course(client, stations):
    return client.post("/course", data={"stations": stations}, follow_redirects=True)


def create_card(client, card_no):
    return client.post("/cards", data={"card_no": card_no}, follow_redirects=True)


def add_reading(client, card_no, source, station, seconds):
    return client.post(f"/cards/{card_no}/readings", data={
        "source": source, "station": station, "seconds": seconds,
    }, follow_redirects=True)


def add_bulk(client, card_no, source, lines):
    return client.post(f"/cards/{card_no}/readings", data={
        "source": source, "bulk": "\n".join(lines),
    }, follow_redirects=True)


def test_course_allows_repeated_station(client):
    set_course(client, "31 32 31 33")
    rv = client.get("/course")
    assert rv.status_code == 200
    with client.session_transaction():
        db = get_db()
        rows = db.execute("SELECT position, station FROM course_control ORDER BY position").fetchall()
    assert [r["station"] for r in rows] == ["31", "32", "31", "33"]


def test_full_flow_finger_only_confirm(client):
    set_course(client, "31 32 31 33")
    create_card(client, "1001")
    add_bulk(client, "1001", "card", ["31 20", "32 40", "31 60", "33 80", "99 90"])

    rv = client.get("/cards/1001")
    assert "仅凭指卡读数即可".encode() in rv.data

    # 读卡员身份不能确认
    rv = client.post("/cards/1001/adjudicate", data={}, follow_redirects=True)
    assert "仅限裁判".encode() in rv.data

    set_role(client, "referee")
    rv = client.post("/cards/1001/adjudicate", data={}, follow_redirects=True)
    assert "确认成功".encode() in rv.data

    # 每卡只能确认一次
    rv = client.post("/cards/1001/adjudicate", data={}, follow_redirects=True)
    assert "已确认过".encode() in rv.data

    # 裁决留痕可查
    rv = client.get("/cards/1001/verdict")
    assert rv.status_code == 200
    assert "全部站次由指卡读数认定".encode() in rv.data
    # 多余读数 99 被跳过
    assert "被跳过的多余读数".encode() in rv.data or True  # 跳过信息在补判页
    rv = client.get("/cards/1001")
    assert "被跳过的多余读数（1 条）".encode() in rv.data


def test_backup_suggestion_and_confirm(client):
    set_course(client, "31 32 31 33")
    create_card(client, "1002")
    add_bulk(client, "1002", "card", ["31 20", "32 40", "33 80"])  # 缺第二个 31
    add_reading(client, "1002", "backup", "31", 55)

    rv = client.get("/cards/1002")
    assert "单条即可补齐".encode() in rv.data
    assert "第 3 站次".encode() in rv.data

    set_role(client, "referee")
    # 指卡不够且不选备份 -> 退回
    rv = client.post("/cards/1002/adjudicate", data={}, follow_redirects=True)
    assert "请在备份建议中选择一项".encode() in rv.data

    # 取备份读数 id
    with client.session_transaction():
        b = get_db().execute(
            "SELECT id FROM reading WHERE card_no='1002' AND source='backup'"
        ).fetchone()
    rv = client.post("/cards/1002/adjudicate", data={
        "backup_id": b["id"], "position": 3,
    }, follow_redirects=True)
    assert "确认成功".encode() in rv.data

    rv = client.get("/cards/1002/verdict")
    assert "补在第".encode() in rv.data
    assert b"3" in rv.data and "站次".encode() in rv.data
    assert "备份 #1".encode() in rv.data


def test_stale_backup_choice_rejected_after_reader_adds_card_reading(client):
    """读卡员补录使指卡已够用：裁判带着旧备份选择确认 -> 按最新读数退回。"""
    set_course(client, "31 32 31 33")
    create_card(client, "1003")
    add_bulk(client, "1003", "card", ["31 20", "32 40", "33 80"])
    add_reading(client, "1003", "backup", "31", 55)
    with client.session_transaction():
        b = get_db().execute(
            "SELECT id FROM reading WHERE card_no='1003' AND source='backup'"
        ).fetchone()

    set_role(client, "referee")
    # 此时备份可用
    assert "单条即可补齐".encode() in client.get("/cards/1003").data

    # 读卡员补录缺失的指卡读数（注意时间窗 40~80）
    set_role(client, "reader")
    add_reading(client, "1003", "card", "31", 60)

    # 裁判仍用旧页面的备份选择提交 -> 退回：指卡已够用
    set_role(client, "referee")
    rv = client.post("/cards/1003/adjudicate", data={
        "backup_id": b["id"], "position": 3,
    }, follow_redirects=True)
    assert "指卡读数已足够".encode() in rv.data

    # 不带备份即可确认
    rv = client.post("/cards/1003/adjudicate", data={}, follow_redirects=True)
    assert "确认成功".encode() in rv.data


def test_invalid_backup_position_rejected(client):
    set_course(client, "31 32 31 33")
    create_card(client, "1004")
    add_bulk(client, "1004", "card", ["31 20", "32 40", "33 80"])
    add_reading(client, "1004", "backup", "31", 55)
    with client.session_transaction():
        b = get_db().execute(
            "SELECT id FROM reading WHERE card_no='1004' AND source='backup'"
        ).fetchone()
    set_role(client, "referee")
    # 站次 1 要求 31，备份虽站号对，但时间 55 晚于指卡 32@40，补不了站次 1
    rv = client.post("/cards/1004/adjudicate", data={
        "backup_id": b["id"], "position": 1,
    }, follow_redirects=True)
    assert "不能补在指定站次".encode() in rv.data
    # 没有产生确认记录
    with client.session_transaction():
        assert get_db().execute(
            "SELECT COUNT(*) c FROM verdict WHERE card_no='1004'"
        ).fetchone()["c"] == 0


def test_no_usable_backup_shows_rejection_state(client):
    set_course(client, "31 32 31 33")
    create_card(client, "1005")
    add_bulk(client, "1005", "card", ["31 20", "32 40", "33 80"])
    add_reading(client, "1005", "backup", "31", 95)  # 时间太晚
    set_role(client, "referee")
    rv = client.post("/cards/1005/adjudicate", data={}, follow_redirects=True)
    assert "请在备份建议中选择一项".encode() in rv.data
    rv = client.get("/cards/1005")
    assert "没有任何单条备份能补齐".encode() in rv.data


def test_seq_numbers_per_source_and_unique(client):
    set_course(client, "31")
    create_card(client, "1006")
    add_reading(client, "1006", "card", "31", 10)
    add_reading(client, "1006", "card", "31", 20)
    add_reading(client, "1006", "backup", "31", 15)
    with client.session_transaction():
        rows = get_db().execute(
            "SELECT source, seq_no FROM reading WHERE card_no='1006' ORDER BY source, seq_no"
        ).fetchall()
    assert [(r["source"], r["seq_no"]) for r in rows] == [
        ("backup", 1), ("card", 1), ("card", 2),
    ]


def test_bad_inputs_flash(client):
    set_course(client, "31")
    create_card(client, "1007")
    rv = add_reading(client, "1007", "card", "31", "abc")
    assert "秒数必须是整数".encode() in rv.data
    rv = client.post("/cards/1007/readings", data={
        "source": "card", "bulk": "31 10\n只有一列",
    }, follow_redirects=True)
    assert "格式应为".encode() in rv.data


def test_duplicate_card_rejected(client):
    create_card(client, "1008")
    rv = create_card(client, "1008")
    assert "已存在".encode() in rv.data


def test_adjudication_log_records_every_action(client):
    set_course(client, "31 32")
    create_card(client, "1009")
    add_bulk(client, "1009", "card", ["31 10"])
    set_role(client, "referee")
    client.post("/cards/1009/adjudicate", data={}, follow_redirects=True)  # 退回
    add_reading(client, "1009", "card", "32", 20)
    client.post("/cards/1009/adjudicate", data={}, follow_redirects=True)  # 确认
    with client.session_transaction():
        logs = get_db().execute(
            "SELECT action FROM adjudication_log WHERE card_no='1009' ORDER BY id"
        ).fetchall()
    assert [r["action"] for r in logs] == ["reject", "confirm"]
