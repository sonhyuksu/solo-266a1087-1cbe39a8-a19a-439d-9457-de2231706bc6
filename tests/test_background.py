"""背景点扣除：按 UTC 日期指定 / 更换背景点，逐小时共同覆盖与声能扣除。"""
from __future__ import annotations

import math

from app.time_utils import parse_epoch_second

DAY = "2026-11-21"
H08 = "2026-11-21T08:00:00Z"
H09 = "2026-11-21T09:00:00Z"
T0830 = "2026-11-21T08:30:00Z"
T0900 = "2026-11-21T09:00:00Z"
T0930 = "2026-11-21T09:30:00Z"


def _reading(number, point, role, start, end, db):
    return {"point": point, "role": role, "start": start, "end": end, "db": db}


def _bind(client, day=DAY, background="BG", construction="SITE"):
    return client.put(
        f"/points/{construction}/background",
        params={"day": day},
        json={"background_point": background},
    )


def _day(client, day=DAY, construction="SITE"):
    return client.get(f"/points/{construction}/background", params={"day": day})


def _energy_sum(db: float, seconds: int) -> float:
    return 10 ** (0.1 * db) * seconds


def test_switch_saves_hourly_common_coverage_and_leq(client):
    # 施工点整小时 70 dB；背景点整小时 60 dB。
    client.put("/readings/S1", json=_reading("S1", "SITE", "primary", H08, T0900, 70.0))
    client.put("/readings/B1", json=_reading("B1", "BG", "primary", H08, T0900, 60.0))

    resp = _bind(client)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["construction_point"] == "SITE"
    assert body["background_point"] == "BG"
    assert body["day"] == "2026-11-21T00:00:00Z"
    assert body["switched"] is True
    assert body["previous_background_point"] is None

    result = _day(client)
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["background_point"] == "BG"
    assert len(data["hours"]) == 1
    hour = data["hours"][0]
    assert hour["hour"] == H08
    assert hour["common_covered_seconds"] == 3600
    assert hour["construction"]["covered_seconds"] == 3600
    assert hour["background"]["covered_seconds"] == 3600
    assert hour["estimated"] is True
    assert hour["reason"] is None
    # 10*lg((3600*10^7 - 3600*10^6)/3600) = 10*lg(9*10^6)
    expected = 10 * math.log10(9 * 10**6)
    assert abs(hour["leq_db"] - expected) < 1e-9
    assert abs(hour["construction_common_leq_db"] - 70.0) < 1e-9
    assert abs(hour["background_common_leq_db"] - 60.0) < 1e-9


def test_common_coverage_uses_only_intersection_seconds(client):
    # 施工点覆盖整小时 70 dB；背景点只覆盖前 30 分钟 60 dB。
    # 共同覆盖 1800 秒，平均声能只取这 1800 秒。
    client.put("/readings/S1", json=_reading("S1", "SITE", "primary", H08, T0900, 70.0))
    client.put("/readings/B1", json=_reading("B1", "BG", "primary", H08, T0830, 60.0))
    assert _bind(client).status_code == 200

    hour = _day(client).json()["hours"][0]
    assert hour["common_covered_seconds"] == 1800
    assert hour["construction"]["covered_seconds"] == 3600
    assert hour["background"]["covered_seconds"] == 1800
    assert hour["estimated"] is True
    # 施工点在共同 1800 秒上的等效声级仍是 70 dB。
    assert abs(hour["construction_common_leq_db"] - 70.0) < 1e-9
    expected = 10 * math.log10(9 * 10**6)
    assert abs(hour["leq_db"] - expected) < 1e-9


def test_shared_seconds_below_threshold_reports_reason(client):
    # 共同覆盖只有 1799 秒，低于 1800 秒。
    client.put("/readings/S1", json=_reading("S1", "SITE", "primary", H08, T0900, 70.0))
    client.put(
        "/readings/B1",
        json=_reading("B1", "BG", "primary", H08, "2026-11-21T08:29:59Z", 60.0),
    )
    assert _bind(client).status_code == 200

    hour = _day(client).json()["hours"][0]
    assert hour["common_covered_seconds"] == 1799
    assert hour["estimated"] is False
    assert hour["leq_db"] is None
    assert hour["reason"] is not None and "1800" in hour["reason"]


def test_level_difference_below_3db_reports_reason(client):
    # 施工点 62 dB，背景点 60 dB，只差 2 dB。
    client.put("/readings/S1", json=_reading("S1", "SITE", "primary", H08, T0900, 62.0))
    client.put("/readings/B1", json=_reading("B1", "BG", "primary", H08, T0900, 60.0))
    assert _bind(client).status_code == 200

    hour = _day(client).json()["hours"][0]
    assert hour["common_covered_seconds"] == 3600
    assert hour["estimated"] is False
    assert hour["leq_db"] is None
    assert hour["reason"] is not None and "3" in hour["reason"]


