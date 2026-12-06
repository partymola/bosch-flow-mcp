"""Old caches whose part fails while another's succeeds, and what the planner must not trip on.

Built on the trees and helpers `tests/test_migrate.py` fabricates, under tmp_path.
"""

import contextlib
import errno
import os
import sqlite3
import sys
import threading

import pytest

from bosch_flow_mcp import config, migrate
from tests.layouts import fake_env
from tests.test_migrate import (
    _ROW,
    _add_battery,
    _new_files,
    _plan,
    _plant,
    _read,
    _signed_in,
    _start,
)

_POSIX = sys.platform != "win32"
skip_non_posix = pytest.mark.skipif(not _POSIX, reason="POSIX modes, links and pipes")


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def bucket(tmp_path):
    cache = tmp_path / "uv-cache"
    (cache / "archive-v0").mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    return cache / "archive-v0"


def _keep_it(monkeypatch):
    monkeypatch.setattr(migrate, "_retire_cache", lambda source, destination, merged: False)


def test_a_cache_part_that_fails_while_another_moves_is_tried_again(bucket, home, monkeypatch):
    """The part that moved writes the marker, and the next start must still find the other."""
    running = fake_env(bucket / "running")
    _plant(fake_env(bucket / "a"), ("db",))
    busy = _plant(fake_env(bucket / "b"), ("db",))
    _add_battery(busy["db"], "a battery the busy cache holds", "a later day")
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 0.2)
    holder = sqlite3.connect(busy["db"], isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        _start(running, home)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert _read("db", _new_files(home)["db"]) == [_ROW]

    _start(running, home)

    assert _read("db", _new_files(home)["db"]) == [_ROW, "a battery the busy cache holds"]


def test_another_accounts_cache_whose_copy_fails_while_another_moves_is_tried_again(
    bucket, home, monkeypatch
):
    running = fake_env(bucket / "running")
    _plant(fake_env(bucket / "mine"), ("db",))
    theirs = _plant(fake_env(bucket / "theirs"), ("db",))
    _signed_in(theirs["token"], "another-fictional-account")
    _signed_in(_new_files(home)["token"], "a-fictional-account")
    set_aside = migrate._set_aside

    def fail_for_theirs(source, *args, **kwargs):
        if source == theirs["db"]:
            raise OSError(errno.EIO, "injected failure")
        return set_aside(source, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_set_aside", fail_for_theirs)
        _start(running, home)
    assert _copies(home) == []

    _start(running, home)

    assert len(_copies(home)) == 1


def test_an_unreadable_cache_whose_copy_fails_while_another_moves_is_tried_again(
    bucket, home, monkeypatch
):
    running = fake_env(bucket / "running")
    _plant(fake_env(bucket / "readable"), ("db",))
    unreadable = _plant(fake_env(bucket / "unreadable"), ("db",))
    unreadable["db"].write_bytes(b"this is not a database" * 100)
    set_aside = migrate._set_aside

    def fail_for_it(source, *args, **kwargs):
        if source == unreadable["db"]:
            raise OSError(errno.EIO, "injected failure")
        return set_aside(source, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_set_aside", fail_for_it)
        _start(running, home)
    assert _copies(home) == []

    _start(running, home)

    assert len(_copies(home)) == 1


def test_a_cache_that_cannot_be_merged_into_beside_one_set_aside_is_tried_again(bucket, home):
    """Another account's cache settles; the one that met an unreadable new cache must not."""
    running = fake_env(bucket / "running")
    mine = _plant(fake_env(bucket / "mine"), ("db",))
    theirs = _plant(fake_env(bucket / "theirs"), ("db",))
    _signed_in(theirs["token"], "another-fictional-account")
    _signed_in(_new_files(home)["token"], "a-fictional-account")
    new = _new_files(home)["db"]
    new.parent.mkdir(parents=True)
    new.write_bytes(b"this is not a database")
    _start(running, home)
    assert len(_copies(home)) == 1
    new.unlink()

    _start(running, home)

    assert _read("db", new) == [_ROW]
    assert mine["db"].is_symlink() or not _POSIX


def test_a_byte_copy_is_synced_before_it_takes_its_name(tmp_path, home, tripwire):
    """A cache SQLite cannot read is copied byte for byte."""
    env = fake_env(tmp_path / "env")
    old = _plant(env, ("db",))
    old["db"].write_bytes(b"this is not a database" * 100)
    seen = []
    tripwire.after = lambda index, name, args, kwargs: seen.append(name)
    _start(env, home)
    tripwire.after = None

    copied = seen.index("copyfileobj")
    assert "fsync" in seen[copied : seen.index("replace", copied)]


def _copies(home):
    folder = _new_files(home)["db"].parent
    return sorted(p for p in folder.iterdir() if p.name.startswith(".set-aside-"))


@skip_non_posix
def test_a_recorded_cache_is_checked_for_its_account_too(tmp_path, home):
    """Refused at the first start and recorded, it must not be merged once the refusal clears."""
    env = fake_env(tmp_path / "env")
    old = _plant(env, ("db",))
    _signed_in(old["token"], "another-fictional-account")
    _signed_in(_new_files(home)["token"], "a-fictional-account")
    os.chmod(old["db"], 0o666)
    _start(env, home)
    os.chmod(old["db"], 0o600)

    plan = _plan(env, home)

    assert [(p.name, p.status) for p in plan.parts] == [("cache", "aside")]


def test_an_unchanged_kept_cache_plans_nothing_where_the_old_cache_is_always_kept(
    tmp_path, home, monkeypatch
):
    """As on Windows: nothing to merge and no retire to try, so no lock and no marker rewrite."""
    env = fake_env(tmp_path / "env")
    old = _plant(env, ("db",))
    monkeypatch.setattr(config, "_LINKS_OLD_CACHE", False, raising=False)
    with monkeypatch.context() as patched:
        _keep_it(patched)
        _start(env, home)

    assert _plan(env, home) is None

    _add_battery(old["db"], "a battery an older release synced", "a later day")
    assert [p.status for p in _plan(env, home).parts] == ["move"]


@skip_non_posix
@pytest.mark.parametrize("where", ["token-beside-the-old-cache", "live-token", "cache-marker"])
def test_a_pipe_the_planner_reads_does_not_hang_it(tmp_path, home, where):
    env = fake_env(tmp_path / "env")
    old = _plant(env, ("db",))
    marker = _new_files(home)["db"].parent / ".migrated"
    pipe = {
        "token-beside-the-old-cache": old["token"],
        "live-token": _new_files(home)["token"],
        "cache-marker": marker,
    }[where]
    pipe.parent.mkdir(parents=True, exist_ok=True)
    if where == "token-beside-the-old-cache":
        _signed_in(_new_files(home)["token"], "a-fictional-account")
    elif where == "live-token":
        _signed_in(old["token"], "a-fictional-account")
        (_new_files(home)["token"].parent / ".migrated").write_text("")
    os.mkfifo(pipe)
    plans = []
    planner = threading.Thread(target=lambda: plans.append(_plan(env, home)), daemon=True)
    try:
        planner.start()
        planner.join(timeout=30)
    finally:
        with contextlib.suppress(OSError):
            os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))

    assert not planner.is_alive(), "the planner hung on a pipe"
    assert plans and plans[0] is not None


@skip_non_posix
def test_a_uv_cache_reached_through_a_link_plans_its_own_cache_once(tmp_path, home):
    real = tmp_path / "real-cache"
    (real / "archive-v0").mkdir(parents=True)
    (real / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    linked = tmp_path / "cache"
    linked.symlink_to(real, target_is_directory=True)
    running = fake_env(linked / "archive-v0" / "running")
    _plant(running, ("db",))

    plan = _plan(running, home)

    assert [p.name for p in plan.parts] == ["cache"]
