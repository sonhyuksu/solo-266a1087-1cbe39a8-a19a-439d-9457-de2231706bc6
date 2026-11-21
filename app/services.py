"""领域服务：登记、校准、撤回与小时等效声级重算。

所有写函数都要求调用方已持有写事务（BEGIN IMMEDIATE），
原始数据变更与小时结果重算在同一事务内提交或一起回滚。
"""
from __future__ import annotations

import math
import sqlite3
import time
from dataclasses import dataclass

from .database import write_transaction
from .schemas import CalibrationIn, ReadingIn, Role
from .time_utils import (
    SECONDS_PER_DAY,
    SECONDS_PER_HOUR,
    day_hours,
    format_epoch_second,
    hours_touching,
)

# dB 转声能时的参考基准，公共因子在平均后会抵消。
_ENERGY_REF_FACTOR = 0.1

# 背景点扣除的最小共同覆盖时长与最小声级差。
MIN_COMMON_SECONDS = 1800
MIN_LEVEL_DIFFERENCE_DB = 3.0


class ServiceError(Exception):
    """服务层业务错误基类。"""


class NotFoundError(ServiceError):
    """编号不存在。"""


class ConflictError(ServiceError):
    """编号冲突 / 区间重叠 / 状态不允许变更。"""


class ValidationError(ServiceError):
    """入参语义不合法。"""


class RetryError(ServiceError):
    """全天核算期间有已提交的变更未被纳入，需要重试。"""


@dataclass(frozen=True)
class Reading:
    number: str
    point: str
    role: str
    start_ts: int
    end_ts: int
    db_value: float


@dataclass(frozen=True)
class Calibration:
    number: str
    point: str
    role: str
    start_ts: int
    end_ts: int
    offset_db: float
    withdrawn: bool


# --------------------------------------------------------------------------- #
# 行序列化
# --------------------------------------------------------------------------- #
def reading_out(row: sqlite3.Row) -> dict:
    return {
        "number": row["number"],
        "point": row["point"],
        "role": Role(row["role"]),
        "start": format_epoch_second(row["start_ts"]),
        "end": format_epoch_second(row["end_ts"]),
        "db": row["db_value"],
    }


def calibration_out(row: sqlite3.Row) -> dict:
    return {
        "number": row["number"],
        "point": row["point"],
        "role": Role(row["role"]),
        "start": format_epoch_second(row["start_ts"]),
        "end": format_epoch_second(row["end_ts"]),
        "offset": row["offset_db"],
        "withdrawn": bool(row["withdrawn"]),
    }


# --------------------------------------------------------------------------- #
# 通用校验
# --------------------------------------------------------------------------- #
def _validate_interval(start_ts: int, end_ts: int) -> None:
    if start_ts >= end_ts:
        raise ValidationError("区间必须满足 start < end，且为左闭右开的整秒区间")


def _find_reading_overlap(
    conn: sqlite3.Connection,
    point: str,
    role: Role,
    start_ts: int,
    end_ts: int,
    exclude_number: str | None = None,
) -> str | None:
    """返回与给定区间重叠的已有读数编号，没有则返回 None。"""
    sql = (
        "SELECT number FROM readings "
        "WHERE point = ? AND role = ? AND start_ts < ? AND end_ts > ?"
    )
    params: list[object] = [point, role.value, end_ts, start_ts]
    if exclude_number is not None:
        sql += " AND number != ?"
        params.append(exclude_number)
    row = conn.execute(sql, params).fetchone()
    return row["number"] if row else None


def _find_calibration_overlap(
    conn: sqlite3.Connection,
    point: str,
    role: Role,
    start_ts: int,
    end_ts: int,
    exclude_number: str | None = None,
) -> str | None:
    """返回与给定区间重叠的有效（未撤回）校准单编号。"""
    sql = (
        "SELECT number FROM calibrations "
        "WHERE point = ? AND role = ? AND withdrawn = 0 "
        "AND start_ts < ? AND end_ts > ?"
    )
    params: list[object] = [point, role.value, end_ts, start_ts]
    if exclude_number is not None:
        sql += " AND number != ?"
        params.append(exclude_number)
    row = conn.execute(sql, params).fetchone()
    return row["number"] if row else None


