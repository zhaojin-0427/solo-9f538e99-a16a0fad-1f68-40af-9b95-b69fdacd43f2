import json
import sqlite3
from functools import wraps

from flask import (
    Blueprint, abort, flash, redirect, render_template, request, session, url_for,
)

from .db import get_db, write_transaction
from .matching import (
    backup_suggestions, finger_only_match, full_assignment, skipped_readings,
)

bp = Blueprint("main", __name__)

ROLES = {"reader": "读卡员", "referee": "裁判"}
STALE_PAGE_MESSAGE = (
    "退回：路线已变更，你页面上的核对结果已过期。"
    "请刷新补判页，按最新站序重新核对后再确认；该卡仍待确认。"
)


def current_role() -> str:
    return session.get("role", "reader")


def referee_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_role() != "referee":
            flash("该操作仅限裁判：请先在右上角切换到“裁判”身份。", "error")
            return redirect(url_for("main.card_detail", card_no=kwargs.get("card_no")))
        return view(*args, **kwargs)
    return wrapped


# ---------- 小工具 ----------

def get_route() -> list[str]:
    return [r["station"] for r in get_db()
            .execute("SELECT station FROM course_control ORDER BY position").fetchall()]


def get_route_version(db=None) -> int:
    row = (db or get_db()).execute(
        "SELECT version FROM course_state WHERE id = 1"
    ).fetchone()
    return row["version"] if row else 0


def get_card(card_no: str):
    card = get_db().execute("SELECT * FROM card WHERE card_no = ?", (card_no,)).fetchone()
    if card is None:
        abort(404)
    return card


def get_readings(card_no: str, source: str) -> list[dict]:
    rows = get_db().execute(
        "SELECT * FROM reading WHERE card_no = ? AND source = ? ORDER BY seq_no",
        (card_no, source),
    ).fetchall()
    return [dict(r) for r in rows]


def get_verdict(card_no: str):
    return get_db().execute(
        "SELECT * FROM verdict WHERE card_no = ?", (card_no,)
    ).fetchone()


def verdict_route(verdict) -> tuple[list[str], bool]:
    """裁决所依据的站序：确认时的快照；缺快照（旧库）时回退到读数站号。

    返回 (站序, 是否与当前路线一致)。旧库回填的是确认当时各站次的站号，
    因此“升级前已确认的卡”也能按当时的站序查阅。
    """
    route = []
    if verdict["course_json"]:
        try:
            route = json.loads(verdict["course_json"]) or []
        except (TypeError, ValueError):
            route = []
    if not route:
        # 旧库未回填成功时的兜底：认定了什么站就只能查到什么站
        try:
            route = [r["station"] for r in json.loads(verdict["assignment_json"])]
        except (TypeError, ValueError):
            route = []
    current_ok = (verdict["course_version"] is not None
                  and verdict["course_version"] == get_route_version())
    if verdict["course_version"] is None:
        # 升级前的旧裁决没有版本号，直接比较站序快照
        current_ok = route == get_route()
    return route, current_ok


def parse_int(value: str, field: str) -> int:
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{field}必须是整数")
    if n < 0:
        raise ValueError(f"{field}不能为负")
    return n


def parse_station_list(text: str) -> list[str]:
    parts = [p.strip() for p in text.replace(",", " ").replace("，", " ").split()]
    if not parts:
        raise ValueError("请至少输入一个站号")
    if any(not p for p in parts):
        raise ValueError("站号不能为空")
    return parts


def next_seq_no(card_no: str, source: str) -> int:
    row = get_db().execute(
        "SELECT COALESCE(MAX(seq_no), 0) + 1 AS n FROM reading WHERE card_no = ? AND source = ?",
        (card_no, source),
    ).fetchone()
    return row["n"]


def log_adjudication(card_no: str, action: str, reason: str) -> None:
    get_db().execute(
        "INSERT INTO adjudication_log (card_no, action, reason) VALUES (?, ?, ?)",
        (card_no, action, reason),
    )


# ---------- 页面 ----------

