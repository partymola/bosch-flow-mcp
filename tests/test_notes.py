"""Tests for empty-result note injection - explaining WHY a get-tool returned 0."""

import json
from unittest.mock import patch

import pytest

from bosch_flow_mcp import api, db
from bosch_flow_mcp.helpers import empty_data_note
from bosch_flow_mcp.tools import sync_tools
from tests.conftest import FAKE_BIKE_ID


@pytest.fixture
def note_db(tmp_path, monkeypatch):
    """An empty DB (no rows) wired into the get-tools, ready for sync_log rows."""
    db_path = tmp_path / "notes.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    conn = db.get_db(db_path)
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def _bypass_auth_and_autosync(tmp_path, monkeypatch):
    tokens = tmp_path / "tok.json"
    tokens.write_text(json.dumps({"access_token": "x", "expiry": 9999999999}))
    monkeypatch.setattr("bosch_flow_mcp.helpers.BOSCH_TOKENS_PATH", tokens)
    patches = [
        patch(f"bosch_flow_mcp.tools.{mod}.auto_sync_if_stale")
        for mod in (
            "analysis_tools",
            "battery_tools",
            "bike_tools",
            "component_tools",
            "service_tools",
        )
    ]
    for p in patches:
        p.start()
    yield
    for p in patches:
        p.stop()


# --- Unit: empty_data_note ---


def test_empty_data_note_unavailable(note_db):
    db.log_sync(note_db, "service", "unavailable", 0, "needs euda")
    assert empty_data_note(note_db, "service") == {
        "data_status": "unavailable",
        "note": "needs euda",
    }


def test_empty_data_note_ok_returns_empty(note_db):
    db.log_sync(note_db, "service", "ok", 0)
    assert empty_data_note(note_db, "service") == {}


def test_empty_data_note_no_sync_returns_empty(note_db):
    assert empty_data_note(note_db, "service") == {}


def test_empty_data_note_fallback_to_bikes(note_db):
    db.log_sync(note_db, "bikes", "empty", 0, "non-EU; switch client")
    note = empty_data_note(note_db, "batteries", fallback_type="bikes")
    assert note["data_status"] == "empty"
    assert "switch client" in note["note"]


# --- Integration: the three-way per get-tool ---


async def test_service_records_note_when_unavailable(note_db):
    db.log_sync(note_db, "service", "unavailable", 0, "needs euda client")
    from bosch_flow_mcp.tools.service_tools import bosch_get_service_records

    data = json.loads(await bosch_get_service_records())
    assert data["count"] == 0
    assert data["data_status"] == "unavailable"
    assert "euda" in data["note"]


async def test_service_records_no_note_when_ok(note_db):
    db.log_sync(note_db, "service", "ok", 0)
    from bosch_flow_mcp.tools.service_tools import bosch_get_service_records

    data = json.loads(await bosch_get_service_records())
    assert data["count"] == 0
    assert "note" not in data


async def test_bikes_note_when_euda_empty(note_db):
    db.log_sync(note_db, "bikes", "empty", 0, "remove bosch_config.json and re-auth")
    from bosch_flow_mcp.tools.bike_tools import bosch_get_bikes

    data = json.loads(await bosch_get_bikes())
    assert data["count"] == 0
    assert data["data_status"] == "empty"
    assert "bosch_config.json" in data["note"]


async def test_batteries_note_inherits_bikes_euda_empty(note_db):
    """Empty batteries inherit the bikes euda-empty diagnostic via the fallback."""
    db.log_sync(note_db, "bikes", "empty", 0, "non-EU; switch to one-bike-app")
    from bosch_flow_mcp.tools.battery_tools import bosch_get_batteries

    data = json.loads(await bosch_get_batteries())
    assert data["count"] == 0
    assert data["data_status"] == "empty"


async def test_software_updates_note_when_unavailable(note_db):
    db.log_sync(note_db, "software_updates", "unavailable", 0, "needs euda client")
    from bosch_flow_mcp.tools.service_tools import bosch_get_software_updates

    data = json.loads(await bosch_get_software_updates())
    assert data["count"] == 0
    assert data["data_status"] == "unavailable"