def _bump_revision(conn: sqlite3.Connection, point: str) -> None:
    """递增测点数据版本号，供背景点切换的并发校验使用。"""
    conn.execute(
        "INSERT INTO point_revisions (point, revision) VALUES (?, 1) "
        "ON CONFLICT(point) DO UPDATE SET revision = revision + 1",
        (point,),
    )


def get_point_revision(conn: sqlite3.Connection, point: str) -> int:
    row = conn.execute(
        "SELECT revision FROM point_revisions WHERE point = ?", (point,)
    ).fetchone()
    return int(row["revision"]) if row is not None else 0


# --------------------------------------------------------------------------- #
# 读数登记
# --------------------------------------------------------------------------- #
def register_reading(conn: sqlite3.Connection, number: str, payload: ReadingIn) -> tuple[dict, bool]:
    """登记读数。

    返回 (响应体, 是否新建)。同号原样重传视为幂等成功；同号内容不同则冲突。
    读数可补交（任意历史时刻），没有时效限制。
    """
    _validate_interval(payload.start, payload.end)
    existing = conn.execute(
        "SELECT * FROM readings WHERE number = ?", (number,)
    ).fetchone()
    now = int(time.time())

    if existing is not None:
        same = (
            existing["point"] == payload.point
            and existing["role"] == payload.role.value
            and existing["start_ts"] == payload.start
            and existing["end_ts"] == payload.end
            and float(existing["db_value"]) == float(payload.db)
        )
        if not same:
            raise ConflictError(
                f"读数编号 {number} 已存在且内容不同；同号只接受原样重传"
            )
        return reading_out(existing), False

    overlap = _find_reading_overlap(
        conn, payload.point, payload.role, payload.start, payload.end
    )
    if overlap is not None:
        raise ConflictError(
            f"与同仪器读数 {overlap} 的区间重叠，同一仪器读数区间不得重叠"
        )

    conn.execute(
        "INSERT INTO readings (number, point, role, start_ts, end_ts, db_value, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            number,
            payload.point,
            payload.role.value,
            payload.start,
            payload.end,
            payload.db,
            now,
        ),
    )
    _bump_revision(conn, payload.point)
    row = conn.execute("SELECT * FROM readings WHERE number = ?", (number,)).fetchone()
    recompute_hours(
        conn, payload.point, hours_touching(payload.start, payload.end)
    )
    return reading_out(row), True


# --------------------------------------------------------------------------- #
# 校准单登记 / 修改 / 撤回
# --------------------------------------------------------------------------- #
def upsert_calibration(
    conn: sqlite3.Connection, number: str, payload: CalibrationIn
) -> tuple[dict, bool]:
    """登记新校准单，或修改已有校准单的起止时刻与偏移。

    已撤回的编号不可复活，需使用新编号。
    """
    _validate_interval(payload.start, payload.end)
    existing = conn.execute(
        "SELECT * FROM calibrations WHERE number = ?", (number,)
    ).fetchone()
    now = int(time.time())

    if existing is not None:
        if existing["withdrawn"]:
            raise ConflictError(f"校准单 {number} 已撤回，不能修改或复活，请使用新编号")
        if payload.point != existing["point"] or payload.role.value != existing["role"]:
            raise ConflictError(
                f"校准单 {number} 的测点与主备角色不可修改，只能修改起止时刻和偏移"
            )

        overlap = _find_calibration_overlap(
            conn,
            payload.point,
            payload.role,
            payload.start,
            payload.end,
            exclude_number=number,
        )
        if overlap is not None:
            raise ConflictError(
                f"与有效校准单 {overlap} 的区间重叠，同一仪器校准区间不得重叠"
            )

        conn.execute(
            "UPDATE calibrations SET point = ?, role = ?, start_ts = ?, end_ts = ?, "
            "offset_db = ?, updated_at = ? WHERE number = ?",
            (
                payload.point,
                payload.role.value,
                payload.start,
                payload.end,
                payload.offset,
                now,
                number,
            ),
        )
        affected = set(hours_touching(existing["start_ts"], existing["end_ts"]))
        affected.update(hours_touching(payload.start, payload.end))
        _bump_revision(conn, payload.point)
        recompute_hours(conn, payload.point, sorted(affected))
        row = conn.execute(
            "SELECT * FROM calibrations WHERE number = ?", (number,)
        ).fetchone()
        return calibration_out(row), False

    overlap = _find_calibration_overlap(
        conn, payload.point, payload.role, payload.start, payload.end
    )
    if overlap is not None:
        raise ConflictError(
            f"与有效校准单 {overlap} 的区间重叠，同一仪器校准区间不得重叠"
        )

    conn.execute(
        "INSERT INTO calibrations (number, point, role, start_ts, end_ts, offset_db, "
        "withdrawn, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
        (
            number,
            payload.point,
            payload.role.value,
            payload.start,
            payload.end,
            payload.offset,
            now,
            now,
        ),
    )
    row = conn.execute(
        "SELECT * FROM calibrations WHERE number = ?", (number,)
    ).fetchone()
    _bump_revision(conn, payload.point)
    recompute_hours(conn, payload.point, hours_touching(payload.start, payload.end))
    return calibration_out(row), True


