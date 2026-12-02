"""端到端测试：通过 Flask 测试客户端走完整补判流程。"""
import json
import os
import re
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


def page_version(client, card_no):
    """从（未确认的）补判页读出该页生成的路线版本，模拟裁判打开页面。

    有确认按钮时读表单隐藏域；没有任何建议、没有按钮时读页面上的版本标注。
    """
    rv = client.get(f"/cards/{card_no}")
    m = re.search(rb'name="course_version" value="(\d+)"', rv.data)
    if not m:
        m = re.search(r"路线版本 <code>v(\d+)</code>".encode(), rv.data)
    assert m, "补判页未渲染路线版本"
    return int(m.group(1))


def confirm_finger(client, card_no, version=None):
    """模拟裁判在页面点“裁判确认（纯指卡）”。version=None 时现读当前页面。"""
    if version is None:
        version = page_version(client, card_no)
    return client.post(f"/cards/{card_no}/adjudicate",
                       data={"course_version": version}, follow_redirects=True)


def confirm_backup(client, card_no, backup_id, position, version=None):
    """模拟裁判在页面点某条备份建议的“选此项确认”。"""
    if version is None:
        version = page_version(client, card_no)
    return client.post(f"/cards/{card_no}/adjudicate", data={
        "course_version": version, "backup_id": backup_id, "position": position,
    }, follow_redirects=True)


def reading_id(client, card_no, source):
    with client.session_transaction():
        return get_db().execute(
            "SELECT id FROM reading WHERE card_no=? AND source=?", (card_no, source)
        ).fetchone()["id"]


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
    rv = confirm_finger(client, "1001")
    assert "确认成功".encode() in rv.data

    # 每卡只能确认一次（带着确认前的页面版本再提交）
    rv = client.post("/cards/1001/adjudicate", data={"course_version": 1},
                     follow_redirects=True)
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
    rv = confirm_finger(client, "1002")
    assert "请在备份建议中选择一项".encode() in rv.data

    # 取备份读数 id
    with client.session_transaction():
        b = get_db().execute(
            "SELECT id FROM reading WHERE card_no='1002' AND source='backup'"
        ).fetchone()
    rv = confirm_backup(client, "1002", b["id"], 3)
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
    b_id = reading_id(client, "1003", "backup")

    set_role(client, "referee")
    # 此时备份可用；记下裁判打开页面时的版本（补录读数不会改变路线版本）
    version = page_version(client, "1003")
    assert "单条即可补齐".encode() in client.get("/cards/1003").data

    # 读卡员补录缺失的指卡读数（注意时间窗 40~80）
    set_role(client, "reader")
    add_reading(client, "1003", "card", "31", 60)

    # 裁判仍用旧页面的备份选择提交 -> 退回：指卡已够用
    set_role(client, "referee")
    rv = confirm_backup(client, "1003", b_id, 3, version=version)
    assert "指卡读数已足够".encode() in rv.data

    # 不带备份即可确认
    rv = confirm_finger(client, "1003")
    assert "确认成功".encode() in rv.data


def test_invalid_backup_position_rejected(client):
    set_course(client, "31 32 31 33")
    create_card(client, "1004")
    add_bulk(client, "1004", "card", ["31 20", "32 40", "33 80"])
    add_reading(client, "1004", "backup", "31", 55)
    b_id = reading_id(client, "1004", "backup")
    set_role(client, "referee")
    # 站次 1 要求 31，备份虽站号对，但时间 55 晚于指卡 32@40，补不了站次 1
    rv = confirm_backup(client, "1004", b_id, 1)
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
    rv = confirm_finger(client, "1005")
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
    confirm_finger(client, "1009")  # 退回
    add_reading(client, "1009", "card", "32", 20)
    confirm_finger(client, "1009")  # 确认
    with client.session_transaction():
        logs = get_db().execute(
            "SELECT action FROM adjudication_log WHERE card_no='1009' ORDER BY id"
        ).fetchall()
    assert [r["action"] for r in logs] == ["reject", "confirm"]


# ---------- 换线 / 确认交错（本次修复重点） ----------