@bp.route("/")
def index():
    db = get_db()
    cards = db.execute(
        """SELECT c.card_no,
                  (SELECT COUNT(*) FROM reading r WHERE r.card_no = c.card_no) AS reading_count,
                  v.confirmed_at, v.filled_position,
                  (SELECT station FROM reading WHERE id = v.selected_backup_id) AS backup_station
             FROM card c LEFT JOIN verdict v ON v.card_no = c.card_no
            ORDER BY c.created_at, c.card_no"""
    ).fetchall()
    route = get_route()
    logs = db.execute(
        "SELECT * FROM adjudication_log ORDER BY id DESC LIMIT 20"
    ).fetchall()
    return render_template("index.html", cards=cards, route=route,
                           route_version=get_route_version(),
                           logs=logs, role=current_role())


@bp.route("/role/<role>", methods=["POST"])
def switch_role(role: str):
    if role not in ROLES:
        abort(400)
    session["role"] = role
    flash(f"已切换为{ROLES[role]}身份。", "info")
    return redirect(request.referrer or url_for("main.index"))


@bp.route("/course", methods=["GET", "POST"])
def course_edit():
    db = get_db()
    if request.method == "POST":
        try:
            stations = parse_station_list(request.form.get("stations", ""))
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("main.course_edit"))
        with write_transaction(db):
            before = [r["station"] for r in db.execute(
                "SELECT station FROM course_control ORDER BY position"
            ).fetchall()]
            db.execute("DELETE FROM course_control")
            db.executemany(
                "INSERT INTO course_control (position, station) VALUES (?, ?)",
                list(enumerate(stations, start=1)),
            )
            # 只有路线内容真正变化才推进版本；原样保存不算换线
            if before != stations:
                db.execute(
                    "UPDATE course_state SET version = version + 1, "
                    "updated_at = datetime('now') WHERE id = 1"
                )
        flash(f"路线已保存，共 {len(stations)} 个站次（允许重站）。", "ok")
        return redirect(url_for("main.course_edit"))
    return render_template("course.html", route=get_route(),
                           route_version=get_route_version(), role=current_role())


@bp.route("/cards", methods=["POST"])
def create_card():
    card_no = request.form.get("card_no", "").strip()
    if not card_no:
        flash("卡号不能为空。", "error")
        return redirect(url_for("main.index"))
    db = get_db()
    try:
        db.execute("INSERT INTO card (card_no) VALUES (?)", (card_no,))
        db.commit()
    except sqlite3.IntegrityError:
        flash(f"卡号 {card_no} 已存在。", "error")
        return redirect(url_for("main.index"))
    flash(f"已建卡 {card_no}。", "ok")
    return redirect(url_for("main.card_detail", card_no=card_no))


@bp.route("/cards/<card_no>")
def card_detail(card_no: str):
    get_card(card_no)
    verdict = get_verdict(card_no)
    if verdict:
        # 已确认：按确认时的站序展示，换线不影响既有裁决
        display_route, route_is_current = verdict_route(verdict)
        assignment = json.loads(verdict["assignment_json"])
        skipped = skipped_readings(
            display_route, get_readings(card_no, "card"),
            get_readings(card_no, "backup"), assignment,
        )
        return render_template(
            "card.html",
            card_no=card_no, route=display_route,
            route_version=verdict["course_version"],
            route_is_current=route_is_current,
            card_readings=get_readings(card_no, "card"),
            backup_readings=get_readings(card_no, "backup"),
            verdict=verdict, assignment=assignment, skipped=skipped,
            finger_ok=True, suggestions=[], role=current_role(),
        )

    route = get_route()
    card_readings = get_readings(card_no, "card")
    backup_readings = get_readings(card_no, "backup")
    finger_match = finger_only_match(route, card_readings) if route else None
    suggestions = backup_suggestions(route, card_readings, backup_readings) if route else []

    return render_template(
        "card.html",
        card_no=card_no, route=route,
        route_version=get_route_version(),
        route_is_current=True,
        card_readings=card_readings, backup_readings=backup_readings,
        verdict=None, assignment=None, skipped=[],
        finger_ok=finger_match is not None,
        suggestions=suggestions,
        role=current_role(),
    )


