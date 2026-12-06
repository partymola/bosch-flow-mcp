"""The cache's record across starts, the old cache's stamp, and what each part locks.

Built on the trees and helpers `tests/test_migrate.py` fabricates, under tmp_path.
"""

import base64
import errno
import json
import os
import sys

import pytest

from bosch_flow_mcp import config, db, migrate
from tests.layouts import fake_env
from tests.test_migrate import (
    _ROW,
    _add_battery,
    _kept_line,
    _lock_held,
    _logged,
    _new_files,
    _plan,
    _plant,
    _read,
    _signed_in,
    _start,
)

_POSIX = sys.platform != "win32"
skip_non_posix = pytest.mark.skipif(not _POSIX, reason="POSIX modes and links")


@pytest.fixture
def capture(caplog):
    caplog.set_level("INFO", logger="bosch_flow_mcp.migrate")
    return caplog


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def env(tmp_path):
    return fake_env(tmp_path / "env")


def _record(home):
    return config.read_kept(_new_files(home)["db"].parent / ".migrated")


def _keep_it(monkeypatch):
    """Make the next start keep the old cache, as Windows always does."""
    monkeypatch.setattr(migrate, "_retire_cache", lambda source, destination, merged: False)


@skip_non_posix
def test_a_write_that_keeps_the_size_and_mtime_is_still_seen_by_the_change_counter(
    env, home, capture, monkeypatch
):
    """SQLite raises its file change counter on every commit outside WAL mode."""
    old = _plant(env, ("db",))
    db.get_db(_new_files(home)["db"]).close()
    retire_cache = migrate._retire_cache

    def write_unseen_then_retire(source, destination, merged):
        before = os.stat(source)
        _add_battery(source, "a battery written after the merge", "a later day")
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = os.stat(source)
        assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns), (
            "the write changed the size or the mtime, so this proves nothing"
        )
        return retire_cache(source, destination, merged)

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_retire_cache", write_unseen_then_retire)
        _start(env, home)

    assert _logged(capture)[0] == _kept_line("it changed after it was merged")
    assert list(_record(home)) == [old["db"]]


@skip_non_posix
def test_a_write_as_the_retire_takes_its_lock_keeps_the_old_cache(env, home, capture, monkeypatch):
    """The stamp is read under the write lock, so a write just before it is seen, not lost."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    connect = migrate.sqlite3.connect
    written = []

    class WriteFirst:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            if sql == "BEGIN IMMEDIATE" and not written:
                written.append(True)
                _add_battery(old["db"], "a battery written as the retire locks", "a later day")
            return self._conn.execute(sql, *args)

        def close(self):
            self._conn.close()

    def connect_to_old(target, *args, **kwargs):
        conn = connect(target, *args, **kwargs)
        is_old = isinstance(target, str) and target.startswith("file:")
        is_old = is_old and target.split("?")[0] == f"file:{migrate.quote(bytes(old['db']))}"
        return WriteFirst(conn) if is_old else conn

    with monkeypatch.context() as patched:
        patched.setattr(migrate.sqlite3, "connect", connect_to_old)
        _start(env, home)

    assert written
    assert _logged(capture)[0] == _kept_line("it changed after it was merged")
    _start(env, home)
    assert _read("db", new) == [_ROW, "a battery written as the retire locks"]


@pytest.mark.parametrize("status", ["refused", "aside"])
def test_a_cache_left_where_it_is_is_dealt_with_only_under_the_lock(env, home, capture, status):
    """Each writes in the data folder: a copy, and the record."""
    old = _plant(env, ("db",))
    if status == "refused":
        os.chmod(old["db"], 0o666)
        if not _POSIX:
            pytest.skip("Windows has no modes to refuse a file by")
    else:
        _signed_in(old["token"], "another-fictional-account")
        _signed_in(_new_files(home)["token"], "a-fictional-account")
    folder = _new_files(home)["db"].parent

    with _lock_held(folder):
        _start(env, home)

    assert _logged(capture) == []
    assert sorted(p.name for p in folder.iterdir()) == [".move.lock"]


def test_a_copy_set_aside_that_cannot_be_placed_leaves_no_temporary_file(env, home, tripwire):
    old = _plant(env, ("db",))
    old["db"].write_bytes(b"this is not a database" * 100)
    tripwire.errors["replace"] = PermissionError(errno.EACCES, "denied")
    _start(env, home)
    del tripwire.errors["replace"]

    assert [p.name for p in _new_files(home)["db"].parent.iterdir()] == [".move.lock"]


@pytest.mark.skipif(not _POSIX, reason="Windows refuses to replace a file the merge holds open")
def test_an_old_cache_replaced_before_the_merge_attaches_it_is_not_merged(
    env, home, tmp_path, monkeypatch, capture
):
    """SQLite opens the path, not the checked descriptor; the inode ties the two."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    other = tmp_path / "other.db"
    db.get_db(other).close()
    _add_battery(other, "a battery from another file", "a later day")
    open_cache = migrate._open_cache

    def swap_then_open(destination):
        os.replace(other, old["db"])
        return open_cache(destination)

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_open_cache", swap_then_open)
        _start(env, home)

    assert _read("db", new) == []
    assert "merging the database: MoveAbandoned" in _logged(capture)[0]


def test_a_kept_cache_that_turns_unreadable_is_set_aside_once(env, home, capture, monkeypatch):
    old = _plant(env, ("db",))
    with monkeypatch.context() as patched:
        _keep_it(patched)
        _start(env, home)
    assert list(_record(home)) == [old["db"]]
    old["db"].write_bytes(b"this is not a database" * 100)

    capture.clear()
    _start(env, home)
    assert _logged(capture)[0].startswith("could not read the cache at ")
    assert _record(home) == {}

    capture.clear()
    assert _start(env, home) is None
    assert _logged(capture) == []


