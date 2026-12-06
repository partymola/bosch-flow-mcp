"""What a merge of an old cache into a new one carries, and what it never does.

Both caches are made by `db.get_db`, as every release made them, under
tmp_path; the merge is called directly, so each property is pinned without a
start around it.
"""

import os
import sqlite3
import subprocess
import sys
import threading

import pytest

from bosch_flow_mcp import db, migrate

_POSIX = sys.platform != "win32"
_UID = os.getuid() if _POSIX else None

# One row per merged table, as a sync stores it, keyed as its writer keys it.
_ROWS = {
    "batteries": {
        "bike_id": "a fictional bike",
        "battery_id": "a fictional battery",
        "captured_at": "2026-03-01T08:00:00+00:00",
        "battery_level": 80,
    },
    "soc_snapshots": {
        "bike_id": "a fictional bike",
        "captured_at": "2026-03-01T08:00:00+00:00",
        "state_of_charge": 80,
    },
    "capacity_tests": {
        "part_number": "TESTPART001",
        "serial_number": "SN123456",
        "test_date": "2026-03-01",
        "raw_json": '{"result": "ok"}',
    },
    "service_records": {
        "bike_id": "a fictional bike",
        "record_id": "SVC001",
        "description": "Annual service",
        "raw_json": "{}",
    },
    "software_updates": {
        "bike_id": "a fictional bike",
        "installed_at": "2026-03-20T12:00:00Z",
        "component": "driveUnit",
        "to_version": "4.5.6",
        "raw_json": "{}",
    },
}


def _cache(path):
    db.get_db(path).close()
    return path


def _insert(path, table, row):
    conn = sqlite3.connect(path)
    try:
        names = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(row.values()))
        conn.commit()
    finally:
        conn.close()


def _rows(path, table):
    conn = sqlite3.connect(path)
    try:
        columns = [c for c in _ROWS.get(table, {"bike_id": None})]
        return conn.execute(f"SELECT {', '.join(columns)} FROM {table} ORDER BY id").fetchall()
    finally:
        conn.close()


def _count(path, table):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


@pytest.fixture
def caches(tmp_path):
    return _cache(tmp_path / "old.db"), _cache(tmp_path / "new.db")


def test_every_old_row_arrives_whatever_ids_the_new_cache_already_uses(caches):
    """`id` is never copied, so an old row whose id the new cache uses still arrives."""
    old, new = caches
    for day in ("1", "2"):
        _insert(new, "batteries", {**_ROWS["batteries"], "captured_at": f"new {day}"})
    for day in ("1", "2", "3"):
        _insert(old, "batteries", {**_ROWS["batteries"], "captured_at": f"old {day}"})

    migrate._merge(old, new, _UID)

    days = [row[2] for row in _rows(new, "batteries")]
    assert days == ["new 1", "new 2", "old 1", "old 2", "old 3"]


@pytest.mark.parametrize("table", list(_ROWS))
def test_a_second_merge_adds_nothing(caches, table):
    old, new = caches
    _insert(old, table, _ROWS[table])
    migrate._merge(old, new, _UID)
    after_first = _rows(new, table)

    migrate._merge(old, new, _UID)

    assert after_first == _rows(old, table)
    assert _rows(new, table) == after_first


# (table, the row's key as both caches hold it, the column the old row changes,
# whether the old row is added). A key with a NULL in it never clashes in
# SQLite, so the row is matched with IS, as `db.save_capacity_test` matches.
# Where a writer keeps every row with a NULL in its key, the JSON decides.
_CHANGED = [
    ("batteries", {}, ("battery_level", 81), False),
    ("batteries", {"battery_id": None}, ("battery_level", 81), False),
    ("soc_snapshots", {}, ("state_of_charge", 81), False),
    ("capacity_tests", {}, ("raw_json", '{"result": "other"}'), False),
    ("capacity_tests", {"test_date": None}, ("raw_json", '{"result": "other"}'), True),
    ("service_records", {}, ("description", "Another service"), False),
    ("service_records", {"record_id": None}, ("description", "Another service"), False),
    ("service_records", {"record_id": None}, ("raw_json", '{"a": 1}'), True),
    ("software_updates", {}, ("to_version", "4.5.7"), False),
    ("software_updates", {"installed_at": None}, ("to_version", "4.5.7"), False),
    ("software_updates", {"installed_at": None}, ("raw_json", '{"a": 1}'), True),
    ("software_updates", {"component": None}, ("raw_json", '{"a": 1}'), True),
]