async def test_capacity_note_when_unavailable(note_db):
    db.log_sync(note_db, "capacity", "unavailable", 0, "needs euda client")
    from bosch_flow_mcp.tools.battery_tools import bosch_get_capacity

    data = json.loads(await bosch_get_capacity())
    assert data["count"] == 0
    assert data["data_status"] == "unavailable"


async def test_components_no_note_when_populated(note_db):
    """A populated result must not carry a note even if an old sync row exists."""
    db.log_sync(note_db, "components", "unavailable", 0, "stale")
    db.save_component(note_db, FAKE_BIKE_ID, "driveUnit", {"partNumber": "P", "serialNumber": "S"})
    note_db.commit()
    from bosch_flow_mcp.tools.component_tools import bosch_get_components

    data = json.loads(await bosch_get_components())
    assert data["count"] == 1
    assert "note" not in data


# --- A populated answer after a failed sync ---


POPULATED_READS = [
    ("bosch_get_bikes", {}, "bikes"),
    ("bosch_get_bike", {"bike_id": FAKE_BIKE_ID}, "bikes"),
    ("bosch_get_batteries", {}, "batteries"),
    ("bosch_get_batteries", {"start_date": "2026-03"}, "batteries"),
    ("bosch_battery_trends", {}, "batteries"),
    ("bosch_get_components", {}, "components"),
    ("bosch_get_service_records", {}, "service"),
    ("bosch_get_software_updates", {}, "software_updates"),
    ("bosch_get_capacity", {}, "capacity"),
]
every_populated_read = pytest.mark.parametrize(
    "tool,args,dtype",
    POPULATED_READS,
    ids=[f"{tool}-{'-'.join(args)}" if args else tool for tool, args, _ in POPULATED_READS],
)
NOTE_KEYS = {"data_status", "note", "last_good_sync"}


@pytest.fixture
def cached(note_db):
    """One row of every type, and no sync logged yet."""
    db.save_bike(note_db, FAKE_BIKE_ID, {"name": "Cached"})
    db.save_battery_snapshot(note_db, FAKE_BIKE_ID, {"battery_id": "B"}, "2026-03-01")
    db.save_component(note_db, FAKE_BIKE_ID, "driveUnit", {"partNumber": "P", "serialNumber": "S"})
    db.save_service_record(note_db, FAKE_BIKE_ID, {"id": "SVC", "date": "2026-03-01"})
    db.save_software_update(note_db, FAKE_BIKE_ID, {"installedAt": "2026-03-01", "component": "c"})
    db.save_capacity_test(note_db, "P", "S", "2026-03-01", {"capacity": 90})
    note_db.commit()
    return note_db


def _log(conn, dtype, status, synced_at, note=""):
    conn.execute(
        "INSERT INTO sync_log (synced_at, data_type, status, notes) VALUES (?, ?, ?, ?)",
        (synced_at, dtype, status, note),
    )
    conn.commit()


async def _read(tool, args):
    from bosch_flow_mcp.mcp_instance import mcp
    from bosch_flow_mcp.tools import (  # noqa: F401
        analysis_tools,
        battery_tools,
        bike_tools,
        component_tools,
        service_tools,
    )

    result = await mcp.call_tool(tool, args)
    data = json.loads("".join(c.text for c in result.content))
    assert "error" not in data and "message" not in data
    assert data.get("count", 1) == 1
    return data


@every_populated_read
@pytest.mark.parametrize("status", ["error", "auth_error"])
async def test_old_data_says_the_last_sync_failed_and_when_one_last_worked(
    cached, tool, args, dtype, status
):
    _log(cached, dtype, "ok", "2026-03-01T08:00:00+00:00")
    _log(cached, dtype, "ok", "2026-03-02T08:00:00+00:00")
    _log(cached, dtype, status, "2026-03-03T08:00:00+00:00", "why it failed")
    other = "capacity" if dtype != "capacity" else "bikes"
    _log(cached, other, "ok", "2026-03-04T08:00:00+00:00")

    data = await _read(tool, args)
    assert {key: data.get(key) for key in NOTE_KEYS} == {
        "data_status": status,
        "note": "why it failed",
        "last_good_sync": "2026-03-02T08:00:00+00:00",
    }


