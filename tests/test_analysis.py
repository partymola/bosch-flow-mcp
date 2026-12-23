"""Tests for battery trend analysis."""

import json
from unittest.mock import patch

import pytest

from tests.conftest import FAKE_BATTERY_ID, FAKE_BIKE_ID, FAKE_BIKE_ID_2


@pytest.fixture(autouse=True)
def require_auth_bypass(monkeypatch, tmp_path):
    tokens_path = tmp_path / "tokens.json"
    tokens_path.write_text(json.dumps({"access_token": "fake", "expiry": 9999999999}))
    monkeypatch.setattr("bosch_flow_mcp.helpers.BOSCH_TOKENS_PATH", tokens_path)


@pytest.fixture(autouse=True)
def patch_auto_sync():
    with patch("bosch_flow_mcp.tools.analysis_tools.auto_sync_if_stale"):
        yield


@pytest.fixture(autouse=True)
def patch_db_path(populated_db, tmp_path, monkeypatch):
    import bosch_flow_mcp.db as db_module

    db_file = tmp_path / "test_analysis.db"
    conn = db_module.get_db(db_file)
    for table in ["batteries", "bikes", "sync_log"]:
        rows = populated_db.execute(f"SELECT * FROM {table}").fetchall()
        if rows:
            cols = [
                d[0] for d in populated_db.execute(f"SELECT * FROM {table} LIMIT 0").description
            ]
            placeholders = ",".join(["?"] * len(cols))
            conn.executemany(
                f"INSERT OR IGNORE INTO {table} ({','.join(cols)}) VALUES ({placeholders})",
                [tuple(r) for r in rows],
            )
    conn.commit()
    conn.close()
    monkeypatch.setattr(db_module, "DB_PATH", db_file)
    yield


async def test_battery_trends_monthly():
    from bosch_flow_mcp.tools.analysis_tools import bosch_battery_trends

    result = await bosch_battery_trends(period="monthly")
    data = json.loads(result)
    assert "trends" in data
    assert data["period"] == "monthly"
    assert len(data["trends"]) > 0
    # Should have both March and April entries
    periods = {t["period"] for t in data["trends"]}
    assert "2026-03" in periods
    assert "2026-04" in periods


async def test_battery_trends_weekly():
    from bosch_flow_mcp.tools.analysis_tools import bosch_battery_trends

    result = await bosch_battery_trends(period="weekly")
    data = json.loads(result)
    assert len(data["trends"]) > 1  # Multiple weeks


async def test_battery_trends_shows_cycle_growth():
    from bosch_flow_mcp.tools.analysis_tools import bosch_battery_trends

    result = await bosch_battery_trends(period="monthly")
    data = json.loads(result)
    # Each period should show charge cycle growth
    for trend in data["trends"]:
        if trend["charge_cycles_added"] is not None:
            assert trend["charge_cycles_added"] >= 0


async def _cycles_added(snapshots, **args):
    """(battery, period, cycles added), from only these (bike, battery, day, cycles)."""
    from bosch_flow_mcp import db
    from bosch_flow_mcp.tools.analysis_tools import bosch_battery_trends

    conn = db.get_db()
    conn.execute("DELETE FROM batteries")
    for bike, battery, day, cycles in snapshots:
        reading = {"battery_id": battery, "numberOfFullChargeCycles": {"total": cycles}}
        db.save_battery_snapshot(conn, bike, reading, f"{day}T08:00:00+00:00")
    conn.commit()
    conn.close()
    data = json.loads(await bosch_battery_trends(**args))
    return [(t["battery_id"], t["period"], t["charge_cycles_added"]) for t in data["trends"]]


async def test_cycles_between_periods_are_counted_in_the_period_they_are_first_seen():
    days = [("2026-01-01", 10), ("2026-01-20", 12), ("2026-02-10", 20), ("2026-02-25", 21)]
    snapshots = [("A", "b", day, cycles) for day, cycles in [*days, ("2026-04-15", 40)]]
    assert await _cycles_added(snapshots) == [
        ("b", "2026-01", 2),
        ("b", "2026-02", 9),
        ("b", "2026-04", 19),
    ]


