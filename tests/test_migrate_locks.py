"""What another process can write while a move holds a lock on a cache.

POSIX locks belong to a process, file by file: closing any descriptor on a
file drops every lock the process holds on it, SQLite's included. SQLite holds
off this process's own connections by its own bookkeeping even then, so only
another process shows what the locks hold off. Built on the trees and helpers
`tests/test_migrate.py` fabricates, under tmp_path.
"""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

from bosch_flow_mcp import db, migrate
from tests.layouts import fake_env
from tests.test_migrate import _ROW, _add_battery, _logged, _new_files, _plant, _read, _start

_POSIX = sys.platform != "win32"
skip_non_posix = pytest.mark.skipif(not _POSIX, reason="POSIX locks")

_ANOTHER_PROCESS = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)
try:
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "INSERT INTO batteries (bike_id, battery_id, captured_at) VALUES (?, ?, ?)",
        ("a fictional bike", "a battery another process wrote", "a later day"),
    )
    conn.execute("COMMIT")
    print("committed")
except sqlite3.OperationalError as e:
    if conn.in_transaction:
        conn.execute("ROLLBACK")
    print(e)
finally:
    conn.close()
"""


def _another_process_writes(path):
    """Commit a row to the cache at `path` from another process; what SQLite answered."""
    done = subprocess.run(
        [sys.executable, "-I", "-c", _ANOTHER_PROCESS, str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def env(tmp_path):
    return fake_env(tmp_path / "env")


@skip_non_posix
def test_another_process_cannot_write_the_old_cache_while_it_is_copied(env, home, tripwire):
    """Its read lock holds from the look at its stamp to the copy's end, so the copy is
    the state that stamp names."""
    old = _plant(env, ("db",))
    answers = []

    def write_as_the_copy_starts(index, name, args, kwargs):
        if name == "connect" and not str(args[0]).startswith("file:") and not answers:
            answers.append(_another_process_writes(old["db"]))

    tripwire.after = write_as_the_copy_starts
    _start(env, home)
    tripwire.after = None

    assert answers == ["database is locked"]
    assert _read("db", _new_files(home)["db"]) == [_ROW]


@skip_non_posix
@pytest.mark.parametrize("swapped_in", ["another-file", "a-link-to-it"])
def test_an_old_cache_swapped_as_the_copy_connects_is_not_copied(
    env, home, tmp_path, tripwire, caplog, swapped_in
):
    """The stamp's descriptor was opened before the swap, and the path is compared with it
    by lstat, so another file reads as a change, and so does a link, even to that same
    file."""
    caplog.set_level("INFO", logger="bosch_flow_mcp.migrate")
    old = _plant(env, ("db",))
    other = tmp_path / "other.db"
    if swapped_in == "another-file":
        db.get_db(other).close()
    swapped = []

    def swap_as_it_connects(index, name, args, kwargs):
        if name == "connect" and str(args[0]).startswith("file:") and not swapped:
            if swapped_in == "another-file":
                os.replace(other, old["db"])
            else:
                os.replace(old["db"], other)
                os.symlink(other, old["db"])
            swapped.append(True)

    tripwire.after = swap_as_it_connects
    _start(env, home)
    tripwire.after = None

    assert "copying the database: MoveAbandoned" in _logged(caplog)[0]
    assert not _new_files(home)["db"].exists()


@skip_non_posix
@pytest.mark.parametrize("new_cache", ["absent", "present"])
def test_an_old_cache_swapped_after_its_check_is_neither_copied_nor_merged(
    env, home, tmp_path, tripwire, caplog, new_cache
):
    """The inode read through the held descriptor must be the one the source's check saw,
    so a file swapped in between the two is not brought across."""
    caplog.set_level("INFO", logger="bosch_flow_mcp.migrate")
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    if new_cache == "present":
        db.get_db(new).close()
    other = tmp_path / "other.db"
    db.get_db(other).close()
    _add_battery(other, "a battery in another file", "a later day")
    swapped = []

    def swap_once_checked(index, name, args, kwargs):
        if name == "open" and str(args[0]) == str(old["db"]) and not swapped:
            os.replace(other, old["db"])
            swapped.append(True)

    tripwire.after = swap_once_checked
    _start(env, home)
    tripwire.after = None

    step = "copying" if new_cache == "absent" else "merging"
    assert f"{step} the database: MoveAbandoned" in _logged(caplog)[0]
    if new_cache == "absent":
        assert not new.exists()
    else:
        assert _read("db", new) == []


@skip_non_posix
@pytest.mark.parametrize("new_cache", ["absent", "present"])
def test_a_link_swapped_in_for_the_old_cache_after_its_check_is_never_opened(
    env, home, tmp_path, tripwire, caplog, new_cache
):
    """The descriptor held across the connection is opened without following a link, so
    SQLite never opens the file the link names."""
    caplog.set_level("INFO", logger="bosch_flow_mcp.migrate")
    old = _plant(env, ("db",))
    if new_cache == "present":
        db.get_db(_new_files(home)["db"]).close()
    other = tmp_path / "other.db"
    db.get_db(other).close()
    swapped = []

    def swap_once_checked(index, name, args, kwargs):
        if name == "open" and str(args[0]) == str(old["db"]) and not swapped:
            link = tmp_path / "link"
            link.symlink_to(other)
            os.replace(link, old["db"])
            swapped.append(index)

    tripwire.after = swap_once_checked
    _start(env, home)
    tripwire.after = None

    step = "copying" if new_cache == "absent" else "merging"
    assert f"{step} the database: OSError" in _logged(caplog)[0]
    assert "connect" not in tripwire.calls[swapped[0] :]


@skip_non_posix
@pytest.mark.parametrize("which", ["old", "new"])
def test_another_process_cannot_write_either_cache_while_they_merge(env, home, monkeypatch, which):
    """The old cache is read-locked, and the new one write-locked, up to the commit, which
    is where the other process tries."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    target = old["db"] if which == "old" else new
    answers = []

    class WritesAtTheCommit(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "COMMIT":
                answers.append(_another_process_writes(target))
            return super().execute(sql, *args)

    real_connect = sqlite3.connect
    merged_into = f"file:{quote(os.fsencode(new))}?mode=rw"

    def connect(database, *args, **kwargs):
        if database == merged_into:
            kwargs["factory"] = WritesAtTheCommit
        return real_connect(database, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "connect", connect)
        _start(env, home)

    assert answers == ["database is locked"]
    assert _read("db", new) == [_ROW]


@skip_non_posix
@pytest.mark.parametrize("new_cache", ["absent", "present"])
def test_another_process_cannot_write_the_old_cache_as_it_is_linked(
    env, home, monkeypatch, new_cache
):
    """Its write lock holds from the look at its stamp to the link replacing it, so no
    commit lands between them, to be lost with the old file."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    if new_cache == "present":
        db.get_db(new).close()
    answers = []
    link_in_place = migrate._link_in_place

    def write_then_link(source, destination):
        if Path(source) == old["db"]:
            answers.append(_another_process_writes(old["db"]))
        return link_in_place(source, destination)

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_link_in_place", write_then_link)
        _start(env, home)

    assert answers == ["database is locked"]
    assert _read("db", new) == [_ROW]