def test_a_kept_cache_deleted_since_leaves_the_record(env, home, monkeypatch):
    old = _plant(env, ("db",))
    with monkeypatch.context() as patched:
        _keep_it(patched)
        _start(env, home)
    old["db"].unlink()

    _start(env, home)

    assert _record(home) == {}
    assert _start(env, home) is None


def test_a_recorded_cache_whose_part_fails_keeps_its_entry(tmp_path, home, monkeypatch):
    """The record is updated, not replaced, so a later start that fails one part loses nothing."""
    cache = tmp_path / "uv-cache"
    (cache / "archive-v0").mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    running = fake_env(cache / "archive-v0" / "running")
    failing = _plant(fake_env(cache / "archive-v0" / "a"), ("db",))
    other = _plant(fake_env(cache / "archive-v0" / "b"), ("db",))
    with monkeypatch.context() as patched:
        _keep_it(patched)
        _start(running, home)
    _add_battery(failing["db"], "a battery an older release synced", "a later day")
    merge = migrate._merge

    def fail_one(source, destination, uid):
        if source == failing["db"]:
            raise OSError(errno.EIO, "injected failure")
        return merge(source, destination, uid)

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_merge", fail_one)
        _start(running, home)

    # The other part's progress is recorded too: retired, it leaves the record.
    retired = config._LINKS_OLD_CACHE
    assert set(_record(home)) == {failing["db"]} | (set() if retired else {other["db"]})
    _start(running, home)
    assert _read("db", _new_files(home)["db"]).count("a battery an older release synced") == 1


@skip_non_posix
def test_a_kept_cache_refused_since_is_reported_where_the_old_cache_is_always_kept(
    env, home, monkeypatch
):
    """An unchanged kept cache plans nothing there, but a refused one still says why.

    Opening it to anyone leaves its stamp as it was, so only the refusal tells it apart.
    """
    monkeypatch.setattr(config, "_LINKS_OLD_CACHE", False)
    old = _plant(env, ("db",))
    _start(env, home)
    stamp = config.db_stamp(old["db"])
    os.chmod(old["db"], 0o666)
    assert config.db_stamp(old["db"]) == stamp, "the chmod changed the stamp: this proves nothing"

    assert [(p.name, p.status) for p in _plan(env, home).parts] == [("cache", "refused")]


@skip_non_posix
def test_a_spent_copy_stays_while_the_record_that_forgets_it_cannot_be_written(
    env, home, monkeypatch
):
    """The copy goes only once no record names it, so a record left behind never names a copy
    that is gone."""
    old = _plant(env, ("db",))
    os.chmod(old["db"], 0o666)
    _start(env, home)
    copy = _new_files(home)["db"].parent / migrate._aside_name(old["db"])
    assert copy.is_file()
    os.chmod(old["db"], 0o600)

    def refuse(*args, **kwargs):
        raise OSError(errno.EIO, "injected failure")

    with monkeypatch.context() as patched:
        patched.setattr(migrate.json, "dump", refuse)
        _start(env, home)

    assert _read("db", _new_files(home)["db"]) == [_ROW]
    assert copy.is_file()


@skip_non_posix
def test_a_kept_cache_a_killed_start_had_already_linked_leaves_the_record(env, home, monkeypatch):
    """Killed after the retire's link and before the record was written."""
    old = _plant(env, ("db",))
    with monkeypatch.context() as patched:
        _keep_it(patched)
        _start(env, home)
    old["db"].unlink()
    old["db"].symlink_to(_new_files(home)["db"])

    _start(env, home)

    assert _record(home) == {}


def test_two_tokens_that_name_no_account_are_not_the_same_account(tmp_path):
    """With nothing to compare, the cache beside one is not merged under the other."""
    live = tmp_path / "live" / "bosch_tokens.json"
    live.parent.mkdir()
    live.write_text(json.dumps({"access_token": "opaque", "refresh_token": "opaque"}))
    root = tmp_path / "old"
    (root / "config").mkdir(parents=True)
    (root / "config" / "bosch_tokens.json").write_text(live.read_text())

    assert not config._same_account(root / "bosch_flow.db", live, None)


def test_the_access_token_names_the_account_before_the_refresh_token(tmp_path):
    def token(subject):
        payload = base64.urlsafe_b64encode(json.dumps({"sub": subject}).encode()).rstrip(b"=")
        return f"e30.{payload.decode()}.c2ln"

    path = tmp_path / "bosch_tokens.json"
    path.write_text(
        json.dumps({"access_token": token("the-access"), "refresh_token": token("the-refresh")})
    )
    assert config.token_subject(path) == "the-access"


@pytest.mark.parametrize("subject", ["an-account", "an-account1", "an-account12"])
def test_an_unpadded_payload_of_any_length_names_its_account(tmp_path, subject):
    """A JWT drops base64's padding, so a payload whose length is not a multiple of
    three bytes reaches the decoder short of it."""
    payload = base64.urlsafe_b64encode(json.dumps({"sub": subject}).encode()).rstrip(b"=")
    path = tmp_path / "bosch_tokens.json"
    path.write_text(json.dumps({"access_token": f"e30.{payload.decode()}.c2ln"}))
    assert config.token_subject(path) == subject


def test_a_record_written_by_a_start_reads_back_as_written(env, home, monkeypatch):
    old = _plant(env, ("db",))
    with monkeypatch.context() as patched:
        _keep_it(patched)
        _start(env, home)

    assert _record(home) == {old["db"]: config.db_stamp(old["db"])}
    assert _read("db", _new_files(home)["db"]) == [_ROW]