@pytest.mark.parametrize(
    "table, key, changed, added",
    _CHANGED,
    ids=[f"{t}-{'-'.join(k) or 'key'}-{c[0]}" for t, k, c, _ in _CHANGED],
)
def test_a_row_both_caches_hold_with_one_column_changed_keeps_the_new_caches_row(
    caches, table, key, changed, added
):
    old, new = caches
    row = {**_ROWS[table], **key}
    _insert(new, table, row)
    _insert(old, table, {**row, changed[0]: changed[1]})

    migrate._merge(old, new, _UID)

    expected = [tuple(row.values())]
    if added:
        expected.append(tuple({**row, changed[0]: changed[1]}.values()))
    assert _rows(new, table) == expected


def test_bikes_components_and_the_sync_log_are_not_merged(caches):
    """They are fetched again as they stand, or record only attempts."""
    old, new = caches
    _insert(old, "bikes", {"bike_id": "a bike no longer on the account", "updated_at": "d"})
    _insert(old, "components", {"bike_id": "b", "component_type": "driveUnit", "updated_at": "d"})
    _insert(old, "sync_log", {"synced_at": "d", "data_type": "bikes", "status": "ok"})

    migrate._merge(old, new, _UID)

    assert [_count(new, t) for t in ("bikes", "components", "sync_log")] == [0, 0, 0]


def test_a_table_the_old_cache_lacks_is_skipped_and_the_rest_merged(tmp_path, caches):
    old, new = caches
    _insert(old, "batteries", _ROWS["batteries"])
    conn = sqlite3.connect(old)
    conn.execute("DROP TABLE software_updates")
    conn.close()

    migrate._merge(old, new, _UID)

    assert _count(new, "batteries") == 1


def test_an_old_column_the_new_cache_lacks_stops_the_merge(caches):
    """Its values would be lost with the old file."""
    old, new = caches
    _insert(old, "batteries", _ROWS["batteries"])
    conn = sqlite3.connect(old)
    conn.execute("ALTER TABLE soc_snapshots ADD COLUMN later_column TEXT")
    conn.close()

    with pytest.raises(migrate.MoveAbandoned):
        migrate._merge(old, new, _UID)

    assert _count(new, "batteries") == 0


def test_an_old_row_the_new_cache_cannot_hold_fails_the_whole_merge(tmp_path):
    """A NOT NULL the old row breaks raises rather than dropping it, and nothing is added."""
    new = _cache(tmp_path / "new.db")
    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.executescript(
        db.SCHEMA.replace(
            "CREATE TABLE IF NOT EXISTS software_updates (\n"
            "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
            "    bike_id TEXT NOT NULL,",
            "CREATE TABLE IF NOT EXISTS software_updates (\n"
            "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
            "    bike_id TEXT,",
        )
    )
    conn.close()
    _insert(old, "batteries", _ROWS["batteries"])
    _insert(old, "software_updates", {**_ROWS["software_updates"], "bike_id": None})

    with pytest.raises(sqlite3.IntegrityError):
        migrate._merge(old, new, _UID)

    assert _count(new, "batteries") == 0


def test_a_new_cache_that_is_the_old_one_is_not_merged_into_itself(tmp_path):
    old = _cache(tmp_path / "old.db")
    _insert(old, "batteries", _ROWS["batteries"])
    link = tmp_path / "new.db"
    try:
        link.symlink_to(old)
    except OSError:
        pytest.skip("this filesystem cannot make a link")

    with pytest.raises(migrate.MoveAbandoned):
        migrate._merge(old, link, _UID)

    assert _count(old, "batteries") == 1