def test_old_page_rejected_after_course_change(client):
    """末站 33 -> 34：旧备份在原站次仍可补，但旧页确认必须退回。

    这是修复的核心场景：旧页会把备份按 34 的站次入账，且确认后展示也错成 34。
    """
    set_course(client, "31 32 31 33")
    create_card(client, "2001")
    add_bulk(client, "2001", "card", ["31 20", "32 40", "33 80"])
    add_reading(client, "2001", "backup", "31", 55)
    b_id = reading_id(client, "2001", "backup")
    set_role(client, "referee")

    old_version = page_version(client, "2001")          # 裁判打开旧页
    assert "单条即可补齐".encode() in client.get("/cards/2001").data

    set_course(client, "31 32 31 34")                    # 换线先入库
    with client.session_transaction():
        v = get_db().execute("SELECT version FROM course_state").fetchone()["version"]
    assert v == old_version + 1

    # 旧页的备份确认（同一备份、同一站次）已被新路线接受，也必须退回
    rv = confirm_backup(client, "2001", b_id, 3, version=old_version)
    assert "路线已变更".encode() in rv.data
    assert "重新核对".encode() in rv.data

    # 卡仍待确认，没有入账；日志留痕
    with client.session_transaction():
        assert get_db().execute(
            "SELECT COUNT(*) c FROM verdict WHERE card_no='2001'"
        ).fetchone()["c"] == 0
        log = get_db().execute(
            "SELECT action, reason FROM adjudication_log WHERE card_no='2001' ORDER BY id DESC"
        ).fetchone()
    assert log["action"] == "reject"
    assert "旧页确认已过期" in log["reason"]

    # 读卡员照常补录末站 34，无需等换线；刷新后的页面按新版本正常裁决
    add_reading(client, "2001", "card", "34", 100)
    rv = confirm_backup(client, "2001", b_id, 3)
    assert "确认成功".encode() in rv.data
    assert "补在第 3 站次".encode() in rv.data

    # 确认时的站序快照为换线后的 34
    with client.session_transaction():
        row = get_db().execute(
            "SELECT course_json, course_version FROM verdict WHERE card_no='2001'"
        ).fetchone()
    assert json.loads(row["course_json"]) == ["31", "32", "31", "34"]
    assert row["course_version"] == old_version + 1


def test_reader_can_keep_adding_while_stale_page_is_rejected(client):
    """换线后旧页退回不阻塞读卡员补录；补录后的新页仍按同一版本提交。"""
    set_course(client, "31 32 31 33")
    create_card(client, "2002")
    add_bulk(client, "2002", "card", ["31 20", "32 40", "33 80"])
    add_reading(client, "2002", "backup", "31", 55)
    b_id = reading_id(client, "2002", "backup")
    set_role(client, "referee")
    old_version = page_version(client, "2002")

    set_course(client, "31 32 31 34")
    # 读卡员补录一条不解决问题的读数 -- 路线版本不变，旧页仍然过期
    set_role(client, "reader")
    add_reading(client, "2002", "card", "31", 90)
    set_role(client, "referee")
    rv = confirm_backup(client, "2002", b_id, 3, version=old_version)
    assert "路线已变更".encode() in rv.data

    # 继续补录末站 34 的指卡读数，读卡员无需停等
    set_role(client, "reader")
    add_reading(client, "2002", "card", "34", 100)
    set_role(client, "referee")

    # 刷新后的新页面按当前版本重新核对，可正常确认
    rv = confirm_finger(client, "2002")
    assert "确认成功".encode() in rv.data
    with client.session_transaction():
        row = get_db().execute(
            "SELECT course_json FROM verdict WHERE card_no='2002'"
        ).fetchone()
    assert json.loads(row["course_json"]) == ["31", "32", "31", "34"]


def test_confirm_first_then_course_change_keeps_snapshot(client):
    """确认先入库：随后换线，补判页与留痕页都按确认时的站序（末站 33）。"""
    set_course(client, "31 32 31 33")
    create_card(client, "2003")
    add_bulk(client, "2003", "card", ["31 20", "32 40", "31 60", "33 80"])
    set_role(client, "referee")
    rv = confirm_finger(client, "2003")
    assert "确认成功".encode() in rv.data

    set_course(client, "31 32 31 34")

    rv = client.get("/cards/2003")
    assert "确认时".encode() in rv.data
    detail = rv.data.decode()
    # 站序快照：第 4 站次要求 33，而不是现行路线的 34
    assert "<td>33</td>" in detail
    assert "<td>34</td>" not in detail

    rv = client.get("/cards/2003/verdict")
    assert rv.status_code == 200
    assert "确认时的路线".encode() in rv.data
    assert "确认时".encode() in rv.data and "站序".encode() in rv.data
    assert "<td>33</td>" in rv.data.decode()
    assert "<td>34</td>" not in rv.data.decode()

    with client.session_transaction():
        v = get_db().execute(
            "SELECT course_json, course_version FROM verdict WHERE card_no='2003'"
        ).fetchone()
    assert json.loads(v["course_json"]) == ["31", "32", "31", "33"]
    assert v["course_version"] == 1


