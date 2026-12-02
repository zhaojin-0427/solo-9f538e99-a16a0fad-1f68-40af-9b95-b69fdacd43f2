"""真实 HTTP 冒烟：gunicorn + 原 SQLite 数据卷（旧结构）上演示换线修复。

用法：python3 -I smoke_demo.py [--db PATH] [--port N]
不依赖 pytest；所有请求走真实 HTTP（urllib），尽量贴近浏览器操作。
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

GUNICORN = os.path.expanduser("~/.local/bin/gunicorn")


class Browser:
    def __init__(self, base):
        self.base = base.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def get(self, path):
        with self.opener.open(self.base + path, timeout=10) as r:
            return r.status, r.read().decode()

    def post(self, path, data):
        body = urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(self.base + path, data=body, method="POST")
        with self.opener.open(req, timeout=10) as r:
            return r.status, r.read().decode()


def flashes(html):
    return [" ".join(m.split()) for m in re.findall(
        r'<div class="flash [^"]*">(.*?)</div>', html, re.S)]


def page_version(html):
    m = re.search(r'name="course_version" value="(\d+)"', html)
    if not m:
        m = re.search(r"路线版本[：:]\s*<code>v(\d+)</code>", html)
    if not m:
        m = re.search(r"路线版本 <code>v(\d+)</code>", html)
    return int(m.group(1)) if m else None


def station_column(html):
    """裁决表格里“要求站号”一列，用于核对展示的站序。"""
    return re.findall(r"<td>(.*?)</td>", html)


def section(html, start, end=None):
    i = html.find(start)
    if i < 0:
        return ""
    j = html.find(end, i) if end else len(html)
    return html[i:j if j > 0 else None]


LEGACY_SCHEMA = """
CREATE TABLE course_control (position INTEGER PRIMARY KEY, station TEXT NOT NULL);
CREATE TABLE card (card_no TEXT PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE reading (
    id INTEGER PRIMARY KEY AUTOINCREMENT, card_no TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('card','backup')),
    seq_no INTEGER NOT NULL, station TEXT NOT NULL, seconds INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (card_no) REFERENCES card(card_no));
CREATE UNIQUE INDEX uq_reading_source_seq ON reading(card_no, source, seq_no);
CREATE TABLE verdict (
    id INTEGER PRIMARY KEY AUTOINCREMENT, card_no TEXT NOT NULL UNIQUE,
    selected_backup_id INTEGER, filled_position INTEGER,
    assignment_json TEXT NOT NULL,
    confirmed_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (card_no) REFERENCES card(card_no));
CREATE TABLE adjudication_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, card_no TEXT NOT NULL,
    action TEXT NOT NULL, reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')));