def withdraw_calibration(conn: sqlite3.Connection, number: str) -> dict:
    """撤回校准单（软删除）。撤回后其偏移不再参与任何小时计算。"""
    existing = conn.execute(
        "SELECT * FROM calibrations WHERE number = ?", (number,)
    ).fetchone()
    if existing is None:
        raise NotFoundError(f"校准单 {number} 不存在")
    if existing["withdrawn"]:
        # 幂等：重复撤回直接返回当前状态。
        return calibration_out(existing)

    now = int(time.time())
    conn.execute(
        "UPDATE calibrations SET withdrawn = 1, updated_at = ? WHERE number = ?",
        (now, number),
    )
    row = conn.execute(
        "SELECT * FROM calibrations WHERE number = ?", (number,)
    ).fetchone()
    _bump_revision(conn, existing["point"])
    recompute_hours(
        conn, existing["point"], hours_touching(existing["start_ts"], existing["end_ts"])
    )
    return calibration_out(row)


# --------------------------------------------------------------------------- #
# 小时等效声级计算
# --------------------------------------------------------------------------- #
def _active_calibrations(
    conn: sqlite3.Connection, point: str, role: str
) -> list[Calibration]:
    rows = conn.execute(
        "SELECT * FROM calibrations WHERE point = ? AND role = ? AND withdrawn = 0 "
        "ORDER BY start_ts",
        (point, role),
    ).fetchall()
    return [
        Calibration(
            number=r["number"],
            point=r["point"],
            role=r["role"],
            start_ts=r["start_ts"],
            end_ts=r["end_ts"],
            offset_db=r["offset_db"],
            withdrawn=False,
        )
        for r in rows
    ]


def _adjust_reading(
    reading: Reading, calibrations: list[Calibration]
) -> list[tuple[int, int, float]]:
    """把一条读数按校准区间切成若干 (起点, 终点, 叠加偏移后的分贝) 片段。

    校准单同仪器互不重叠，因此任一秒最多命中一个偏移；未命中校准的片段偏移为 0。
    """
    segments: list[tuple[int, int, float]] = []
    cursor = reading.start_ts
    for cal in calibrations:
        if cal.end_ts <= cursor:
            continue
        if cal.start_ts >= reading.end_ts:
            break
        overlap_start = max(cursor, cal.start_ts)
        overlap_end = min(reading.end_ts, cal.end_ts)
        if overlap_start < overlap_end:
            if cursor < overlap_start:
                segments.append((cursor, overlap_start, reading.db_value))
            segments.append(
                (overlap_start, overlap_end, reading.db_value + cal.offset_db)
            )
            cursor = overlap_end
    if cursor < reading.end_ts:
        segments.append((cursor, reading.end_ts, reading.db_value))
    return segments