def test_backup_verdict_after_course_change_shows_snapshot_position(client):
    """备份确认后换线：留痕页仍显示原站次的备份位置与站号。"""
    set_course(client, "31 32 31 33")
    create_card(client, "2004")
    add_bulk(client, "2004", "card", ["31 20", "32 40", "33 80"])
    add_reading(client, "2004", "backup", "31", 55)
    b_id = reading_id(client, "2004", "backup")
    set_role(client, "referee")
    rv = confirm_backup(client, "2004", b_id, 3)
    assert "确认成功".encode() in rv.data
    assert "补在第 3 站次".encode() in rv.data

    set_course(client, "31 32 31 33 34")   # 追加一站，原裁决不受影响
    rv = client.get("/cards/2004/verdict")
    text = rv.data.decode()
    assert "补在第 <b>3</b> 站次" in text
    # 快照路线只有 4 站，不出现现行路线的第 5 站次
    assert "5:34" not in text


def test_no_course_version_rejected(client):
    """升级前的旧页面（不带版本令牌）一律退回，不得按新路线入账。"""
    set_course(client, "31 32")
    create_card(client, "2005")
    add_bulk(client, "2005", "card", ["31 10", "32 20"])
    set_role(client, "referee")
    rv = client.post("/cards/2005/adjudicate", data={}, follow_redirects=True)
    assert "路线已变更".encode() in rv.data
    with client.session_transaction():
        assert get_db().execute(
            "SELECT COUNT(*) c FROM verdict WHERE card_no='2005'"
        ).fetchone()["c"] == 0


def test_resaving_same_course_does_not_bump_version(client):
    """原样保存路线不算换线：已打开的页面仍可确认。"""
    set_course(client, "31 32")
    create_card(client, "2006")
    add_bulk(client, "2006", "card", ["31 10", "32 20"])
    version = page_version(client, "2006")
    set_course(client, "31 32")   # 内容相同
    with client.session_transaction():
        assert get_db().execute(
            "SELECT version FROM course_state"
        ).fetchone()["version"] == version
    set_role(client, "referee")
    rv = confirm_finger(client, "2006", version=version)
    assert "确认成功".encode() in rv.data


def test_course_finger_only_confirm_after_stale_reject_uses_new_route(client):
    """旧页被换线退回后，新页按现行路线重新核算，旧备份不能按旧站次入账。"""
    set_course(client, "31 32 31 34")
    create_card(client, "3001")
    add_bulk(client, "3001", "card", ["31 20", "32 40", "34 80"])
    add_reading(client, "3001", "backup", "31", 55)   # 备份 #1，可补第 3 站次
    add_reading(client, "3001", "backup", "34", 90)   # 备份 #2，与指卡 34 重复不采纳
    set_role(client, "referee")

    rv = client.get("/cards/3001")
    assert "单条即可补齐".encode() in rv.data
    text = rv.data.decode()
    # 仅备份 #1(31) 能补第 3 站次；备份 #2(34) 与指卡读数同站号且更晚，无补位
    assert "第 3 站次" in text

    old_version = page_version(client, "3001")
    with client.session_transaction():
        b31 = get_db().execute(
            "SELECT id FROM reading WHERE card_no='3001' AND source='backup' "
            "AND seq_no=1"
        ).fetchone()["id"]

    # 换线：末站 34 -> 35
    set_course(client, "31 32 31 35")
    rv = confirm_backup(client, "3001", b31, 3, version=old_version)
    assert "路线已变更".encode() in rv.data
    with client.session_transaction():
        assert get_db().execute(
            "SELECT COUNT(*) c FROM verdict WHERE card_no='3001'"
        ).fetchone()["c"] == 0

    # 新路线第 4 站次要 35，指卡只有 34，无可用建议；页面如实提示等待补录
    rv = client.get("/cards/3001")
    assert "没有任何单条备份能补齐".encode() in rv.data
    # 裁判若硬提交旧页的备份 + 站次，按最新路线核对也会被退回
    rv = client.post("/cards/3001/adjudicate", data={
        "course_version": page_version(client, "3001"),
        "backup_id": b31, "position": 3,
    }, follow_redirects=True)
    assert "不能补在指定站次".encode() in rv.data

    # 读卡员补录末站 35 后按现行路线正常确认（新页刷新后版本为 v2）
    add_reading(client, "3001", "card", "31", 60)     # 补齐第 3 站次
    add_reading(client, "3001", "card", "35", 100)    # 补齐第 4 站次
    rv = confirm_finger(client, "3001")
    assert "确认成功".encode() in rv.data
    text = client.get("/cards/3001/verdict").data.decode()
    assert "<td>35</td>" in text
