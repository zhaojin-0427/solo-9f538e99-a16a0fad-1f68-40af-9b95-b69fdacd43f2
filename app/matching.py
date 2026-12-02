"""补判核心算法。

读数统一表示为 dict: {"id", "source", "seq_no", "station", "seconds"}。
路线表示为站号列表 route（第 i 项 = 站次 i+1 要求的站号），允许重复站号。

规则：
1. 多余的读数可以跳过（不要求全部用上）。
2. 每个被认定的站次必须使用不同的读数（单源贪心天然满足；跨源拼接时显式去重）。
3. 认定序列的时间必须严格递增（秒数相等的读数不能连续使用）。
"""
from __future__ import annotations

from typing import Optional


def _greedy_match(route: list[str], readings: list[dict],
                  start_position: int = 1,
                  before_seconds: Optional[int] = None,
                  after_seconds: Optional[int] = None,
                  exclude_ids: Optional[set[int]] = None
                  ) -> tuple[list[Optional[dict]], int]:
    """按时间顺序贪心匹配路线 station 的 start_position.. 段。

    跳过所有 seconds <= before_seconds（或 >= after_seconds）以及
    id 在 exclude_ids 中的读数；同时保证段内秒数严格递增。
    返回 (按站次对齐的读数列表, 匹配到的站次数)；未匹配的站次位置为 None。
    空段（start_position > len(route)）返回 ([], 0)。
    """
    exclude_ids = exclude_ids or set()
    if start_position > len(route):
        return [], 0
    usable = [
        r for r in readings
        if r["id"] not in exclude_ids
        and (before_seconds is None or r["seconds"] < before_seconds)
        and (after_seconds is None or r["seconds"] > after_seconds)
    ]
    usable.sort(key=lambda r: (r["seconds"], r["id"]))

    assignment: list[Optional[dict]] = []
    pos = start_position
    prev_seconds: Optional[int] = None
    for r in usable:
        if pos > len(route):
            break
        if prev_seconds is not None and r["seconds"] <= prev_seconds:
            continue  # 同秒/更早读数不能接在上一认定之后（严格递增）
        if r["station"] == route[pos - 1]:
            assignment.append(r)
            prev_seconds = r["seconds"]
            pos += 1
    matched = pos - start_position
    assignment += [None] * (len(route) - start_position + 1 - matched)
    return assignment, matched


def finger_only_match(route: list[str], card_readings: list[dict]
                      ) -> Optional[list[dict]]:
    """仅凭指卡读数能否凑齐整条路线。能则返回各站次的读数列表，否则 None。"""
    if not route:
        return []
    assignment, matched = _greedy_match(route, card_readings)
    if matched == len(route):
        return assignment
    return None


def backup_suggestions(route: list[str],
                       card_readings: list[dict],
                       backup_readings: list[dict]) -> list[dict]:
    """列出"单条备份即可补齐路线"的候选项。

    对每条备份读数 b（站号必须与某站次要求一致），检验：
      前缀站次 1..p-1 能否用严格早于 b 的指卡读数凑齐；
      后缀站次 p+1..n 能否用严格晚于 b 的指卡读数凑齐。
    只在指卡单独无法凑齐整条路线时才需要建议。
    返回 [{"backup", "position", "prefix", "suffix"}, ...]，
    按 (站次, 秒数, 备份编号) 排序，同一备份可补多个站次时分行列出。
    """
    if not route or finger_only_match(route, card_readings) is not None:
        return []

    suggestions: list[dict] = []
    for b in sorted(backup_readings, key=lambda r: (r["seconds"], r["id"])):
        for position, wanted_station in enumerate(route, start=1):
            if wanted_station != b["station"]:
                continue
            prefix, pre_ok = _greedy_match(
                route, card_readings,
                start_position=1, before_seconds=b["seconds"],
            )
            if pre_ok != position - 1:
                continue
            suffix, suf_ok = _greedy_match(
                route, card_readings,
                start_position=position + 1, after_seconds=b["seconds"],
            )
            if suf_ok != len(route) - position:
                continue
            used_ids = {r["id"] for r in prefix if r}
            if any(r and r["id"] in used_ids for r in suffix):  # 防御性去重
                continue
            suggestions.append({
                "backup": b,
                "position": position,
                "prefix": prefix,
                "suffix": suffix,
            })
    suggestions.sort(key=lambda s: (
        s["position"], s["backup"]["seconds"], s["backup"]["seq_no"]
    ))
    return suggestions


def full_assignment(route: list[str],
                    card_readings: list[dict],
                    backup: Optional[dict],
                    position: int) -> Optional[list[dict]]:
    """认定使用备份 backup 补在站次 position 后的完整过站序列。

    站次 position 用备份，其余站次全部用指卡；时间严格递增且读数不重复。
    无法成立时返回 None。
    """
    if not route:
        return None
    if not (1 <= position <= len(route)):
        return None
    if backup is None or route[position - 1] != backup["station"]:
        return None

    prefix, pre_ok = _greedy_match(
        route, card_readings,
        start_position=1, before_seconds=backup["seconds"],
    )
    if pre_ok != position - 1:
        return None
    suffix, suf_ok = _greedy_match(
        route, card_readings,
        start_position=position + 1, after_seconds=backup["seconds"],
    )
    if suf_ok != len(route) - position:
        return None

    used = {r["id"] for r in prefix if r}
    if backup["id"] in used:
        return None
    assignment: list[dict] = [r for r in prefix if r is not None]
    assignment.append(backup)
    for r in suffix:
        if r is None or r["id"] in used:
            return None
        used.add(r["id"])
        assignment.append(r)
    return assignment


def skipped_readings(route: list[str], card_readings: list[dict],
                     backup_readings: list[dict],
                     assignment: list[dict]) -> list[dict]:
    """未被认定使用的多余读数（可跳过的那些）。"""
    used_ids = {r["id"] for r in assignment}
    return [r for r in (*card_readings, *backup_readings) if r["id"] not in used_ids]