@bp.route("/cards/<card_no>/readings", methods=["POST"])
def add_reading(card_no: str):
    get_card(card_no)
    source = request.form.get("source", "")
    if source not in ("card", "backup"):
        abort(400)
    db = get_db()
    if get_verdict(card_no) is not None:
        # 已确认卡仍允许补录（供核对留痕），但裁决不会再改变
        flash("该卡已确认，补录的读数只留痕，不改变既有裁决。", "info")

    raw_lines = request.form.get("bulk", "").strip()
    entries: list[tuple[str, int]] = []
    try:
        if raw_lines:
            # 批量：每行 "站号 秒数"
            for line in raw_lines.splitlines():
                line = line.strip()
                if not line:
                    continue
                bits = line.replace(",", " ").replace("，", " ").split()
                if len(bits) != 2:
                    raise ValueError(f"批量行“{line}”格式应为：站号 秒数")
                station = bits[0].strip()
                seconds = parse_int(bits[1], "秒数")
                entries.append((station, seconds))
        else:
            station = request.form.get("station", "").strip()
            if not station:
                raise ValueError("站号不能为空")
            seconds = parse_int(request.form.get("seconds", ""), "秒数")
            entries.append((station, seconds))
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("main.card_detail", card_no=card_no))

    for station, seconds in entries:
        seq = next_seq_no(card_no, source)
        db.execute(
            "INSERT INTO reading (card_no, source, seq_no, station, seconds) VALUES (?, ?, ?, ?, ?)",
            (card_no, source, seq, station, seconds),
        )
    db.commit()
    label = "指卡" if source == "card" else "站点备份"
    flash(f"已录入 {len(entries)} 条{label}读数。", "ok")
    return redirect(url_for("main.card_detail", card_no=card_no))