def _hour_slots(
    conn: sqlite3.Connection, point: str, hour_start: int
) -> tuple[list[float], list[int]]:
    """逐秒计算测点小时内每一声能槽位。

    返回 ``(chosen_energy, chosen_role)``：能量 -1 表示该秒未被任何仪器覆盖，
    角色 1 = 主表、2 = 备表，便于同时得到覆盖秒数与主备占比。
    """
    hour_end = hour_start + SECONDS_PER_HOUR
    rows = conn.execute(
        "SELECT * FROM readings WHERE point = ? AND start_ts < ? AND end_ts > ? "
        "ORDER BY start_ts, role",
        (point, hour_end, hour_start),
    ).fetchall()

    calibrations = {
        Role.PRIMARY.value: _active_calibrations(conn, point, Role.PRIMARY.value),
        Role.BACKUP.value: _active_calibrations(conn, point, Role.BACKUP.value),
    }

    # chosen_energy[秒在小时内的偏移] = 该秒计入的声能；-1 表示尚未覆盖。
    chosen_energy: list[float] = [-1.0] * SECONDS_PER_HOUR
    chosen_role: list[int] = [0] * SECONDS_PER_HOUR  # 1=primary, 2=backup

    for row in rows:
        reading = Reading(
            number=row["number"],
            point=row["point"],
            role=row["role"],
            start_ts=row["start_ts"],
            end_ts=row["end_ts"],
            db_value=row["db_value"],
        )
        role_rank = 1 if reading.role == Role.PRIMARY.value else 2
        for seg_start, seg_end, adjusted_db in _adjust_reading(
            reading, calibrations[reading.role]
        ):
            lo = max(seg_start, hour_start)
            hi = min(seg_end, hour_end)
            energy = 10.0 ** (_ENERGY_REF_FACTOR * adjusted_db)
            for sec in range(lo - hour_start, hi - hour_start):
                # 主表优先：主表已覆盖的秒不再被备表替换；备表只补缺口。
                if chosen_energy[sec] < 0:
                    chosen_energy[sec] = energy
                    chosen_role[sec] = role_rank
                elif chosen_role[sec] > role_rank:
                    chosen_energy[sec] = energy
                    chosen_role[sec] = role_rank

    return chosen_energy, chosen_role


def _result_from_slots(
    point: str,
    hour_start: int,
    chosen_energy: list[float],
    chosen_role: list[int],
) -> dict | None:
    """把逐秒槽位汇总为单测点小时结果；无任何覆盖返回 None。"""
    covered = [e for e in chosen_energy if e >= 0.0]
    if not covered:
        return None

    primary_seconds = sum(1 for r in chosen_role if r == 1)
    backup_seconds = sum(1 for r in chosen_role if r == 2)
    mean_energy = sum(covered) / len(covered)
    leq_db = 10.0 * math.log10(mean_energy)

    return {
        "point": point,
        "hour_start": hour_start,
        "leq_db": leq_db,
        "covered_seconds": len(covered),
        "primary_seconds": primary_seconds,
        "backup_seconds": backup_seconds,
    }


def _compute_hour(
    conn: sqlite3.Connection, point: str, hour_start: int
) -> dict | None:
    """计算单个测点单个 UTC 小时的结果；无任何覆盖返回 None。"""
    chosen_energy, chosen_role = _hour_slots(conn, point, hour_start)
    return _result_from_slots(point, hour_start, chosen_energy, chosen_role)


