"""Shared test fixtures for the Bosch Flow MCP tests.

All fixtures use fictional data - no real bike IDs, serial numbers,
frame numbers, or personal information.

The home directory and the package's paths are redirected before anything
imports the package; `tests/isolation.py` says why it has to happen here. A
suite that imports an installed copy, or another tree's source, stops at once
rather than running.
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.request
from pathlib import Path

import pytest

from tests import isolation

isolation.redirect_environment()

import bosch_flow_mcp  # noqa: E402
from bosch_flow_mcp import config, db, migrate  # noqa: E402
from bosch_flow_mcp.config import path_exists  # noqa: E402

_problem = isolation.checkout_problem(bosch_flow_mcp.__file__, Path(__file__).resolve().parents[1])
if _problem:
    # Raised while conftest is imported, so pytest exits with its usage-error
    # status, 4, whatever status is asked for here.
    pytest.exit(f"refusing to run: {_problem}")

# Fictional test data - no real values
FAKE_BIKE_ID = "00000000-0000-0000-0000-000000000001"
FAKE_BIKE_ID_2 = "00000000-0000-0000-0000-000000000002"
FAKE_BATTERY_ID = "TESTPART001_SN123456"
FAKE_FRAME_NUMBER = "TESTFRAME001"
FAKE_PART_NUMBER = "TESTPART001"
FAKE_SERIAL_NUMBER = "SN123456"

# A masked, fictional mobile /v2/bike-profile response, mirroring the real shape:
# batteries list + singleton component sections, ABS null (no-ABS bike), one section
# (headUnit) absent entirely. All values fictional.
FAKE_V2_PROFILE = {
    "id": FAKE_BIKE_ID,
    "brandName": "TestBrand",
    "antiLockBrakeSystem": None,  # bike without ABS -> must be skipped
    "batteries": [
        {
            "partNumber": "TESTBATT01",
            "productCode": "TBP3000",
            "serialNumber": "BATTSN0001",
            "productName": "PowerTube Test 800",
            "softwareVersion": "19.0.1",
            "hardwareVersion": "4.0.0",
            "numberOfFullChargeCycles": {"total": 5, "onBike": 0, "offBike": 5},
            "deliveredWhOverLifetime": 1000,
            "totalEnergy": 800.0,
            "batteryLevel": None,
            "remainingEnergy": None,
            "isCharging": None,
        },
        {
            "partNumber": "TESTBATT02",
            "productCode": "TBP2000",
            "serialNumber": "BATTSN0002",
            "productName": "PowerTube Test 625",
            "softwareVersion": "19.0.1",
            "numberOfFullChargeCycles": {"total": 3, "onBike": 1, "offBike": 2},
            "deliveredWhOverLifetime": 500,
            "totalEnergy": 625.0,
        },
    ],
    "driveUnit": {
        "partNumber": "TESTDU001",
        "productCode": "TDU3000",
        "serialNumber": "DUSN0001",
        "productName": "Test Drive Unit PX",
        "softwareVersion": "19.5.0",
        "hardwareVersion": "1.2.0",
    },
    "connectedModule": {
        "partNumber": "TESTCM001",
        "productCode": "TCM3000",
        "serialNumber": "CMSN0001",
        "productName": "Test ConnectModule",
        "softwareVersion": "19.1.0",
    },
    "remoteControl": {
        "partNumber": "TESTRC001",
        "productCode": "TRC3000",
        "serialNumber": "RCSN0001",
        "productName": "Test Remote",
        "softwareVersion": "19.2.0",
    },
    # "headUnit" key intentionally absent -> exercises the missing-section path.
}


@pytest.fixture(autouse=True)
def tripwire(tmp_path_factory):
    """Fail any test in which the mover or the directory helper leaves the temp dirs.

    Its own MonkeyPatch rather than the `monkeypatch` fixture: requesting that
    here sets it up before every module's autouse fixtures, so its teardown
    would undo theirs and put their patched values back after them.
    """
    roots = [tmp_path_factory.getbasetemp(), isolation.SANDBOX]
    wire = isolation.Tripwire(roots, pytest.fail)
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(migrate, "os", wire.module(os))
        patcher.setattr(migrate, "tempfile", wire.module(tempfile))
        patcher.setattr(migrate, "sqlite3", wire.module(sqlite3))
        patcher.setattr(migrate, "shutil", wire.module(shutil))
        patcher.setattr(config, "os", wire.module(os))
        yield wire


@pytest.fixture(autouse=True)
def _isolate_credentials(tmp_path, monkeypatch):
    """Hermetic credentials: never read the developer's real token/config file.

    Points auth at non-existent paths so current_client_id() falls back to the
    default (one-bike-app) unless a test writes its own token via token_as(). This
    is both correctness (routing and refresh read the token file) and public-repo
    data safety. Each test gets a database of its own as well.
    """
    import bosch_flow_mcp.auth as auth_module

    monkeypatch.setattr(auth_module, "BOSCH_TOKENS_PATH", tmp_path / "_no_tokens.json")
    monkeypatch.setattr(auth_module, "BOSCH_CONFIG_PATH", tmp_path / "_no_config.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "_default.db")
    # require_auth only checks the file EXISTS (never reads it); point it at a fictional
    # present file so no tool test silently depends on the real token file existing.
    present = tmp_path / "_auth_present.json"
    present.write_text(json.dumps({"access_token": "fake", "expiry": 9999999999}))
    monkeypatch.setattr("bosch_flow_mcp.helpers.BOSCH_TOKENS_PATH", present)
    # A grant held after a failed save outlives the test that failed the save.
    monkeypatch.setattr(auth_module, "_unsaved", None)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Refuse a real request. A test that serves one patches `urlopen` itself.

    `pytest.fail` rather than `assert`: `refresh_token` and `run_sync` end in
    `except Exception`, which would absorb an `AssertionError`.
    """

    def refuse(*_args, **_kwargs):
        pytest.fail("this test reached the network; patch urllib.request.urlopen to serve it")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)