async def test_a_first_period_with_one_reading_has_nothing_to_count_from():
    assert await _cycles_added([("A", "b", "2026-01-01", 10)]) == [("b", "2026-01", None)]


@pytest.mark.parametrize(
    "start,added", [("2026-02-01", 9), ("2026-02-15", 3)], ids=["period", "mid-period"]
)
async def test_the_first_period_of_a_range_counts_from_the_reading_before_it(start, added):
    snapshots = [
        ("A", "b", "2026-01-20", 12),
        ("A", "b", "2026-02-10", 18),
        ("A", "b", "2026-02-25", 21),
    ]
    assert await _cycles_added(snapshots, start_date=start) == [("b", "2026-02", added)]


async def test_readings_before_the_range_are_not_reported_as_part_of_it():
    from bosch_flow_mcp.tools.analysis_tools import bosch_battery_trends

    data = json.loads(await bosch_battery_trends(start_date="2026-04-02"))
    assert data["data_points"] == 1
    assert [(t["snapshots"], t["charge_cycles_start"]) for t in data["trends"]] == [(1, 15)]


async def test_cycles_are_counted_from_the_same_battery_on_the_same_bike():
    snapshots = [
        ("A", "b1", "2026-01-01", 10),
        ("A", "b2", "2026-01-01", 100),
        ("B", "b1", "2026-01-01", 50),
        ("A", "b1", "2026-02-01", 13),
        ("A", "b2", "2026-02-01", 101),
        ("B", "b1", "2026-02-01", 57),
    ]
    added = await _cycles_added(snapshots, start_date="2026-02")
    assert added == [("b1", "2026-02", 3), ("b2", "2026-02", 1), ("b1", "2026-02", 7)]


async def test_a_reading_with_no_cycle_count_does_not_stand_in_for_the_one_before_it():
    snapshots = [
        ("A", "b", "2026-01-01", 10),
        ("A", "b", "2026-02-01", None),
        ("A", "b", "2026-03-01", 14),
    ]
    assert await _cycles_added(snapshots) == [
        ("b", "2026-01", None),
        ("b", "2026-02", None),
        ("b", "2026-03", 4),
    ]
    assert await _cycles_added(snapshots, start_date="2026-03") == [("b", "2026-03", 4)]


async def test_a_period_with_no_cycles_ridden_counts_none_rather_than_unknown():
    snapshots = [("A", "b", "2026-01-01", 10), ("A", "b", "2026-02-01", 10)]
    assert await _cycles_added(snapshots) == [("b", "2026-01", None), ("b", "2026-02", 0)]


async def test_the_next_period_counts_from_the_last_reading_and_not_the_highest():
    snapshots = [
        ("A", "b", "2026-01-01", 100),
        ("A", "b", "2026-01-20", 2),
        ("A", "b", "2026-02-01", 6),
    ]
    assert (await _cycles_added(snapshots))[1] == ("b", "2026-02", 4)


async def test_a_counter_that_went_back_is_counted_within_its_period():
    """Counted from the reading before, it would come out negative."""
    snapshots = [
        ("A", "b", "2026-01-01", 100),
        ("A", "b", "2026-02-01", 0),
        ("A", "b", "2026-02-20", 3),
        ("A", "b", "2026-03-20", 5),
    ]
    assert await _cycles_added(snapshots) == [
        ("b", "2026-01", None),
        ("b", "2026-02", 3),
        ("b", "2026-03", 2),
    ]


async def test_a_counter_that_restarted_and_passed_the_old_count_is_counted_within_its_period():
    """Counted from the reading before, only the 20 past it would show."""
    snapshots = [
        ("A", "b", "2026-01-01", 100),
        ("A", "b", "2026-02-01", 0),
        ("A", "b", "2026-02-20", 120),
    ]
    assert (await _cycles_added(snapshots))[1] == ("b", "2026-02", 120)