def _affected_background_bindings(
    conn: sqlite3.Connection, point: str, hour_starts: list[int] | range
) -> list[tuple[str, int, str]]:
    """找出把 ``point`` 作为任一端的生效背景绑定，且其日期触及受影响小时。"""
    hours = list(hour_starts)
    if not hours:
        return []
    lo, hi = min(hours), max(hours)
    day_lo = (lo // SECONDS_PER_DAY) * SECONDS_PER_DAY
    day_hi = (hi // SECONDS_PER_DAY) * SECONDS_PER_DAY + SECONDS_PER_DAY
    rows = conn.execute(
        "SELECT construction_point, day_start, background_point FROM background_bindings "
        "WHERE active = 1 AND day_start >= ? AND day_start < ? "
        "AND (construction_point = ? OR background_point = ?)",
        (day_lo, day_hi, point, point),
    ).fetchall()
    return [
        (r["construction_point"], r["day_start"], r["background_point"]) for r in rows
    ]


def recompute_hours(
    conn: sqlite3.Connection, point: str, hour_starts: list[int] | range
) -> None:
    """重算指定测点受影响的小时，并以新结果替换旧结果（无覆盖则删除旧行）。

    若该测点参与了生效的背景点绑定，则只重算绑定日期内、本次实际受影响的
    小时对应的背景扣除结果，并与单测点结果在同一事务内一起提交。
    """
    hours = list(hour_starts)
    now = int(time.time())
    for hour_start in hours:
        conn.execute(
            "DELETE FROM hourly_results WHERE point = ? AND hour_start = ?",
            (point, hour_start),
        )
        result = _compute_hour(conn, point, hour_start)
        if result is not None:
            conn.execute(
                "INSERT INTO hourly_results (point, hour_start, leq_db, covered_seconds, "
                "primary_seconds, backup_seconds, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    result["point"],
                    result["hour_start"],
                    result["leq_db"],
                    result["covered_seconds"],
                    result["primary_seconds"],
                    result["backup_seconds"],
                    now,
                ),
            )

    hour_set = set(hours)
    for construction_point, day_start, background_point in _affected_background_bindings(
        conn, point, hours
    ):
        affected = [
            h for h in day_hours(day_start) if h in hour_set
        ]
        recompute_background_hours(
            conn,
            construction_point,
            day_start,
            background_point,
            affected,
        )


# --------------------------------------------------------------------------- #
# 背景点扣除：按日核算
# --------------------------------------------------------------------------- #
def _common_mean_energy(
    construction_energy: list[float],
    background_energy: list[float],
) -> tuple[float | None, float | None, int]:
    """只取两点共同覆盖的秒，分别求平均声能。

    返回 ``(施工点共同平均声能, 背景点共同平均声能, 共同覆盖秒数)``。
    """
    construction_sum = 0.0
    background_sum = 0.0
    common = 0
    for c_energy, b_energy in zip(construction_energy, background_energy):
        if c_energy >= 0.0 and b_energy >= 0.0:
            construction_sum += c_energy
            background_sum += b_energy
            common += 1
    if common == 0:
        return None, None, 0
    return construction_sum / common, background_sum / common, common


def _estimate_hour(
    construction_energy: list[float],
    background_energy: list[float],
) -> dict:
    """对一个小时给出背景扣除估算或无法估算的原因。"""
    construction_mean, background_mean, common = _common_mean_energy(
        construction_energy, background_energy
    )
    construction_leq = (
        10.0 * math.log10(construction_mean)
        if construction_mean is not None
        else None
    )
    background_leq = (
        10.0 * math.log10(background_mean)
        if background_mean is not None
        else None
    )

    def _unavailable(reason: str) -> dict:
        return {
            "estimated": False,
            "reason": reason,
            "leq_db": None,
            "common_covered_seconds": common,
            "construction_common_leq_db": construction_leq,
            "background_common_leq_db": background_leq,
        }

    if common == 0:
        return _unavailable("该小时两点没有共同覆盖的秒，无法按共同覆盖时段核算")
    if common < MIN_COMMON_SECONDS:
        return _unavailable(
            f"共同覆盖只有 {common} 秒，未达到 {MIN_COMMON_SECONDS} 秒，无法估算"
        )
    assert construction_leq is not None and background_leq is not None
    difference = construction_leq - background_leq
    if difference < MIN_LEVEL_DIFFERENCE_DB:
        if difference <= 0:
            cause = "施工点声级未高于背景点"
        else:
            cause = "声级差不满足要求"
        return _unavailable(
            f"施工点与背景点的等效声级只相差 {difference:.2f} dB"
            f"（{cause}），未达到 {MIN_LEVEL_DIFFERENCE_DB:g} dB，无法按背景扣除估算"
        )
    if construction_mean <= background_mean:
        return _unavailable("施工点平均声能未高于背景点，无法相减")
    leq_db = 10.0 * math.log10(construction_mean - background_mean)
    return {
        "estimated": True,
        "reason": None,
        "leq_db": leq_db,
        "common_covered_seconds": common,
        "construction_common_leq_db": construction_leq,
        "background_common_leq_db": background_leq,
    }


def _build_background_hour_from_slots(
    construction_point: str,
    background_point: str,
    hour_start: int,
    construction_slots: tuple[list[float], list[int]],
    background_slots: tuple[list[float], list[int]],
) -> dict:
    """由预计算的逐秒槽位组装某小时的单测点快照与背景扣除结果。"""
    construction_energy, construction_role = construction_slots
    background_energy, background_role = background_slots
    return {
        "construction_point": construction_point,
        "background_point": background_point,
        "hour_start": hour_start,
        "construction": _result_from_slots(
            construction_point, hour_start, construction_energy, construction_role
        ),
        "background": _result_from_slots(
            background_point, hour_start, background_energy, background_role
        ),
        "estimate": _estimate_hour(construction_energy, background_energy),
    }


def _build_background_hour(
    conn: sqlite3.Connection,
    construction_point: str,
    background_point: str,
    hour_start: int,
) -> dict:
    """组装某个小时背景扣除所需的单测点快照、共同覆盖与估算结果。

    两点各自按现有校准和主备规则取数，单测点结果与共同覆盖均来自同一组
    逐秒槽位，保证与已保存的小时结果一致。
    """
    return _build_background_hour_from_slots(
        construction_point,
        background_point,
        hour_start,
        _hour_slots(conn, construction_point, hour_start),
        _hour_slots(conn, background_point, hour_start),
    )


def _insert_background_hour(
    conn: sqlite3.Connection,
    construction_point: str,
    day_start: int,
    background_point: str,
    hour: dict,
    now: int,
) -> None:
    construction = hour["construction"] or {}
    background = hour["background"] or {}
    estimate = hour["estimate"]
    conn.execute(
        "INSERT OR REPLACE INTO background_hourly_results ("
        "construction_point, day_start, background_point, hour_start, "
        "construction_leq_db, construction_covered_seconds, "
        "construction_primary_seconds, construction_backup_seconds, "
        "background_leq_db, background_covered_seconds, "
        "background_primary_seconds, background_backup_seconds, "
        "construction_common_leq_db, background_common_leq_db, "
        "common_covered_seconds, leq_db, estimated, reason, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            construction_point,
            day_start,
            background_point,
            hour["hour_start"],
            construction.get("leq_db"),
            construction.get("covered_seconds", 0),
            construction.get("primary_seconds", 0),
            construction.get("backup_seconds", 0),
            background.get("leq_db"),
            background.get("covered_seconds", 0),
            background.get("primary_seconds", 0),
            background.get("backup_seconds", 0),
            estimate["construction_common_leq_db"],
            estimate["background_common_leq_db"],
            estimate["common_covered_seconds"],
            estimate["leq_db"],
            1 if estimate["estimated"] else 0,
            estimate["reason"],
            now,
        ),
    )