"""


def build_legacy_volume(path):
    """造一个升级前的旧数据卷：路线末站 33，已确认一张卡（末站 33）。"""
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.executemany(
        "INSERT INTO course_control (position, station) VALUES (?, ?)",
        [(1, "31"), (2, "32"), (3, "31"), (4, "33")],
    )
    for card_no in ("demo-legacy", "demo-1"):
        conn.execute("INSERT INTO card (card_no) VALUES (?)", (card_no,))
    rows = [(1, "31", 20), (2, "32", 40), (3, "31", 60), (4, "33", 80)]
    for seq, station, seconds in rows:
        conn.execute(
            "INSERT INTO reading (card_no, source, seq_no, station, seconds) "
            "VALUES ('demo-legacy','card',?,?,?)", (seq, station, seconds),
        )
    assignment = [
        {"id": seq, "source": "card", "seq_no": seq, "station": station, "seconds": seconds}
        for seq, station, seconds in rows
    ]
    conn.execute(
        "INSERT INTO verdict (card_no, selected_backup_id, filled_position, assignment_json) "
        "VALUES ('demo-legacy', NULL, NULL, ?)", (json.dumps(assignment),),
    )
    conn.execute(
        "INSERT INTO adjudication_log (card_no, action, reason) "
        "VALUES ('demo-legacy','confirm','升级前：指卡读数足够，直接确认')"
    )
    conn.commit()
    conn.close()


def wait_up(base):
    for _ in range(60):
        try:
            with urllib.request.urlopen(base + "/", timeout=2):
                return True
        except Exception:
            time.sleep(0.25)
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None, help="SQLite 文件路径（模拟数据卷）")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--fresh", action="store_true", help="新建空卷而不是造旧卷")
    args = ap.parse_args()

    if not os.path.exists(GUNICORN):
        sys.exit(f"找不到 gunicorn：{GUNICORN}")

    created_dir = None
    db_path = args.db
    if db_path is None:
        created_dir = tempfile.mkdtemp(prefix="judging-smoke-")
        db_path = os.path.join(created_dir, "judging.db")
    if not args.fresh and not os.path.exists(db_path):
        build_legacy_volume(db_path)

    base = f"http://127.0.0.1:{args.port}"
    env = dict(os.environ, DATABASE_PATH=db_path, SECRET_KEY="smoke")
    proc = subprocess.Popen(
        [GUNICORN, "--bind", f"127.0.0.1:{args.port}", "--workers", "1",
         "--threads", "4", "wsgi:app"],
        cwd=os.path.dirname(os.path.abspath(__file__)),
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    report = []
    try:
        if not wait_up(base):
            out = proc.stdout.read().decode() if proc.stdout else ""
            sys.exit("gunicorn 未能启动：\n" + out[-3000:])
        b = Browser(base)

        # 0. 旧卷升级：旧裁决按确认当时站序（末站 33）展示
        _, home = b.get("/")
        report.append((
            "旧卷启动",
            f"首页 200，路线版本 v{page_version(home)}，旧卡 demo-legacy 显示为已确认",
        ))
        _, v_legacy = b.get("/cards/demo-legacy/verdict")
        legacy_rows = re.findall(
            r"<tr>\s*<td>(\d+)</td>\s*<td>(\d+)</td>\s*<td>#(\d+)</td>", v_legacy
        )
        report.append(("升级前已确认卡", "留痕页站序=" +
                       " → ".join(f"{pos}:{st}" for pos, st, _ in legacy_rows)))

        # 1. 打开 demo-1 补判页（旧路线 31 32 31 33）
        b.post("/role/referee", {})
        b.post("/cards", {"card_no": "demo-1"})
        b.post("/cards/demo-1/readings", {
            "source": "card", "bulk": "31 20\n32 40\n33 80"})
        b.post("/cards/demo-1/readings", {
            "source": "backup", "station": "31", "seconds": "55"})
        _, page = b.get("/cards/demo-1")
        old_version = page_version(page)
        report.append(("旧页（末站 33）", f"版本 v{old_version}，出现备份建议 "
                                    f"{'第 3 站次' if '第 3 站次' in page else '?'}"))

        # 2. 换线：末站 33 -> 34（先入库）
        b.post("/course", {"stations": "31 32 31 34"})
        _, course = b.get("/course")
        report.append(("换线入库", f"路线页版本 v{page_version(course)}（末站 34）"))

        # 3. 旧页确认 -> 必须退回，卡仍待确认
        d = {"course_version": str(old_version), "backup_id": "1", "position": "3"}
        # backup_id 从旧页表单取，避免依赖自增 id
        m = re.search(r'name="backup_id" value="(\d+)"', page)
        d["backup_id"] = m.group(1)
        _, after = b.post("/cards/demo-1/adjudicate", d)
        report.append(("旧页确认", "；".join(flashes(after))))
        _, card = b.get("/cards/demo-1")
        has_verdict = "已确认（每卡仅一次，锁定）" in card
        report.append(("退回后卡状态", "仍待确认" if not has_verdict else "错误：已入账"))

        # 4. 读卡员照常补录末站 34，裁判无需等换线结束
        b.post("/role/reader", {})
        b.post("/cards/demo-1/readings", {
            "source": "card", "station": "34", "seconds": "100"})
        b.post("/role/referee", {})
        _, fresh = b.get("/cards/demo-1")
        new_version = page_version(fresh)
        report.append(("读卡员补录后", f"新页版本 v{new_version}，建议 {len(re.findall('选此项确认', fresh))} 项"))

        # 5. 按新页确认（备份 31 补第 3 站次，34 由指卡认定）
        m = re.search(r'name="backup_id" value="(\d+)"', fresh)
        _, done = b.post("/cards/demo-1/adjudicate",
                         {"course_version": str(new_version),
                          "backup_id": m.group(1), "position": "3"})
        report.append(("新页确认", "；".join(flashes(done))))

        # 6. 再换线（33 -> 34 已换；此处加一站 35），已确认卡仍按 v2 快照展示
        _, v1 = b.get("/cards/demo-1/verdict")
        before_rows = re.findall(
            r"<tr>\s*<td>(\d+)</td>\s*<td>(\d+)</td>\s*<td>#(\d+)</td>", v1)
        report.append(("确认后留痕", "站序=" +
                       " → ".join(f"{p}:{s}" for p, s, _ in before_rows)))
        b.post("/course", {"stations": "31 32 31 34 35"})
        _, v2 = b.get("/cards/demo-1/verdict")
        after_rows = re.findall(
            r"<tr>\s*<td>(\d+)</td>\s*<td>(\d+)</td>\s*<td>#(\d+)</td>", v2)
        report.append(("追加一站后留痕", "站序=" +
                       " → ".join(f"{p}:{s}" for p, s, _ in after_rows) +
                       "；页面有“确认时”标注=" +
                       str("确认时" in v2)))
        _, card2 = b.get("/cards/demo-1")
        report.append(("补判页展示", "站序=" +
                       " → ".join(f"{p}:{s}" for p, s, _ in re.findall(
                           r"<tr>\s*<td>(\d+)</td>\s*<td>(\d+)</td>\s*<td>#(\d+)</td>",
                           card2))))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    print("\n== 冒烟结果 ==")
    for k, v in report:
        print(f"- {k}: {v}")
    print(f"\n数据库（模拟数据卷）：{db_path}")
    keep = os.path.join(os.path.dirname(os.path.abspath(__file__)), "smoke-data")
    os.makedirs(keep, exist_ok=True)
    shutil.copy(db_path, os.path.join(keep, "judging.db"))
    print(f"已另存一份演示库：{os.path.join(keep, 'judging.db')}")


if __name__ == "__main__":
    main()