def test_an_old_cache_that_fails_its_check_is_not_read(tmp_path, caches):
    old, new = caches
    for day in range(400):
        _insert(old, "batteries", {**_ROWS["batteries"], "captured_at": f"day {day}"})
    data = bytearray(old.read_bytes())
    data[3 * 4096 : 3 * 4096 + 64] = b"\x00" * 64
    old.write_bytes(bytes(data))

    with pytest.raises(migrate.SourceUnreadable):
        migrate._merge(old, new, _UID)

    assert _count(new, "batteries") == 0


def test_a_file_that_is_not_a_database_is_not_read_as_an_old_cache(caches):
    old, new = caches
    old.write_bytes(b"this is not a database" * 100)

    with pytest.raises(migrate.SourceUnreadable):
        migrate._merge(old, new, _UID)


def test_a_reader_on_the_old_cache_does_not_stop_the_merge(caches):
    """The new cache is locked before the old one is attached; the reverse order fails
    to commit while anything reads the old file."""
    old, new = caches
    _insert(old, "batteries", _ROWS["batteries"])
    reader = sqlite3.connect(old, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM batteries").fetchone()
    try:
        migrate._merge(old, new, _UID)
    finally:
        reader.execute("ROLLBACK")
        reader.close()

    assert _count(new, "batteries") == 1


def test_the_new_cache_is_locked_before_the_old_one_is_attached(caches, monkeypatch):
    old, new = caches
    statements = []

    class Recorded(sqlite3.Connection):
        def execute(self, sql, *args):
            statements.append(sql.split()[0])
            return super().execute(sql, *args)

    real_connect = sqlite3.connect

    def connect(database, *args, **kwargs):
        kwargs["factory"] = Recorded
        return real_connect(database, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "connect", connect)
        migrate._merge(old, new, _UID)

    assert statements[0] == "BEGIN" and "ATTACH" in statements, statements
    assert statements[-1] == "COMMIT"
    assert statements.count("COMMIT") == 1, "the merge is not one transaction"


def test_a_busy_new_cache_leaves_both_files_as_they_were(caches, monkeypatch):
    old, new = caches
    _insert(old, "batteries", _ROWS["batteries"])
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 0.2)
    before = (old.read_bytes(), new.read_bytes())
    writer = sqlite3.connect(new, isolation_level=None, check_same_thread=False)
    writer.execute("BEGIN IMMEDIATE")
    try:
        merging = threading.Thread(target=_expect_busy, args=(old, new), daemon=True)
        merging.start()
        merging.join(timeout=30)
        assert not merging.is_alive(), "the merge waited on a busy cache without limit"
    finally:
        writer.execute("ROLLBACK")
        writer.close()

    assert (old.read_bytes(), new.read_bytes()) == before


def _expect_busy(old, new):
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        migrate._merge(old, new, _UID)


# Runs the merge in a process of its own and dies just before it commits.
_KILLED = """
import os, sys
from bosch_flow_mcp import migrate
migrate._make_private = lambda destination, uid: os._exit(0)
migrate._merge(sys.argv[1], sys.argv[2], None)
"""


def test_a_merge_killed_before_it_commits_leaves_the_new_cache_as_it_was(tmp_path, caches):
    old, new = caches
    _insert(old, "batteries", _ROWS["batteries"])
    _insert(new, "batteries", {**_ROWS["batteries"], "captured_at": "the new cache's own"})
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "BOSCH_FLOW_MCP_CONFIG_DIR": str(tmp_path / "config"),
        "BOSCH_FLOW_MCP_DB_PATH": str(tmp_path / "unused.db"),
    }
    subprocess.run(
        [sys.executable, "-c", _KILLED, str(old), str(new)],
        check=True,
        timeout=120,
        env=env,
        cwd=tmp_path,
    )

    assert [row[2] for row in _rows(new, "batteries")] == ["the new cache's own"]
    conn = sqlite3.connect(new)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    migrate._merge(old, new, _UID)
    assert _count(new, "batteries") == 2