def recompute_background_hours(
    conn: sqlite3.Connection,
    construction_point: str,
    day_start: int,
    background_point: str,
    hour_starts: list[int],
    *,
    slots: dict[int, tuple[list[float], list[float]]] | None = None,
) -> None:
    """重算并落库某个生效绑定下受影响的小时（逐小时、只处理传入的小时）。

    切换背景点时的绑定写入由 ``switch_background_point`` 在同一事务内完成。
    ``slots`` 可传入预先算好的逐秒能量槽位，避免在写事务内重复扫描原始读数。
    """
    if not hour_starts:
        return
    now = int(time.time())

    # 只删除本次实际受影响的小时，区间内未受影响的小时结果保持不变。
    for hour_start in hour_starts:
        conn.execute(
            "DELETE FROM background_hourly_results "
            "WHERE construction_point = ? AND day_start = ? AND background_point = ? "
            "AND hour_start = ?",
            (construction_point, day_start, background_point, hour_start),
        )

    for hour_start in hour_starts:
        if slots is not None:
            construction_slots, background_slots = slots[hour_start]
            hour = _build_background_hour_from_slots(
                construction_point,
                background_point,
                hour_start,
                construction_slots,
                background_slots,
            )
        else:
            hour = _build_background_hour(
                conn, construction_point, background_point, hour_start
            )
        # 两点在该小时都没有任何覆盖时不保留结果行。
        if hour["construction"] is None and hour["background"] is None:
            continue
        _insert_background_hour(
            conn, construction_point, day_start, background_point, hour, now
        )


# --------------------------------------------------------------------------- #
# 背景点绑定：切换、查询
# --------------------------------------------------------------------------- #
def _active_binding(
    conn: sqlite3.Connection, construction_point: str, day_start: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM background_bindings "
        "WHERE construction_point = ? AND day_start = ? AND active = 1",
        (construction_point, day_start),
    ).fetchone()


def _day_snapshots(
    conn: sqlite3.Connection, point: str, day_start: int
) -> dict[int, dict]:
    """取测点全天 24 个已保存的单测点小时结果（只含实际有覆盖的小时）。"""
    rows = conn.execute(
        "SELECT * FROM hourly_results WHERE point = ? AND hour_start >= ? "
        "AND hour_start < ? ORDER BY hour_start",
        (point, day_start, day_start + SECONDS_PER_DAY),
    ).fetchall()
    return {row["hour_start"]: row for row in rows}


