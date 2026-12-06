"""Old caches in several environments, each moved, merged, refused or set aside on its own,
and an old cache SQLite cannot read.

Built on the trees and helpers `tests/test_migrate.py` fabricates, under tmp_path.
"""

import errno
import hashlib
import os
import stat
import sys

import pytest

from bosch_flow_mcp import config, db, migrate
from tests.layouts import fake_env
from tests.test_migrate import (
    _MERGED_CACHE,
    _MOVED_BOTH,
    _MOVED_CACHE,
    _MOVED_SIGN_IN,
    _OLD_DB,
    _ROW,
    _add_battery,
    _logged,
    _new_files,
    _plant,
    _read,
    _retired,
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
def bucket(tmp_path):
    """A uv cache's archive bucket, which uvx gives each version an environment in."""
    cache = tmp_path / "uv-cache"
    (cache / "archive-v0").mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    return cache / "archive-v0"


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


def test_every_environments_cache_ends_up_in_the_new_one(bucket, home, capture):
    """The one beside the token moved is placed whole; the other is merged into it."""
    running = fake_env(bucket / "running")
    first = _plant(fake_env(bucket / "a"))
    second = _plant(fake_env(bucket / "b"), ("db",))
    _signed_in(first["token"], "a-fictional-account")
    _add_battery(second["db"], "a battery only the other environment holds", "a later day")

    _start(running, home)

    new = _new_files(home)["db"]
    assert _read("db", new) == [_ROW, "a battery only the other environment holds"]
    assert _retired(first["db"], home) and _retired(second["db"], home)
    assert _logged(capture) == [_MOVED_BOTH, _MERGED_CACHE]


def test_a_cache_beside_no_token_is_not_hidden_by_a_sibling_with_the_newest_token(bucket, home):
    """As a sync before the first start leaves it: a new cache already, the old one elsewhere."""
    running = fake_env(bucket / "running")
    _signed_in(_plant(fake_env(bucket / "newest"), ("client",))["token"], "a-fictional-account")
    old = _plant(fake_env(bucket / "older"), ("db",))
    db.get_db(_new_files(home)["db"]).close()

    _start(running, home)

    assert _read("db", _new_files(home)["db"]) == [_ROW]
    assert _retired(old["db"], home)


def test_once_the_cache_is_marked_no_environment_is_looked_through_again(bucket, home):
    """A cache that appears in a new sibling afterwards stays where it is."""
    running = fake_env(bucket / "running")
    _plant(fake_env(bucket / "a"), ("db",))
    _start(running, home)

    later = _plant(fake_env(bucket / "later"), ("db",))

    assert _start(running, home) is None
    assert _read("db", later["db"]) == [_ROW] and not later["db"].is_symlink()


def _copy_of(source, home):
    """Where a copy of an old cache is set aside: one hidden name per old cache."""
    digest = hashlib.sha256(os.fsencode(source)).hexdigest()[:16]
    return _new_files(home)["db"].parent / f".set-aside-{digest}.db"


# What each refusal leaves the user to do, as the lines a start logs after the one
# naming the part. A link or a file of another kind needs the real file in its place.
_WRONG_KIND = ("a file there is a symlink", "a file there is not a regular file")
_OWNER_OR_MODE = (
    "a file there belongs to another user",
    "a file there can be written by any user",
    "a file there can be written by others in its group",
    "its folder belongs to another user",
    "its folder can be written by any user",
    "its folder can be written by others in its group",
)
_WAY_OUT = {
    ("cache", "wrong kind"): [
        "to bring it across, put the real file in that one's place, then quit every MCP client "
        "and start them again",
        "or set BOSCH_FLOW_MCP_DB_PATH to the real file, which stops the move; if you do not "
        "trust it, leave it there",
    ],
    ("cache", "owner or mode"): [
        "to bring it across, make it and its folder your own and writable by you alone",
        "after that, quit every MCP client and start them again; if you do not trust it, leave "
        "it there",
    ],
    ("sign-in", "wrong kind"): [
        "to bring it across, replace the linked files in that folder with the real ones, then quit "
        "every MCP client and start them again",
        "or set BOSCH_FLOW_MCP_CONFIG_DIR to a folder that holds the real files under their usual "
        "names, bosch_tokens.json and bosch_config.json, which stops the move; or sign in afresh "
        "with bosch-flow-mcp auth",
    ],
    ("sign-in", "owner or mode"): [
        "to bring it across, make those files and their folder your own and writable by you alone",
        "after that, quit every MCP client and start them again; or sign in afresh with "
        "bosch-flow-mcp auth",
    ],
}


def way_out(name, reason):
    return _WAY_OUT[name, "wrong kind" if reason in _WRONG_KIND else "owner or mode"]


def _refused_cache(where, reason, copy=None):
    """The lines for a refused cache, which name it in full and say how to deal with it."""
    kept = "" if copy is None else f"; a copy is kept at ~/.local/share/bosch-flow-mcp/{copy.name}"
    return [f"left the cache at {where}, because {reason}{kept}", *way_out("cache", reason)]


@pytest.mark.parametrize("name", ["cache", "sign-in"])
@pytest.mark.parametrize("reason", _WRONG_KIND + _OWNER_OR_MODE)
def test_each_refusal_reason_gets_the_way_out_that_can_clear_it(name, reason):
    """No owner or mode clears a link or a file of another kind: the real file has to go there."""
    assert migrate.way_out(name, reason) == way_out(name, reason)


@skip_non_posix
def test_a_refused_cache_among_others_is_reported_at_every_start_until_it_can_move(
    bucket, home, capture
):
    """A copy is kept while it waits, in case uv prunes the environment it is in; once the
    old cache is brought across as it was copied, the copy goes."""
    running = fake_env(bucket / "running")
    _plant(fake_env(bucket / "a"), ("db",))
    refused = _plant(fake_env(bucket / "b"), ("db",))
    _add_battery(refused["db"], "a battery the refused cache holds", "a later day")
    os.chmod(refused["db"], 0o666)
    copy = _copy_of(refused["db"], home)
    lines = _refused_cache(refused["db"], "a file there can be written by any user", copy)

    _start(running, home)
    assert _logged(capture) == [*lines, _MOVED_CACHE]
    assert copy.read_bytes() == refused["db"].read_bytes()
    assert stat.S_IMODE(os.stat(copy).st_mode) == 0o600
    capture.clear()
    _start(running, home)
    assert _logged(capture) == lines

    os.chmod(refused["db"], 0o600)
    capture.clear()
    _start(running, home)
    assert _logged(capture) == [_MERGED_CACHE]
    assert _read("db", _new_files(home)["db"]) == [_ROW, "a battery the refused cache holds"]
    assert _retired(refused["db"], home)
    assert not copy.exists()


@skip_non_posix
def test_a_refused_cache_under_the_home_directory_is_named_in_home_form(home, capture, monkeypatch):
    monkeypatch.setattr(config, "_home", lambda: home)
    env = fake_env(home / "venvs" / "old")
    old = _plant(env, ("db",))
    os.chmod(old["db"], 0o666)

    _start(env, home)

    where = "~/" + old["db"].relative_to(home).as_posix()
    copy = _copy_of(old["db"], home)
    reason = "a file there can be written by any user"
    assert _logged(capture) == _refused_cache(where, reason, copy)


@skip_non_posix
def test_a_copy_set_aside_stays_unless_its_old_cache_comes_across_as_copied(bucket, home, capture):
    """Changed after it was copied, the old cache holds what the copy does not show was merged."""
    running = fake_env(bucket / "running")
    refused = _plant(fake_env(bucket / "a"), ("db",))
    os.chmod(refused["db"], 0o666)
    _start(running, home)
    copy = _copy_of(refused["db"], home)
    assert copy.is_file()

    os.chmod(refused["db"], 0o600)
    _add_battery(refused["db"], "a battery written after the copy", "a later day")
    _start(running, home)

    assert _read("db", _new_files(home)["db"]) == [_ROW, "a battery written after the copy"]
    assert copy.is_file()


@skip_non_posix
def test_a_copy_set_aside_stays_when_its_old_cache_is_gone(bucket, home):
    running = fake_env(bucket / "running")
    refused = _plant(fake_env(bucket / "a"), ("db",))
    os.chmod(refused["db"], 0o666)
    _start(running, home)
    copy = _copy_of(refused["db"], home)
    refused["db"].unlink()

    _start(running, home)

    assert _read("db", copy) == [_ROW]


@skip_non_posix
def test_a_refused_cache_is_copied_byte_for_byte_and_only_once_it_changes(
    bucket, home, tripwire, monkeypatch
):
    """Never through SQLite: the file may have been planted."""
    running = fake_env(bucket / "running")
    refused = _plant(fake_env(bucket / "a"), ("db",))
    os.chmod(refused["db"], 0o666)
    connects = []
    tripwire.after = lambda index, name, args, kwargs: name == "connect" and connects.append(args)
    _start(running, home)
    copy = _copy_of(refused["db"], home)
    first = os.stat(copy)
    _start(running, home)
    tripwire.after = None

    assert connects == [], "the refused cache was opened by SQLite"
    assert os.stat(copy).st_ino == first.st_ino, "an unchanged cache was copied again"

    _add_battery(refused["db"], "a later battery", "a later day")
    _start(running, home)
    assert copy.read_bytes() == refused["db"].read_bytes()


@skip_non_posix
def test_a_refused_link_is_never_followed_to_make_a_copy(bucket, home, tmp_path, capture):
    running = fake_env(bucket / "running")
    root = _plant(fake_env(bucket / "a"), ("db",))["db"]
    planted = tmp_path / "planted.db"
    root.rename(planted)
    root.symlink_to(planted)

    _start(running, home)

    assert _logged(capture) == _refused_cache(root, "a file there is a symlink")
    assert not _copy_of(root, home).exists()


# --- An old cache SQLite cannot read ---------------------------------------------------


@pytest.mark.parametrize("new_cache", ["absent", "present"])
@pytest.mark.parametrize("damage", ["not-a-database", "fails-its-check"])
def test_an_old_cache_sqlite_cannot_read_is_copied_aside_and_not_looked_at_again(
    tmp_path, home, capture, new_cache, damage
):
    """Neither placed nor merged; the copy outlives the environment it is in."""
    env = fake_env(tmp_path / "env")
    old = _plant(env, ("db", "client", "token"))
    if damage == "not-a-database":
        old["db"].write_bytes(b"this is not a database" * 100)
    else:
        for day in range(400):
            _add_battery(old["db"], f"a battery on day {day}", f"day {day}")
        data = bytearray(old["db"].read_bytes())
        data[3 * 4096 : 3 * 4096 + 64] = b"\x00" * 64
        old["db"].write_bytes(bytes(data))
    contents = old["db"].read_bytes()
    new = _new_files(home)["db"]
    if new_cache == "present":
        db.get_db(new).close()
    copy = _copy_of(old["db"], home)

    _start(env, home)

    assert _logged(capture) == [
        f"could not read the cache at {_OLD_DB}, so it stays there; a copy is at "
        f"~/.local/share/bosch-flow-mcp/{copy.name}, kept in case it can be read some other way",
        _MOVED_SIGN_IN,
    ]
    assert old["db"].read_bytes() == contents and not old["db"].is_symlink()
    assert copy.is_file()
    if damage == "not-a-database":
        assert copy.read_bytes() == contents
    assert new.exists() == (new_cache == "present")
    capture.clear()
    assert _start(env, home) is None
    assert _logged(capture) == []


def test_an_old_cache_that_cannot_be_read_nor_copied_is_tried_again(
    tmp_path, home, capture, tripwire
):
    env = fake_env(tmp_path / "env")
    old = _plant(env, ("db",))
    old["db"].write_bytes(b"this is not a database" * 100)
    tripwire.errors["replace"] = PermissionError(errno.EACCES, "denied")
    _start(env, home)
    del tripwire.errors["replace"]

    assert _logged(capture) == [
        f"could not read the cache at {_OLD_DB}, nor copy it to ~/.local/share/bosch-flow-mcp "
        "(PermissionError); it stays there and the next start tries again"
    ]
    assert not (_new_files(home)["db"].parent / ".migrated").exists()
    _start(env, home)
    assert _copy_of(old["db"], home).read_bytes() == old["db"].read_bytes()