@pytest.fixture
def token_as(tmp_path, monkeypatch):
    """Factory: write a fictional token file with a chosen client_id and route to it.

    Drives the REAL current_client_id()/token_is_euda() chain off an actual file, so
    routing tests exercise the client_id->route decision instead of mocking it away.
    """

    def _set(client_id: str):
        import bosch_flow_mcp.auth as auth_module

        path = tmp_path / "tokens.json"
        path.write_text(
            json.dumps(
                {
                    "access_token": "fake_access",
                    "refresh_token": "fake_refresh",
                    "expiry": 9999999999,
                    "client_id": client_id,
                }
            )
        )
        monkeypatch.setattr(auth_module, "BOSCH_TOKENS_PATH", path)
        return path

    return _set


# Mode 0 does not bind root, and Windows ignores the mode bits.
needs_posix_permissions = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs POSIX directory permissions that bind the current user",
)


@pytest.fixture
def unsearchable_config_dir(tmp_path, monkeypatch):
    """A config directory holding a token file and a config, at mode 0.

    Every module that binds a config path by value points into it. A test using
    it carries `needs_posix_permissions`.
    """
    import bosch_flow_mcp.auth as auth_module

    locked = tmp_path / "locked-config"
    locked.mkdir()
    tokens = locked / "bosch_tokens.json"
    tokens.write_text(json.dumps({"access_token": "", "refresh_token": "fake", "expiry": 0}))
    (locked / "bosch_config.json").write_text("{}")
    locked.chmod(0)
    monkeypatch.setattr(auth_module, "CONFIG_DIR", locked)
    monkeypatch.setattr(auth_module, "BOSCH_CONFIG_PATH", locked / "bosch_config.json")
    monkeypatch.setattr(auth_module, "BOSCH_TOKENS_PATH", tokens)
    monkeypatch.setattr("bosch_flow_mcp.helpers.BOSCH_TOKENS_PATH", tokens)
    try:
        # Without this the test proves nothing about the directory.
        with pytest.raises(PermissionError):
            path_exists(tokens)
        yield locked
    finally:
        locked.chmod(0o700)


