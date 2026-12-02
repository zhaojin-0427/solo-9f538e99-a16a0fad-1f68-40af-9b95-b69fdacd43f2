"""裁决算法单元测试（不依赖 Flask/数据库）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.matching import (  # noqa: E402
    backup_suggestions, finger_only_match, full_assignment, skipped_readings,
)


def r(rid, source, seq, station, seconds):
    return {"id": rid, "source": source, "seq_no": seq,
            "station": station, "seconds": seconds}


# 路线 31 -> 32 -> 31（重过同站）-> 33
ROUTE = ["31", "32", "31", "33"]


def test_finger_match_basic_and_skips_extra():
    # 多出两条无关读数，应被跳过
    cards = [
        r(1, "card", 1, "99", 10),
        r(2, "card", 2, "31", 20),
        r(3, "card", 3, "32", 40),
        r(4, "card", 4, "88", 50),
        r(5, "card", 5, "31", 60),
        r(6, "card", 6, "33", 80),
    ]
    got = finger_only_match(ROUTE, cards)
    assert got is not None
    assert [x["id"] for x in got] == [2, 3, 5, 6]
    assert skipped_readings(ROUTE, cards, [], got) and \
        {x["id"] for x in skipped_readings(ROUTE, cards, [], got)} == {1, 4}


def test_finger_match_strictly_increasing_seconds():
    # 同秒的 32 不能用于站次 2（与 31 同为 t=20，不严格递增）
    cards = [r(1, "card", 1, "31", 20), r(2, "card", 2, "32", 20),
             r(3, "card", 3, "31", 60), r(4, "card", 4, "33", 80)]
    assert finger_only_match(ROUTE, cards) is None


def test_repeated_station_requires_distinct_readings():
    # 只有一个 31 读数，无法覆盖两个 31 站次
    cards = [r(1, "card", 1, "31", 20), r(2, "card", 2, "32", 40),
             r(3, "card", 3, "33", 80)]
    assert finger_only_match(ROUTE, cards) is None


def test_unsorted_input_is_handled():
    # 录入顺序混乱，算法按秒数排序后仍能匹配
    cards = [
        r(6, "card", 6, "33", 80), r(3, "card", 3, "32", 40),
        r(5, "card", 5, "31", 60), r(2, "card", 2, "31", 20),
    ]
    got = finger_only_match(ROUTE, cards)
    assert [x["id"] for x in got] == [2, 3, 5, 6]


def test_backup_suggestion_fills_gap():
    # 指卡缺站次 3 的 31；备份 b 能补
    cards = [r(1, "card", 1, "31", 20), r(2, "card", 2, "32", 40),
             r(3, "card", 3, "33", 80)]
    backups = [r(10, "backup", 1, "31", 55), r(11, "backup", 2, "33", 90)]
    sug = backup_suggestions(ROUTE, cards, backups)
    assert len(sug) == 1
    assert sug[0]["backup"]["id"] == 10
    assert sug[0]["position"] == 3
    assignment = full_assignment(ROUTE, cards, backups[0], 3)
    assert [x["id"] for x in assignment] == [1, 2, 10, 3]


def test_backup_wrong_time_window_not_suggested():
    # 备份 31 时间太晚（在 33 之后），无法补站次 3
    cards = [r(1, "card", 1, "31", 20), r(2, "card", 2, "32", 40),
             r(3, "card", 3, "33", 80)]
    backups = [r(10, "backup", 1, "31", 95)]
    assert backup_suggestions(ROUTE, cards, backups) == []
    assert full_assignment(ROUTE, cards, backups[0], 3) is None


def test_backup_equal_seconds_rejected():
    # 备份与相邻指卡读数同秒 -> 时间不严格递增
    cards = [r(1, "card", 1, "31", 20), r(2, "card", 2, "32", 40),
             r(3, "card", 3, "33", 80)]
    backups = [r(10, "backup", 1, "31", 40)]
    assert backup_suggestions(ROUTE, cards, backups) == []


def test_no_suggestion_when_finger_already_enough():
    cards = [r(1, "card", 1, "31", 20), r(2, "card", 2, "32", 40),
             r(3, "card", 3, "31", 60), r(4, "card", 4, "33", 80)]
    backups = [r(10, "backup", 1, "31", 55)]
    assert backup_suggestions(ROUTE, cards, backups) == []


def test_backup_can_fill_multiple_positions_listed_separately():
    # 指卡只有一个 31（站次1），备份 31 可补站次 3；
    # 同时构造另一条备份验证不同站次分行
    cards = [r(1, "card", 1, "31", 20), r(2, "card", 2, "32", 40),
             r(3, "card", 3, "33", 80)]
    backups = [r(10, "backup", 1, "31", 55), r(11, "backup", 2, "31", 70)]
    sug = backup_suggestions(ROUTE, cards, backups)
    assert {(s["backup"]["id"], s["position"]) for s in sug} == {(10, 3), (11, 3)}


def test_backup_first_position():
    # 备份补站次 1：不需要前缀
    cards = [r(1, "card", 1, "32", 40), r(2, "card", 2, "31", 60),
             r(3, "card", 3, "33", 80)]
    backups = [r(10, "backup", 1, "31", 15)]
    sug = backup_suggestions(ROUTE, cards, backups)
    assert [(s["backup"]["id"], s["position"]) for s in sug] == [(10, 1)]
    assignment = full_assignment(ROUTE, cards, backups[0], 1)
    assert [x["id"] for x in assignment] == [10, 1, 2, 3]


def test_backup_last_position():
    cards = [r(1, "card", 1, "31", 20), r(2, "card", 2, "32", 40),
             r(3, "card", 3, "31", 60)]
    backups = [r(10, "backup", 1, "33", 75)]
    sug = backup_suggestions(ROUTE, cards, backups)
    assert [(s["backup"]["id"], s["position"]) for s in sug] == [(10, 4)]


def test_full_assignment_station_mismatch():
    cards = [r(1, "card", 1, "31", 20)]
    bad = r(10, "backup", 1, "32", 30)
    assert full_assignment(ROUTE, cards, bad, 1) is None  # 站次1要求31
    assert full_assignment(ROUTE, cards, bad, 5) is None  # 站次越界