@every_populated_read
@pytest.mark.parametrize("last", ["unavailable", "empty", "ok", None])
async def test_data_says_nothing_when_the_last_sync_did_not_fail(cached, tool, args, dtype, last):
    """An earlier failure is over, and another type's is not this one's."""
    other = "capacity" if dtype != "capacity" else "bikes"
    _log(cached, other, "auth_error", "2026-03-04T08:00:00+00:00", "not this type")
    if last:
        _log(cached, dtype, "error", "2026-03-01T08:00:00+00:00", "an earlier failure")
        _log(cached, dtype, last, "2026-03-02T08:00:00+00:00", "" if last == "ok" else "why")

    data = await _read(tool, args)
    assert NOTE_KEYS.isdisjoint(data)


async def test_a_cache_that_never_synced_well_gives_no_time_for_it(cached):
    _log(cached, "bikes", "unavailable", "2026-03-01T08:00:00+00:00", "why")
    _log(cached, "bikes", "error", "2026-03-02T08:00:00+00:00", "why it failed")
    data = await _read("bosch_get_bikes", {})
    assert data["data_status"] == "error"
    assert data["last_good_sync"] is None


@pytest.mark.parametrize(
    "failure,status,advises_auth",
    [
        (api.BoschAuthError("x"), "auth_error", True),
        (api.BoschAPIError("x"), "error", False),
        (api.BoschRateLimitError("x"), "error", False),
        (KeyError("x"), "error", False),
    ],
    ids=["auth", "api", "rate-limit", "unexpected"],
)
async def test_only_a_refused_sign_in_sends_the_user_to_auth(cached, failure, status, advises_auth):
    """Signing in again would spend a refresh token that still works."""
    with patch("bosch_flow_mcp.tools.sync_tools.api.get", side_effect=failure):
        sync_tools.run_sync(["bikes"])
    data = await _read("bosch_get_bikes", {})
    assert data["data_status"] == status
    assert ("bosch-flow-mcp auth" in data["note"]) is advises_auth


@pytest.mark.parametrize("tool", ["bosch_get_batteries", "bosch_battery_trends"])
async def test_a_bike_skipped_by_the_last_sync_is_named_beside_its_old_data(cached, tool):
    """Auto-sync drops its result, so a read is where this is seen."""
    db.save_bike(cached, "refused-bike", {"name": "Refused"})
    cached.commit()

    def get(path, base=None, retries=3):
        if "refused-bike" in path:
            raise api.BoschForbiddenError("403")
        return {"batteries": []}

    with patch("bosch_flow_mcp.tools.sync_tools.api.get", side_effect=get):
        sync_tools.run_sync(["batteries"])
    message = sync_tools.BIKES_REFUSED_MSG.format("refused-bike")
    data = await _read(tool, {})
    assert (data["data_status"], data["note"]) == ("ok", message)
    # That sync's own time would read as the skipped bike's.
    assert "last_good_sync" not in data
    assert empty_data_note(cached, "batteries") == {"data_status": "ok", "note": message}


def test_the_types_own_diagnostic_wins_over_the_bikes_fallback(tmp_path, monkeypatch):
    """Both rows present is the only case that distinguishes the order.

    Reversed, the model is handed the bikes explanation in place of the
    specific one.
    """
    import bosch_flow_mcp.db as db_module
    from bosch_flow_mcp.helpers import empty_data_note

    conn = db_module.get_db(tmp_path / "test.db")
    db_module.log_sync(conn, "bikes", "empty", 0, "BIKES: non-EU, switch client")
    db_module.log_sync(conn, "batteries", "error", 0, "BATTERIES: could not answer")

    note = empty_data_note(conn, "batteries", fallback_type="bikes")
    conn.close()

    assert note["data_status"] == "error"
    assert "BATTERIES" in note["note"]
    assert "BIKES" not in note["note"]