def test_exactly_3db_is_estimated(client):
    client.put("/readings/S1", json=_reading("S1", "SITE", "primary", H08, T0900, 63.0))
    client.put("/readings/B1", json=_reading("B1", "BG", "primary", H08, T0900, 60.0))
    assert _bind(client).status_code == 200

    hour = _day(client).json()["hours"][0]
    assert hour["estimated"] is True
    expected = 10 * math.log10(10**6.3 - 10**6.0)
    assert abs(hour["leq_db"] - expected) < 1e-9


def test_no_common_coverage_reports_reason(client):
    client.put("/readings/S1", json=_reading("S1", "SITE", "primary", H08, T0830, 70.0))
    client.put(
        "/readings/B1",
        json=_reading("B1", "BG", "primary", T0830, T0900, 60.0),
    )
    assert _bind(client).status_code == 200

    hour = _day(client).json()["hours"][0]
    assert hour["common_covered_seconds"] == 0
    assert hour["estimated"] is False
    assert hour["leq_db"] is None
    assert "共同覆盖" in hour["reason"]


def test_points_use_their_own_calibration_and_primary_backup_rules(client):
    # 施工点主表 70 dB + 校准 +5；备表补后半段 65 dB。
    client.put("/readings/S1", json=_reading("S1", "SITE", "primary", H08, T0830, 65.0))
    client.put("/readings/S2", json=_reading("S2", "SITE", "backup", T0830, T0900, 65.0))
    client.put(
        "/calibrations/SC1",
        json={
            "point": "SITE", "role": "primary",
            "start": H08, "end": T0830, "offset": 5.0,
        },
    )
    # 背景点主表 50 dB + 校准 +5，整小时。
    client.put("/readings/B1", json=_reading("B1", "BG", "primary", H08, T0900, 50.0))
    client.put(
        "/calibrations/BC1",
        json={
            "point": "BG", "role": "primary",
            "start": H08, "end": T0900, "offset": 5.0,
        },
    )
    assert _bind(client).status_code == 200

    hour = _day(client).json()["hours"][0]
    assert hour["construction"]["primary_seconds"] == 1800
    assert hour["construction"]["backup_seconds"] == 1800
    # (1800*10^7 + 1800*10^6.5)/3600
    expected_common = 10 * math.log10(
        (_energy_sum(70.0, 1800) + _energy_sum(65.0, 1800)) / 3600
    )
    assert abs(hour["construction_common_leq_db"] - expected_common) < 1e-9
    assert abs(hour["background_common_leq_db"] - 55.0) < 1e-9
    assert hour["estimated"] is True


def test_switch_background_keeps_previous_results_until_commit(client):
    client.put("/readings/S1", json=_reading("S1", "SITE", "primary", H08, T0900, 70.0))
    client.put("/readings/B1", json=_reading("B1", "BG1", "primary", H08, T0900, 60.0))
    client.put("/readings/B2", json=_reading("B2", "BG2", "primary", H08, T0900, 50.0))
    assert _bind(client, background="BG1").status_code == 200
    first = _day(client).json()
    assert first["background_point"] == "BG1"
    first_leq = first["hours"][0]["leq_db"]

    # 更换背景点：保存新背景点与全天结果。
    resp = _bind(client, background="BG2")
    assert resp.status_code == 200, resp.text
    assert resp.json()["previous_background_point"] == "BG1"
    after = _day(client).json()
    assert after["background_point"] == "BG2"
    assert after["hours"][0]["leq_db"] != first_leq
    assert abs(
        after["hours"][0]["leq_db"] - 10 * math.log10(10**7 - 10**5)
    ) < 1e-9


def test_switch_requires_retry_when_change_not_included(client, monkeypatch):
    client.put("/readings/S1", json=_reading("S1", "SITE", "primary", H08, T0900, 70.0))
    client.put("/readings/B1", json=_reading("B1", "BG", "primary", H08, T0900, 60.0))

    from app import services

    # 模拟全天核算期间另一请求成功提交了读数：提交前校验必须要求重试。
    original = services._day_snapshots

    def snapshots_then_conflict(conn, point, day_start):
        rows = original(conn, point, day_start)
        if point == "SITE" and not getattr(snapshots_then_conflict, "done", False):
            snapshots_then_conflict.done = True
            conn.execute(
                "INSERT INTO readings (number, point, role, start_ts, end_ts, db_value, "
                "created_at) VALUES ('LATE', 'SITE', 'primary', ?, ?, 80.0, 0)",
                (0, 1),
            )
            services._bump_revision(conn, "SITE")
        return rows

    monkeypatch.setattr(services, "_day_snapshots", snapshots_then_conflict)

    resp = _bind(client)
    assert resp.status_code == 409
    assert "重试" in resp.json()["detail"]
    # 失败时没有留下绑定或结果。
    assert _day(client).status_code == 404