@bp.route("/cards/<card_no>/adjudicate", methods=["POST"])
@referee_required
def adjudicate(card_no: str):
    """裁判确认。

    整个核对在 SQLite 写锁内完成：读取路线版本、最新读数，比对页面携带的
    版本，再判定并写入。这样“换线先入库”与“确认先入库”并发时只有一个能成功：
    - 换线已入库 -> 页面版本落后，退回并提示重新核对，卡保持待确认；
    - 确认已入库 -> 换线随后推进版本，已确认卡按确认时的站序留痕。

    规则：
    - 已确认过 -> 退回（每卡只能确认一次）；
    - 页面版本与当前路线版本不符 -> 退回（旧页面不得按新路线入账）；
    - 指卡已够用 -> 直接确认（若还带了备份选择则退回）；
    - 指卡不够 -> 必须选择一条建议中的备份及可补站次，否则退回。
    """
    get_card(card_no)
    db = get_db()
    if not get_route():
        flash("尚未设置路线，无法裁决。", "error")
        return redirect(url_for("main.course_edit"))

    page_version = request.form.get("course_version", "").strip()
    try:
        page_version_int = int(page_version) if page_version else None
    except ValueError:
        page_version_int = None

    selected_backup = request.form.get("backup_id", "").strip()

    with write_transaction(db):
        route = [r["station"] for r in db.execute(
            "SELECT station FROM course_control ORDER BY position"
        ).fetchall()]
        version = get_route_version(db)
        # 读数也在写锁内读取：保证确认用的是库内最新读数，
        # 而不是页面上（或进入事务前）那一份
        card_readings = get_readings(card_no, "card")
        backup_readings = get_readings(card_no, "backup")

        existing = db.execute(
            "SELECT id FROM verdict WHERE card_no = ?", (card_no,)
        ).fetchone()
        if existing is not None:
            log_adjudication(card_no, "reject", "该卡已确认过，每卡只能确认一次")
            flash("退回：该卡已确认过，每卡只能确认一次。", "error")
            return redirect(url_for("main.card_detail", card_no=card_no))

        # 旧页面（页面上没有版本号，或页面生成后路线已换过）一律退回。
        # 判定在写锁内完成：换线与确认串行，先入库者生效。
        if page_version_int is None:
            log_adjudication(
                card_no, "reject",
                "页面未携带路线版本（可能为升级前的旧页），无法确认核对基于哪条路线",
            )
            flash(STALE_PAGE_MESSAGE, "error")
            return redirect(url_for("main.card_detail", card_no=card_no))
        if page_version_int != version:
            log_adjudication(
                card_no, "reject",
                f"路线在页面生成后已变更（页面版本 {page_version_int}，"
                f"当前版本 {version}），旧页确认已过期",
            )
            flash(STALE_PAGE_MESSAGE, "error")
            return redirect(url_for("main.card_detail", card_no=card_no))

        # 情况一：指卡单独已够用
        finger = finger_only_match(route, card_readings)
        if finger is not None:
            if selected_backup:
                log_adjudication(card_no, "reject", "指卡读数已足够，不接受备份补判")
                flash("退回：指卡读数已足够认定整条路线，无需使用备份。", "error")
                return redirect(url_for("main.card_detail", card_no=card_no))
            db.execute(
                "INSERT INTO verdict (card_no, selected_backup_id, filled_position, "
                "assignment_json, course_json, course_version) "
                "VALUES (?, NULL, NULL, ?, ?, ?)",
                (card_no, json.dumps(finger), json.dumps(route), version),
            )
            log_adjudication(card_no, "confirm", "指卡读数足够，直接确认")
            flash("确认成功：仅凭指卡读数即认定整条路线。", "ok")
            return redirect(url_for("main.card_detail", card_no=card_no))

        # 情况二：指卡不够，必须选一条单备份补齐
        if not selected_backup:
            log_adjudication(card_no, "reject", "指卡读数不足，且未选择备份")
            flash("退回：指卡读数凑不齐路线，请在备份建议中选择一项再确认。", "error")
            return redirect(url_for("main.card_detail", card_no=card_no))

        try:
            backup_id = parse_int(selected_backup, "备份读数编号")
            position = parse_int(request.form.get("position", ""), "站次")
        except ValueError as e:
            flash(f"退回：{e}。", "error")
            return redirect(url_for("main.card_detail", card_no=card_no))

        backup = next((r for r in backup_readings if r["id"] == backup_id), None)
        valid = {
            (s["backup"]["id"], s["position"])
            for s in backup_suggestions(route, card_readings, backup_readings)
        }
        if backup is None or (backup_id, position) not in valid:
            # 可能读卡员刚补录/修改了数据，旧建议已失效
            log_adjudication(
                card_no, "reject",
                f"所选备份(读数id={backup_id})不能补在站次{position}，或已被新读数取代",
            )
            flash("退回：所选备份不能补在指定站次（数据可能已更新，请按最新建议重选）。", "error")
            return redirect(url_for("main.card_detail", card_no=card_no))

        assignment = full_assignment(route, card_readings, backup, position)
        if assignment is None:  # 理论上不会发生，防御
            log_adjudication(card_no, "reject", "补齐演算失败")
            flash("退回：补齐演算失败。", "error")
            return redirect(url_for("main.card_detail", card_no=card_no))

        db.execute(
            "INSERT INTO verdict (card_no, selected_backup_id, filled_position, "
            "assignment_json, course_json, course_version) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (card_no, backup_id, position, json.dumps(assignment),
             json.dumps(route), version),
        )
        log_adjudication(
            card_no, "confirm",
            f"使用备份读数 #{backup['seq_no']}（站 {backup['station']}）补站次 {position}",
        )
        flash(f"确认成功：备份读数补在第 {position} 站次。", "ok")
        return redirect(url_for("main.card_detail", card_no=card_no))


@bp.route("/cards/<card_no>/verdict")
def verdict_view(card_no: str):
    get_card(card_no)
    verdict = get_verdict(card_no)
    if verdict is None:
        flash("该卡尚未确认，没有裁决记录。", "info")
        return redirect(url_for("main.card_detail", card_no=card_no))
    db = get_db()
    backup = None
    if verdict["selected_backup_id"]:
        backup = db.execute(
            "SELECT * FROM reading WHERE id = ?", (verdict["selected_backup_id"],)
        ).fetchone()
    logs = db.execute(
        "SELECT * FROM adjudication_log WHERE card_no = ? ORDER BY id", (card_no,)
    ).fetchall()
    display_route, route_is_current = verdict_route(verdict)
    return render_template(
        "verdict.html", card_no=card_no, verdict=verdict,
        assignment=json.loads(verdict["assignment_json"]),
        route=display_route, route_is_current=route_is_current,
        current_route=get_route(),
        backup=backup, logs=logs, role=current_role(),
    )
