"""What the merge and the copies set aside carry in the cases no other test reaches.

Built on the trees and helpers `tests/test_migrate.py` and `tests/test_merge.py`
fabricate, under tmp_path.
"""

import contextlib
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from bosch_flow_mcp import db, migrate
from tests.layouts import fake_env
from tests.test_merge import _ROWS, _cache, _insert
from tests.test_migrate import (
    _CANNOT_MERGE,
    _COMMITTED,
    _MERGED_CACHE,
    _MOVED_CACHE,
    _ROW,
    _add_battery,
    _crash_mid_transaction,
    _logged,
    _new_files,
    _plan,
    _plant,
    _read,
    _signed_in,
    _start,
)

_POSIX = sys.platform != "win32"
skip_non_posix = pytest.mark.skipif(not _POSIX, reason="POSIX links")

# Each merged table's unique key, which the merge compares a row by.
_KEYS = {
    "batteries": ("bike_id", "battery_id", "captured_at"),
    "soc_snapshots": ("bike_id", "captured_at"),
    "capacity_tests": ("part_number", "serial_number", "test_date"),
    "service_records": ("bike_id", "record_id"),
    "software_updates": ("bike_id", "installed_at", "component"),
}


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def env(tmp_path):
    return fake_env(tmp_path / "env")


@pytest.mark.parametrize(
    "table, column", [(table, column) for table, key in _KEYS.items() for column in key]
)
def test_rows_differing_only_in_one_key_column_both_arrive(tmp_path, table, column):
    """As a software update from another component installed at the same moment."""
    old, new = _cache(tmp_path / "old.db"), _cache(tmp_path / "new.db")
    _insert(new, table, _ROWS[table])
    _insert(old, table, {**_ROWS[table], column: "another value"})

    migrate._merge(old, new, None)

    conn = sqlite3.connect(new)
    try:
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 2
    finally:
        conn.close()