def verify_binding_snapshot(
    conn: sqlite3.Connection,
    construction_point: str,
    day_start: int,
    background_point: str,
    construction_counts: dict[int, int],
    background_counts: dict[int, int],
    construction_revision: int,
    background_revision: int,
) -> None:
    """校验全天核算期间没有遗漏已成功提交的变更。

    核算在写事务外基于已保存的小时结果快照进行；提交前核对两点数据版本号。
    有任何变更（补报读数、登记 / 修改 / 撤回校准单）未被纳入，就要求重试。
    """
    current_construction = get_point_revision(conn, construction_point)
    current_background = get_point_revision(conn, background_point)
    if (
        current_construction != construction_revision
        or current_background != background_revision
    ):
        raise RetryError(
            "全天核算期间相关测点的读数或校准单发生了已提交的变更，"
            "未能纳入本次结果，请重试"
        )

    current_construction_rows = _day_snapshots(conn, construction_point, day_start)
    current_background_rows = _day_snapshots(conn, background_point, day_start)
    if set(current_construction_rows) != set(construction_counts) or set(
        current_background_rows
    ) != set(background_counts):
        raise RetryError(
            "全天核算期间相关测点的小时结果已更新，未能纳入本次结果，请重试"
        )
    for hour_start, count in construction_counts.items():
        if current_construction_rows[hour_start]["covered_seconds"] != count:
            raise RetryError("全天核算期间的读数变更未纳入，请重试")
    for hour_start, count in background_counts.items():
        if current_background_rows[hour_start]["covered_seconds"] != count:
            raise RetryError("全天核算期间的读数变更未纳入，请重试")


def switch_background_point(
    conn: sqlite3.Connection,
    construction_point: str,
    day_start: int,
    background_point: str,
) -> dict:
    """切换施工测点在某个 UTC 日期的背景点，并保存背景点与全天结果。

    全天核算在写事务外基于已保存的小时结果快照计算，提交时在写事务内重新
    校验版本；直接复用 ``hourly_results`` 中已提交的单测点小时结果，
    因此此前已成功写入的相关变更都会被纳入。
    """
    if construction_point == background_point:
        raise ValidationError("背景点不能与施工测点相同")

    # 目前该日期下生效的（原）背景点，用于比较是否需要切换。
    existing = _active_binding(conn, construction_point, day_start)
    previous = existing["background_point"] if existing is not None else None

    # 必须先读版本号、再读快照：若期间有变更提交，快照可能已含变更而版本号偏旧，
    # 提交前校验会判定为“未纳入”并要求重试（保守方向安全）；
    # 反过来先读快照再读版本号则会漏判未纳入的变更。
    construction_revision = get_point_revision(conn, construction_point)
    background_revision = get_point_revision(conn, background_point)
    construction_rows = _day_snapshots(conn, construction_point, day_start)
    background_rows = _day_snapshots(conn, background_point, day_start)
    construction_counts = {
        hour: row["covered_seconds"] for hour, row in construction_rows.items()
    }
    background_counts = {
        hour: row["covered_seconds"] for hour, row in background_rows.items()
    }

    # 全天核算可能较慢：逐小时读取原始数据并定位相减后的声能，不占用写锁。
    # 结果先放在内存，随后在短写事务内重新校验并一次性落库。
    slots = {
        hour_start: (
            _hour_slots(conn, construction_point, hour_start),
            _hour_slots(conn, background_point, hour_start),
        )
        for hour_start in day_hours(day_start)
    }

    with write_transaction(conn):
        verify_binding_snapshot(
            conn,
            construction_point,
            day_start,
            background_point,
            construction_counts,
            background_counts,
            construction_revision,
            background_revision,
        )
        # 把内存中的快照与当前绑定一次性写入；与校验同事务提交。
        conn.execute(
            "UPDATE background_bindings SET active = 0 "
            "WHERE construction_point = ? AND day_start = ? AND active = 1",
            (construction_point, day_start),
        )
        conn.execute(
            "INSERT INTO background_bindings "
            "(construction_point, day_start, background_point, active, created_at) "
            "VALUES (?, ?, ?, 1, ?)",
            (construction_point, day_start, background_point, int(time.time())),
        )
        recompute_background_hours(
            conn,
            construction_point,
            day_start,
            background_point,
            list(day_hours(day_start)),
            slots=slots,
        )

    binding = _active_binding(conn, construction_point, day_start)
    return {
        "construction_point": construction_point,
        "day": day_start,
        "background_point": binding["background_point"],
        "previous_background_point": previous,
        "switched": previous != background_point,
    }