async def test_battery_trends_filtered_by_bike():
    from bosch_flow_mcp import db
    from bosch_flow_mcp.tools.analysis_tools import bosch_battery_trends

    conn = db.get_db()
    db.save_battery_snapshot(
        conn, FAKE_BIKE_ID_2, {"battery_id": FAKE_BATTERY_ID}, "2026-03-15T08:00:00+00:00"
    )
    conn.commit()
    conn.close()

    data = json.loads(await bosch_battery_trends(bike_id=FAKE_BIKE_ID))
    assert data["bike_id"] == FAKE_BIKE_ID
    assert data["data_points"] == 6
    assert {t["bike_id"] for t in data["trends"]} == {FAKE_BIKE_ID}
    data = json.loads(await bosch_battery_trends())
    assert data["data_points"] == 7
    assert {t["bike_id"] for t in data["trends"]} == {FAKE_BIKE_ID, FAKE_BIKE_ID_2}


async def test_battery_trends_include_the_end_date():
    from bosch_flow_mcp.tools.analysis_tools import bosch_battery_trends

    result = await bosch_battery_trends(start_date="2026-04-07", end_date="2026-04-07")
    data = json.loads(result)
    assert data["data_points"] == 1
    assert [t["period"] for t in data["trends"]] == ["2026-04"]


async def test_battery_trends_with_only_an_end_date_go_back_to_the_first():
    from bosch_flow_mcp import db
    from bosch_flow_mcp.tools.analysis_tools import bosch_battery_trends

    conn = db.get_db()
    db.save_battery_snapshot(
        conn, FAKE_BIKE_ID, {"battery_id": FAKE_BATTERY_ID}, "2020-01-15T08:00:00+00:00"
    )
    conn.commit()
    conn.close()

    result = await bosch_battery_trends(end_date="2026-03-31")
    assert [t["period"] for t in json.loads(result)["trends"]] == ["2020-01", "2026-03"]


async def test_battery_trends_no_data(tmp_path, monkeypatch):
    """Returns helpful message when no data is in the cache."""
    import bosch_flow_mcp.db as db_module

    db_file = tmp_path / "empty.db"
    db_module.get_db(db_file).close()
    monkeypatch.setattr(db_module, "DB_PATH", db_file)

    from bosch_flow_mcp.tools.analysis_tools import bosch_battery_trends

    result = await bosch_battery_trends()
    data = json.loads(result)
    assert data["message"] == "No battery data found. Run bosch_sync first."


@pytest.mark.parametrize(
    "dates",
    [
        {"start_date": "2026-05"},
        {"start_date": "2026-03-20", "end_date": "2026-03-21"},
        {"end_date": "2020-01"},
    ],
    ids=["start-only", "both", "end-only"],
)
async def test_a_range_with_no_data_says_so_rather_than_to_sync(dates):
    """A sync adds nothing to a range the cache already covers."""
    from bosch_flow_mcp.tools.analysis_tools import bosch_battery_trends

    data = json.loads(await bosch_battery_trends(**dates))
    assert data["message"] == "No battery data in that date range."
    assert data["trends"] == []


@pytest.mark.parametrize("dates", [{}, {"start_date": "30d"}], ids=["no-range", "range"])
async def test_an_empty_cache_says_why_the_last_sync_left_it_empty(tmp_path, monkeypatch, dates):
    """A range says the range is empty, so without this a failed sync goes unmentioned."""
    from bosch_flow_mcp import db
    from bosch_flow_mcp.tools.analysis_tools import bosch_battery_trends

    db_file = tmp_path / "empty.db"
    conn = db.get_db(db_file)
    db.log_sync(conn, "batteries", "auth_error", 0, "Run: bosch-flow-mcp auth")
    conn.close()
    monkeypatch.setattr(db, "DB_PATH", db_file)

    data = json.loads(await bosch_battery_trends(**dates))
    assert data["data_status"] == "auth_error"
    assert data["note"] == "Run: bosch-flow-mcp auth"
    assert data["trends"] == []


async def test_an_empty_range_adds_no_note_after_a_good_sync():
    from bosch_flow_mcp.tools.analysis_tools import bosch_battery_trends

    data = json.loads(await bosch_battery_trends(start_date="2026-05"))
    assert data["trends"] == []
    assert "note" not in data