def test_backfill_after_binding_recomputes_only_affected_hours(client, monkeypatch):
    # 施工点与背景点覆盖 08、09 两个小时。
    client.put(
        "/readings/S1",
        json=_reading("S1", "SITE", "primary", H08, "2026-11-21T10:00:00Z", 70.0),
    )
    client.put(
        "/readings/B1",
        json=_reading("B1", "BG", "primary", H08, "2026-11-21T10:00:00Z", 60.0),
    )
    assert _bind(client).status_code == 200
    before = _day(client).json()["hours"]
    assert [h["hour"] for h in before] == [H08, H09]

    from app import services

    # 记录写入侧实际重算了哪些背景小时。
    calls: list[tuple[str, str, list[int]]] = []
    original = services.recompute_background_hours

    def tracking(conn, construction_point, day_start, background_point, hour_starts, **kw):
        calls.append((construction_point, background_point, list(hour_starts)))
        return original(
            conn, construction_point, day_start, background_point, hour_starts, **kw
        )

    monkeypatch.setattr(services, "recompute_background_hours", tracking)

    # 绑定后补报背景点在 09:00-09:30 的读数：只有 09 点被重算。
    resp = client.put(
        "/readings/B2",
        json=_reading("B2", "BG", "backup", H09, T0930, 75.0),
    )
    assert resp.status_code == 200
    assert calls == [("SITE", "BG", [parse_epoch_second(H09)])]

    hours = {h["hour"]: h for h in _day(client).json()["hours"]}
    # 08 点结果不变（未受影响的小时不重算）。
    assert hours[H08] == before[0]
    # 09 点仍以主表为准（备表只补主表缺口），结果与前一致。
    assert hours[H09]["background"]["covered_seconds"] == 3600
    assert hours[H09]["background"]["backup_seconds"] == 0


def test_backfill_calibration_modification_and_withdraw_recompute(client):
    client.put("/readings/S1", json=_reading("S1", "SITE", "primary", H08, T0900, 70.0))
    client.put("/readings/B1", json=_reading("B1", "BG", "primary", H08, T0900, 60.0))
    client.put(
        "/calibrations/BC1",
        json={
            "point": "BG", "role": "primary",
            "start": H08, "end": T0900, "offset": 0.0,
        },
    )
    assert _bind(client).status_code == 200
    assert abs(_day(client).json()["hours"][0]["leq_db"] - 10 * math.log10(9 * 10**6)) < 1e-9

    # 修改背景点校准 +5：09 点结果跟着变化。
    client.put(
        "/calibrations/BC1",
        json={
            "point": "BG", "role": "primary",
            "start": H08, "end": T0900, "offset": 5.0,
        },
    )
    modified = _day(client).json()["hours"][0]
    assert abs(modified["background_common_leq_db"] - 65.0) < 1e-9
    assert abs(modified["leq_db"] - 10 * math.log10(10**7 - 10**6.5)) < 1e-9

    # 撤回校准：恢复未校准结果。
    client.post("/calibrations/BC1/withdraw")
    restored = _day(client).json()["hours"][0]
    assert abs(restored["leq_db"] - 10 * math.log10(9 * 10**6)) < 1e-9


def test_unbound_day_is_404(client):
    resp = _day(client)
    assert resp.status_code == 404


def test_background_point_cannot_equal_construction_point(client):
    resp = _bind(client, background="SITE")
    assert resp.status_code == 400


def test_invalid_day_is_400(client):
    resp = client.put(
        "/points/SITE/background",
        params={"day": "2026/11/21"},
        json={"background_point": "BG"},
    )
    assert resp.status_code == 400


def test_binding_is_scoped_by_utc_day(client):
    client.put("/readings/S1", json=_reading("S1", "SITE", "primary", H08, T0900, 70.0))
    client.put("/readings/B1", json=_reading("B1", "BG", "primary", H08, T0900, 60.0))
    assert _bind(client, day="2026-11-21").status_code == 200
    assert _bind(client, day="2026-11-22").status_code == 200
    assert _day(client, day="2026-11-21").json()["hours"][0]["hour"] == H08
    assert _day(client, day="2026-11-22").json()["hours"] == []


def test_readings_and_calibrations_allowed_after_binding(client):
    client.put("/readings/S1", json=_reading("S1", "SITE", "primary", H08, T0900, 70.0))
    client.put("/readings/B1", json=_reading("B1", "BG", "primary", H08, T0900, 60.0))
    assert _bind(client).status_code == 200

    # 绑定后仍可补报读数、登记 / 修改 / 撤回校准单。
    assert client.put(
        "/readings/B2", json=_reading("B2", "BG", "backup", H08, T0900, 55.0)
    ).status_code == 200
    assert client.put(
        "/calibrations/BC2",
        json={
            "point": "BG", "role": "primary",
            "start": H08, "end": T0900, "offset": 1.0,
        },
    ).status_code == 200
    assert client.put(
        "/calibrations/BC2",
        json={
            "point": "BG", "role": "primary",
            "start": "2026-11-21T08:15:00Z", "end": T0900, "offset": 2.0,
        },
    ).status_code == 200
    assert client.post("/calibrations/BC2/withdraw").status_code == 200

    hour = _day(client).json()["hours"][0]
    assert hour["estimated"] is True
    assert abs(hour["leq_db"] - 10 * math.log10(9 * 10**6)) < 1e-9