def _background_hour_out(row: sqlite3.Row) -> dict:
    return {
        "hour_start": row["hour_start"],
        "construction": {
            "leq_db": row["construction_leq_db"],
            "covered_seconds": row["construction_covered_seconds"],
            "primary_seconds": row["construction_primary_seconds"],
            "backup_seconds": row["construction_backup_seconds"],
        },
        "background": {
            "leq_db": row["background_leq_db"],
            "covered_seconds": row["background_covered_seconds"],
            "primary_seconds": row["background_primary_seconds"],
            "backup_seconds": row["background_backup_seconds"],
        },
        "common_covered_seconds": row["common_covered_seconds"],
        "construction_common_leq_db": row["construction_common_leq_db"],
        "background_common_leq_db": row["background_common_leq_db"],
        "estimated": bool(row["estimated"]),
        "leq_db": row["leq_db"],
        "reason": row["reason"],
    }


def get_background_day(
    conn: sqlite3.Connection, construction_point: str, day_start: int
) -> dict | None:
    """按施工测点与 UTC 日期返回当天已保存的背景点逐小时结果。

    读取当前生效绑定；更换背景点期间，查询仍按原背景点已提交的结果供出，
    直到新绑定与全天结果在同一个事务里提交为止。
    """
    binding = _active_binding(conn, construction_point, day_start)
    if binding is None:
        return None
    background_point = binding["background_point"]
    rows = conn.execute(
        "SELECT * FROM background_hourly_results "
        "WHERE construction_point = ? AND day_start = ? AND background_point = ? "
        "AND hour_start >= ? AND hour_start < ? ORDER BY hour_start",
        (
            construction_point,
            day_start,
            background_point,
            day_start,
            day_start + SECONDS_PER_DAY,
        ),
    ).fetchall()
    return {
        "construction_point": construction_point,
        "day": day_start,
        "background_point": background_point,
        "hours": [_background_hour_out(row) for row in rows],
    }


def get_hour_result(
    conn: sqlite3.Connection, point: str, hour_start: int
) -> dict | None:
    row = conn.execute(
        "SELECT * FROM hourly_results WHERE point = ? AND hour_start = ?",
        (point, hour_start),
    ).fetchone()
    if row is None:
        return None
    return {
        "point": row["point"],
        "hour_start": row["hour_start"],
        "leq_db": row["leq_db"],
        "covered_seconds": row["covered_seconds"],
        "primary_seconds": row["primary_seconds"],
        "backup_seconds": row["backup_seconds"],
    }


def list_hour_results(
    conn: sqlite3.Connection, point: str, start_hour: int, end_hour: int
) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM hourly_results WHERE point = ? AND hour_start >= ? AND hour_start < ? "
        "ORDER BY hour_start",
        (point, start_hour, end_hour),
    ).fetchall()
    return [
        {
            "point": r["point"],
            "hour_start": r["hour_start"],
            "leq_db": r["leq_db"],
            "covered_seconds": r["covered_seconds"],
            "primary_seconds": r["primary_seconds"],
            "backup_seconds": r["backup_seconds"],
        }
        for r in rows
    ]


def list_readings(conn: sqlite3.Connection, point: str | None) -> list[dict]:
    if point is None:
        rows = conn.execute("SELECT * FROM readings ORDER BY point, start_ts").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM readings WHERE point = ? ORDER BY start_ts", (point,)
        ).fetchall()
    return [reading_out(r) for r in rows]


def list_calibrations(conn: sqlite3.Connection, point: str | None) -> list[dict]:
    if point is None:
        rows = conn.execute(
            "SELECT * FROM calibrations ORDER BY point, start_ts"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM calibrations WHERE point = ? ORDER BY start_ts", (point,)
        ).fetchall()
    return [calibration_out(r) for r in rows]