# As `tests/test_migrate.py`'s crash, on a cache with every release's schema:
# commits rows, then dies rewriting them with a cache too small to hold the pages.
_CRASH_A_CACHE = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA journal_mode=DELETE")
conn.execute("PRAGMA cache_size=1")
conn.execute("BEGIN")
conn.executemany(
    "INSERT INTO batteries (bike_id, battery_id, captured_at) VALUES ('a fictional bike', ?, ?)",
    [(sys.argv[2], str(day)) for day in range(2000)],
)
conn.execute("COMMIT")
conn.execute("BEGIN")
conn.execute("UPDATE batteries SET battery_id = ?", ("uncommitted" * 40,))
os._exit(0)
"""


def test_an_old_cache_left_mid_transaction_is_merged_as_it_was_last_committed(env, home, tmp_path):
    """The merge attaches it writable, so SQLite rolls its hot journal back first."""
    new = _new_files(home)["db"]
    db.get_db(new).close()
    source = _plant(env, ("db",))["db"]
    subprocess.run([sys.executable, "-c", _CRASH_A_CACHE, str(source), _ROW], check=True)
    assert Path(f"{source}-journal").stat().st_size > 0, "no hot journal was left"
    bare = tmp_path / "bare-copy.db"
    bare.write_bytes(source.read_bytes())
    with contextlib.suppress(sqlite3.Error):
        assert _read("db", bare) != [_ROW] * 2001, "the file alone reads as committed"

    _start(env, home)

    assert _read("db", new) == [_ROW] * 2001


def test_a_cache_created_while_the_old_one_is_copied_still_gets_the_old_rows(env, home, tripwire):
    """The copy finds the name taken, so the old cache is merged into what took it."""
    _plant(env)
    new = _new_files(home)["db"]

    def arrive(index, name, args, kwargs):
        if name == "mkstemp" and kwargs["prefix"].startswith(".bosch_flow.db."):
            if not new.exists():
                db.get_db(new).close()

    tripwire.after = arrive
    _start(env, home)
    tripwire.after = None

    assert _read("db", new) == [_ROW]


@skip_non_posix
def test_a_write_just_before_the_merge_attaches_the_old_cache_is_merged_and_retired(
    env, home, caplog, monkeypatch
):
    """The stamp is read once the merge holds the old cache's read lock, so it is the stamp
    of what was merged, and the old cache is retired at the first start."""
    caplog.set_level("INFO", logger="bosch_flow_mcp.migrate")
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    open_cache = migrate._open_cache

    class WriteFirst:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            if sql.startswith("ATTACH"):
                _add_battery(old["db"], "a battery written as the merge attaches", "a later day")
            return self._conn.execute(sql, *args)

        def close(self):
            self._conn.close()

    with monkeypatch.context() as patched:
        patched.setattr(
            migrate, "_open_cache", lambda destination: WriteFirst(open_cache(destination))
        )
        _start(env, home)

    assert _logged(caplog) == [_MERGED_CACHE]
    assert _read("db", new) == [_ROW, "a battery written as the merge attaches"]
    assert old["db"].is_symlink()


def test_a_cache_placed_twice_in_one_start_is_named_once(tmp_path, home, caplog, monkeypatch):
    """As when another process removes the new cache between two cache parts."""
    caplog.set_level("INFO", logger="bosch_flow_mcp.migrate")
    cache = tmp_path / "uv-cache"
    (cache / "archive-v0").mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    running = fake_env(cache / "archive-v0" / "running")
    _plant(fake_env(cache / "archive-v0" / "a"), ("db",))
    _plant(fake_env(cache / "archive-v0" / "b"), ("db",))
    new = _new_files(home)["db"]
    move, placed = migrate._move, []

    def move_then_remove(part, uid, record):
        done = move(part, uid, record)
        if done == "placed" and not placed:
            placed.append(True)
            new.unlink()
        return done

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_move", move_then_remove)
        _start(running, home)

    assert _logged(caplog) == [_MOVED_CACHE]


@pytest.mark.parametrize("missing", [table for table in _KEYS if table != "batteries"])
def test_a_cache_missing_any_merged_table_is_not_one_this_server_can_merge_into(
    env, home, caplog, missing
):
    """Said as such, with the way out, rather than failing the merge at every start."""
    caplog.set_level("INFO", logger="bosch_flow_mcp.migrate")
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    conn = sqlite3.connect(new)
    try:
        conn.execute(f"DROP TABLE {missing}")
        conn.commit()
    finally:
        conn.close()

    _start(env, home)

    assert _logged(caplog) == _CANNOT_MERGE
    assert old["db"].is_file() and not old["db"].is_symlink()


@skip_non_posix
def test_a_token_beside_the_old_cache_linking_elsewhere_is_not_the_live_one(env, home, tmp_path):
    old = _plant(env, ("db",))
    _signed_in(_new_files(home)["token"], "a-fictional-account")
    elsewhere = tmp_path / "elsewhere" / "bosch_tokens.json"
    _signed_in(elsewhere, "another-fictional-account")
    old["token"].parent.mkdir(parents=True, exist_ok=True)
    old["token"].symlink_to(elsewhere)

    plan = _plan(env, home)

    assert [p.status for p in plan.parts if p.name == "cache"] == ["aside"]


def test_another_accounts_cache_is_copied_as_last_committed(env, home):
    """Through SQLite, which rolls a hot journal back; a byte copy would not be intact."""
    old = _plant(env, ("token",))
    _signed_in(old["token"], "another-fictional-account")
    _signed_in(_new_files(home)["token"], "a-fictional-account")
    _crash_mid_transaction(old["db"])

    _start(env, home)

    folder = _new_files(home)["db"].parent
    (copy,) = [p for p in folder.iterdir() if p.name.startswith(".set-aside-")]
    assert _read("db", copy) == _COMMITTED