@pytest.fixture
def tmp_db(tmp_path):
    """Temporary SQLite database with schema applied."""
    db_path = tmp_path / "test_bosch.db"
    conn = db.get_db(db_path)
    yield conn
    conn.close()


@pytest.fixture
def populated_db(tmp_db):
    """Database pre-loaded with fictional bike, battery, and component data."""
    conn = tmp_db
    now = "2026-04-07T10:00:00+00:00"

    # Insert a fake bike
    conn.execute(
        """INSERT OR REPLACE INTO bikes
        (bike_id, name, brand_name, frame_number, raw_json, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)""",
        (FAKE_BIKE_ID, "Test Bike", "TestBrand", FAKE_FRAME_NUMBER, json.dumps({}), now),
    )

    # Insert battery snapshots across multiple dates (time series)
    for i, (captured_at, level, cycles) in enumerate(
        [
            ("2026-03-01T08:00:00+00:00", 85, 10),
            ("2026-03-08T08:00:00+00:00", 80, 11),
            ("2026-03-15T08:00:00+00:00", 78, 12),
            ("2026-03-22T08:00:00+00:00", 82, 13),
            ("2026-04-01T08:00:00+00:00", 75, 14),
            ("2026-04-07T08:00:00+00:00", 90, 15),
        ]
    ):
        conn.execute(
            """INSERT OR IGNORE INTO batteries
            (bike_id, battery_id, battery_level, remaining_energy_wh, total_energy_wh,
             is_charging, charge_cycles_total, charge_cycles_on_bike, charge_cycles_off_bike,
             delivered_wh_lifetime, software_version, captured_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                FAKE_BIKE_ID,
                FAKE_BATTERY_ID,
                level,
                round(500 * level / 100),
                625,
                0,
                cycles,
                cycles - 1,
                1,
                round(cycles * 500.0),
                "1.2.3",
                captured_at,
            ),
        )

    # Insert a component
    conn.execute(
        """INSERT OR REPLACE INTO components
        (bike_id, component_type, part_number, serial_number, product_name,
         software_version, raw_json, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            FAKE_BIKE_ID,
            "driveUnit",
            FAKE_PART_NUMBER,
            FAKE_SERIAL_NUMBER,
            "Test Drive Unit CX",
            "4.5.6",
            json.dumps({}),
            now,
        ),
    )

    # Insert a capacity test
    conn.execute(
        """INSERT OR IGNORE INTO capacity_tests (part_number, serial_number, test_date, raw_json)
        VALUES (?, ?, ?, ?)""",
        (FAKE_PART_NUMBER, FAKE_SERIAL_NUMBER, "2026-03-01", json.dumps({"result": "ok"})),
    )

    # Insert a service record
    conn.execute(
        """INSERT OR IGNORE INTO service_records
        (bike_id, record_id, service_date, description, raw_json)
        VALUES (?, ?, ?, ?, ?)""",
        (FAKE_BIKE_ID, "SVC001", "2026-03-15", "Annual service", json.dumps({})),
    )

    # Insert a software update
    conn.execute(
        """INSERT OR IGNORE INTO software_updates
        (bike_id, installed_at, component, from_version, to_version, raw_json)
        VALUES (?, ?, ?, ?, ?, ?)""",
        (FAKE_BIKE_ID, "2026-03-20T12:00:00Z", "driveUnit", "4.5.5", "4.5.6", json.dumps({})),
    )

    # Sync log entries
    for dtype in ["bikes", "batteries", "components", "service", "software_updates", "capacity"]:
        conn.execute(
            """INSERT INTO sync_log (synced_at, data_type, status, records_added, notes)
            VALUES (?, ?, ?, ?, ?)""",
            (now, dtype, "ok", 1, ""),
        )

    conn.commit()
    return conn
