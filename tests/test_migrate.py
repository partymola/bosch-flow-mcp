"""Moving a previous install's files, and what is true at every step of it.

In process, plans are made from trees fabricated under tmp_path; the autouse
`tripwire` fixture fails any mover call that leaves pytest's temp dir. The
real start-up path runs in a child process importing a copy of the package
from a fake installed tree.
"""

import base64
import contextlib
import errno
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path
from urllib.parse import quote

import pytest

from bosch_flow_mcp import config, db, migrate
from tests.layouts import fake_env, install_copy, purelib, run_child

_POSIX = sys.platform != "win32"
_UID = os.getuid() if _POSIX else None
skip_non_posix = pytest.mark.skipif(not _POSIX, reason="POSIX modes and links")
skip_as_root = pytest.mark.skipif(_POSIX and os.geteuid() == 0, reason="root ignores modes")

_CLIENT = '{"client_id": "euda-00000000-0000-0000-0000-000000000009"}'
_TOKEN = json.dumps(
    {
        "access_token": "fictional-access",
        "refresh_token": "fictional-refresh",
        "expiry": time.time() + 30 * 86400,
        "client_id": "euda-00000000-0000-0000-0000-000000000009",
    }
)
_ROW = "a fictional cached row"
_EXPECTED = {"db": [_ROW], "client": _CLIENT, "token": _TOKEN}
_PARTS = {"cache": ("db",), "sign-in": ("client", "token")}
_LINK_UNSUPPORTED = OSError(errno.EPERM, "hard links are not supported here")
_ROUTES = pytest.mark.parametrize("route", ["link", "copy"], ids=["hard-link", "no-hard-links"])
# A history row, as a merge carries it: the row's battery is named by _ROW.
_ADD_BATTERY = (
    "INSERT INTO batteries (bike_id, battery_id, captured_at) VALUES ('a fictional bike', ?, ?)"
)


def _add_battery(path, battery, day="a fictional day"):
    conn = sqlite3.connect(path)
    try:
        conn.execute(_ADD_BATTERY, (battery, day))
        conn.commit()
    finally:
        conn.close()


def _make_db(path):
    """A cache as every release made it, holding one history row."""
    conn = sqlite3.connect(path)
    conn.executescript(db.SCHEMA)
    conn.close()
    _add_battery(path, _ROW)


def _old_files(module_file):
    root = Path(module_file).resolve().parent.parent.parent
    return {
        "db": root / "bosch_flow.db",
        "client": root / "config" / "bosch_config.json",
        "token": root / "config" / "bosch_tokens.json",
    }


def _new_files(home):
    return {
        "db": home / ".local" / "share" / "bosch-flow-mcp" / "bosch_flow.db",
        "client": home / ".config" / "bosch-flow-mcp" / "bosch_config.json",
        "token": home / ".config" / "bosch-flow-mcp" / "bosch_tokens.json",
    }


def _plant(module_file, names=("db", "client", "token")):
    old = _old_files(module_file)
    old["client"].parent.mkdir(parents=True, exist_ok=True)
    if "db" in names:
        _make_db(old["db"])
    if "client" in names:
        old["client"].write_text(_CLIENT)
    if "token" in names:
        old["token"].write_text(_TOKEN)
    return old


def _read(name, path):
    if name != "db":
        return Path(path).read_text()
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    conn = sqlite3.connect(f"file:{quote(os.fsencode(path))}?mode=ro", uri=True)
    try:
        return [row[0] for row in conn.execute("SELECT battery_id FROM batteries ORDER BY id")]
    finally:
        conn.close()


def _complete(files, names=("db", "client", "token")):
    try:
        return all(_read(name, files[name]) == _EXPECTED[name] for name in names)
    except (OSError, sqlite3.Error):
        return False


def _retired(old_db, home):
    """Whether the old cache was retired: a link to the new one, or on Windows kept whole."""
    new = _new_files(home)["db"]
    if not _POSIX:
        return old_db.is_file() and not old_db.is_symlink()
    return old_db.is_symlink() and old_db.resolve() == new.resolve()


def _plan(module_file, home, uid=_UID):
    return config.plan_migration(module_file, config.resolve_layout(module_file, home, {}), uid)


def _start(module_file, home, uid=_UID):
    """What a start does, the lock included. Returns the last plan made."""
    plans = []

    def planner():
        plans.append(_plan(module_file, home, uid))
        return plans[-1]

    migrate.move(planner)
    return plans[-1]


@contextlib.contextmanager
def _lock_held(folder):
    """Hold the move lock in `folder` through a descriptor of the test's own."""
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder / ".move.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
    finally:
        os.close(fd)


def _tree(*roots):
    """Every path under the roots with its kind, mode and contents."""
    found = {}
    for root in roots:
        for path in sorted(Path(root).rglob("*")):
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                found[path] = ("link", os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                found[path] = ("dir", stat.S_IMODE(info.st_mode))
            else:
                found[path] = ("file", stat.S_IMODE(info.st_mode), path.read_bytes())
    return found


def _logged(caplog):
    return [r.getMessage() for r in caplog.records]


def _temporary_names(folder):
    """The hidden names a move gives its copies before placing them."""
    return [p.name for p in Path(folder).iterdir() if p.name.startswith(".bosch")]


def _failure(part, step, error):
    return (
        f"could not move the {part} from the previous install's location ({step}: {error}); "
        "it stays there and the next start tries again"
    )


# Every old location here is outside the home directory, so it is described.
_OLD_CONFIG = "config in the folder that holds the previous install's site-packages"
_OLD_DB = "bosch_flow.db in the folder that holds the previous install's site-packages"


def _refused_sign_in(folder, reason):
    """The lines for a sign-in refused for its owner or mode, which name its folder in full
    and the ways out. `tests/test_migrate_sources.py` pins the lines for every reason."""
    return [
        f"left the sign-in at {folder}, because {reason}",
        "to bring it across, make those files and their folder your own and writable by you alone",
        "after that, quit every MCP client and start them again; or sign in afresh with "
        "bosch-flow-mcp auth",
    ]


def _kept_line(reason):
    return (
        f"brought the cache across, but left the old file at {_OLD_DB}, because {reason}; a later "
        "start brings across anything added to it"
    )


def _lock_failed(*folders):
    return [
        "could not take the lock to move files from the previous install's location (OSError); "
        "the next start tries again",
        f"if this repeats, check that you can write to {' and '.join(map(str, folders))}, and "
        "that .move.lock there is a file, not a link",
    ]


# What a failure on a locked database adds.
_BUSY_HINT = (
    "if this repeats, another process is holding the database: quit every MCP client, and any "
    "older release still running, then start one again"
)


_CANNOT_MERGE = [
    "could not merge the cache into ~/.local/share/bosch-flow-mcp/bosch_flow.db, because that "
    "file is not a cache this server can read; the old cache stays where it is",
    "moving that file aside lets the next start bring the old cache there",
]


_MOVED_BOTH = (
    "moved the cache and the sign-in from the previous install's location to "
    "~/.local/share/bosch-flow-mcp and ~/.config/bosch-flow-mcp"
)
_MOVED_CACHE = (
    "moved the cache from the previous install's location to ~/.local/share/bosch-flow-mcp"
)
_MOVED_SIGN_IN = (
    "moved the sign-in from the previous install's location to ~/.config/bosch-flow-mcp"
)
_MERGED_CACHE = "merged the previous install's cache into the one in ~/.local/share/bosch-flow-mcp"


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def env(tmp_path):
    return fake_env(tmp_path / "env")


@pytest.fixture
def capture(caplog):
    caplog.set_level("INFO", logger="bosch_flow_mcp.migrate")
    return caplog


# --- Outcome ---------------------------------------------------------------


def test_a_first_start_moves_the_whole_set_and_leaves_nothing_else(env, home):
    old = _plant(env)
    _start(env, home)

    new = _new_files(home)
    assert _complete(new)
    assert _retired(old["db"], home)
    assert {p.name for p in new["token"].parent.iterdir()} == {
        "bosch_config.json",
        "bosch_tokens.json",
        ".migrated",
        ".move.lock",
    }
    in_data_folder = {p.name for p in new["db"].parent.iterdir()}
    assert in_data_folder == {"bosch_flow.db", ".migrated", ".move.lock"}
    left = {"bosch_config.json", "bosch_tokens.json"} if _POSIX else set()
    assert {p.name for p in old["token"].parent.iterdir()} == left


# --- One start moves at a time ---------------------------------------------------


@pytest.mark.parametrize("folder", ["db", "token"], ids=["cache-folder", "sign-in-folder"])
def test_a_start_while_another_holds_the_lock_moves_nothing(env, home, folder):
    old = _plant(env)
    new = _new_files(home)
    with _lock_held(new[folder].parent):
        _start(env, home)
        assert _complete(old)
        assert not any(path.exists() for path in new.values())
    _start(env, home)
    assert _complete(new)


_HOLD = """
import os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
if sys.platform == "win32":
    import msvcrt
    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
else:
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
print("held", flush=True)
sys.stdin.read()
"""


def test_a_start_while_another_process_holds_the_lock_returns_at_once(env, home):
    old = _plant(env)
    folder = _new_files(home)["db"].parent
    folder.mkdir(parents=True)
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD, str(folder / ".move.lock")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        mover = threading.Thread(target=_start, args=(env, home), daemon=True)
        mover.start()
        mover.join(timeout=30)
        assert not mover.is_alive(), "the start waited for the lock"
        assert _complete(old)
    finally:
        holder.stdin.close()
        holder.wait(timeout=30)
    _start(env, home)
    assert _complete(_new_files(home))


def test_a_start_while_another_is_moving_plans_once_and_never_under_the_lock(env, home, tripwire):
    """So it can neither mark a part from the other's copies nor replace a cache twice."""
    _plant(env)
    new = _new_files(home)
    second = []

    def planner():
        second.append(_plan(env, home))
        return second[-1]

    def meanwhile(index, name, args, kwargs):
        if name == "link" and Path(args[1]) == new["token"]:
            tripwire.after = None
            migrate.move(planner)

    tripwire.after = meanwhile
    _start(env, home)
    tripwire.after = None

    assert len(second) == 1, "the second start planned while the first held the lock"
    assert _complete(new)


def test_the_plan_applied_is_the_one_made_under_the_lock(env, home, capture):
    """Another start finished between the first look and the lock, so nothing is left to do."""
    _plant(env)
    plans = []

    def planner():
        plan = _plan(env, home)
        if not plans:
            migrate.apply(plan)
            capture.clear()
        plans.append(plan)
        return plan

    migrate.move(planner)

    assert len(plans) == 2 and plans[1] is None
    assert _logged(capture) == []
    assert _complete(_new_files(home))


def test_a_part_that_appears_under_the_lock_waits_for_the_next_start(env, home):
    """Its folder's lock was never taken, so this start leaves it alone."""
    _plant(env)
    new = _new_files(home)
    marker = new["token"].parent / ".migrated"
    marker.parent.mkdir(parents=True)
    marker.write_text("")
    calls = []

    def planner():
        plan = _plan(env, home)
        if not calls:
            marker.unlink()
        calls.append(plan)
        return plan

    migrate.move(planner)

    assert [p.name for p in calls[1].parts] == ["cache", "sign-in"]
    assert _complete(new, _PARTS["cache"])
    assert not new["token"].exists()
    _start(env, home)
    assert _complete(new)


_NO_LOCKS_HERE = (
    "this filesystem cannot lock files, so the files from the previous install's location "
    "are moved without the lock"
)


@pytest.mark.parametrize(
    "error, moved",
    [
        (errno.ENOLCK, True),
        (errno.ENOSYS, True),
        (getattr(errno, "EOPNOTSUPP", errno.ENOSYS), True),
        (getattr(errno, "ENOTSUP", errno.ENOSYS), True),
        (errno.EIO, False),
    ],
    ids=["ENOLCK", "ENOSYS", "EOPNOTSUPP", "ENOTSUP", "EIO"],
)
def test_a_filesystem_that_cannot_lock_still_lets_the_move_happen(
    env, home, capture, monkeypatch, error, moved
):
    """Some network and FUSE home folders refuse every lock; any other error stops the move."""
    old = _plant(env)

    def flock(fd, operation):
        raise OSError(error, "refused")

    monkeypatch.setattr(migrate, "fcntl", types.SimpleNamespace(flock=flock, LOCK_EX=2, LOCK_NB=4))
    _start(env, home)

    if moved:
        assert _logged(capture) == [_NO_LOCKS_HERE, _MOVED_BOTH]
        assert _complete(_new_files(home))
    else:
        new = _new_files(home)
        assert _logged(capture) == _lock_failed(new["token"].parent, new["db"].parent)
        assert _complete(old)


@skip_non_posix
def test_a_lock_path_that_is_a_link_is_not_followed(env, home, tmp_path, capture):
    old = _plant(env, ("client", "token"))
    folder = _new_files(home)["token"].parent
    folder.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    (folder / ".move.lock").symlink_to(elsewhere)

    _start(env, home)

    assert not elsewhere.exists()
    assert _logged(capture) == _lock_failed(folder)
    assert _complete(old, _PARTS["sign-in"])


def test_a_sync_that_ran_while_the_move_was_locked_does_not_strand_the_old_cache(env, home):
    """Its move turned away, the sync carries on: it creates the new cache and logs there."""
    old = _plant(env)
    new = _new_files(home)
    with _lock_held(new["db"].parent):
        _start(env, home)
        conn = db.get_db(new["db"])
        db.log_sync(conn, "bikes", "auth_error", notes="no token")
        conn.close()

    _start(env, home)

    assert _complete(new)
    assert _retired(old["db"], home)
    conn = sqlite3.connect(new["db"])
    try:
        attempts = conn.execute("SELECT status FROM sync_log").fetchall()
    finally:
        conn.close()
    assert attempts == [("auth_error",)], "the new cache's own record of its sync was lost"


_DB_PATH_TAKES_A_FILE = "; BOSCH_FLOW_MCP_DB_PATH names the database file, not a folder"


def _fell_back_lines(folders, variables, which="that folder"):
    """The way out first, which keeps the move; the variables second, which stop it."""
    return [
        f"could not use {folders}, so the old location in this environment is used this time; "
        f"make {which} your own and writable, and the next start moves your files there",
        f"to keep them elsewhere instead, move them there yourself and set {variables}, which "
        "stops the move" + (_DB_PATH_TAKES_A_FILE if "DB_PATH" in variables else ""),
    ]


@pytest.mark.parametrize(
    "fell_back, named, variable",
    [
        ("config", "~/.config/bosch-flow-mcp", "BOSCH_FLOW_MCP_CONFIG_DIR"),
        ("db", "~/.local/share/bosch-flow-mcp", "BOSCH_FLOW_MCP_DB_PATH"),
    ],
    ids=["config-folder", "data-folder"],
)
def test_the_fallback_line_names_only_the_folder_that_fell_back(
    capture, monkeypatch, fell_back, named, variable
):
    monkeypatch.setattr(config, "FELL_BACK", True)
    monkeypatch.setattr(config, "CONFIG_DIR_FELL_BACK", fell_back == "config")
    monkeypatch.setattr(config, "DB_PATH_FELL_BACK", fell_back == "db")
    monkeypatch.setattr(config, "pending_migration", lambda: None)
    migrate.run()
    assert _logged(capture) == _fell_back_lines(named, variable)


def test_a_deleted_token_is_not_brought_back_from_an_older_uv_environment(tmp_path):
    cache = tmp_path / "uv-cache"
    (cache / "archive-v0").mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    running = fake_env(cache / "archive-v0" / "running")
    _plant(fake_env(cache / "archive-v0" / "newer"))
    older = _plant(fake_env(cache / "archive-v0" / "older"))
    for path in older.values():
        os.utime(path, (1_000, 1_000))
    home = tmp_path / "home"
    home.mkdir()
    new = _new_files(home)

    _start(running, home)
    assert _complete(new)
    new["token"].unlink()

    assert _start(running, home) is None
    assert not new["token"].exists()
    assert not older["token"].is_symlink() and older["token"].read_text() == _TOKEN


@skip_non_posix
def test_the_old_client_and_token_paths_become_links_to_the_new_files(env, home):
    old = _plant(env)
    _start(env, home)
    for name in ("client", "token"):
        assert old[name].is_symlink()
        assert old[name].resolve() == _new_files(home)[name].resolve()


@skip_non_posix
def test_an_older_release_still_finds_its_client_config_after_the_move(env, home):
    """An older release reads the client config by its old path to pick the client."""
    old = _plant(env)
    _start(env, home)
    assert old["client"].exists() and old["client"].read_text() == _CLIENT


@pytest.mark.skipif(_POSIX, reason="Windows removes or keeps the old files instead")
def test_on_windows_the_old_sign_in_is_removed_and_the_old_cache_kept(env, home):
    """A cache kept is merged again by a later start if it changes."""
    old = _plant(env)
    _start(env, home)
    assert not os.path.lexists(old["client"]) and not os.path.lexists(old["token"])
    assert _read("db", old["db"]) == [_ROW]


def test_a_second_start_changes_nothing_and_a_deleted_file_is_not_brought_back(env, home, tmp_path):
    _plant(env)
    _start(env, home)
    after_first = _tree(tmp_path)

    assert _start(env, home) is None
    assert _tree(tmp_path) == after_first

    _new_files(home)["token"].unlink()
    assert _start(env, home) is None
    assert not _new_files(home)["token"].exists()


# --- A cache already at the destination: the merge ---------------------------


@pytest.mark.parametrize("holds", ["nothing", "rows-of-its-own"])
def test_the_old_cache_is_merged_into_a_new_one_already_there(env, home, capture, holds):
    """Rows the new cache holds stay, the old cache's arrive, and the old file goes."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    if holds == "rows-of-its-own":
        _add_battery(new, "a battery the new cache synced", "a later day")

    _start(env, home)

    ours = ["a battery the new cache synced"] if holds == "rows-of-its-own" else []
    assert _read("db", new) == [*ours, _ROW]
    assert _logged(capture) == [_MERGED_CACHE]
    assert _retired(old["db"], home)
    assert (new.parent / ".migrated").exists()


@pytest.mark.parametrize("contents", ["not-a-database", "a-folder", "a-database-of-another-kind"])
def test_a_cache_that_cannot_be_merged_into_says_why_at_every_start_and_stays(
    env, home, capture, contents
):
    """There is no other report of it, so the line names the way out."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    new.parent.mkdir(parents=True)
    if contents == "not-a-database":
        new.write_bytes(b"this is not a database")
    elif contents == "a-folder":
        new.mkdir()
    else:
        conn = sqlite3.connect(new)
        conn.execute("CREATE TABLE notes (v TEXT)")
        conn.close()

    for _ in range(2):
        capture.clear()
        _start(env, home)
        assert _logged(capture) == _CANNOT_MERGE

    assert _read("db", old["db"]) == [_ROW]
    assert not (new.parent / ".migrated").exists()
    if contents != "a-folder":
        new.unlink()
    else:
        new.rmdir()
    _start(env, home)
    assert _read("db", new) == [_ROW]


@skip_non_posix
@pytest.mark.parametrize("through_a_link", [False, True], ids=["pipe", "link-to-a-pipe"])
def test_a_pipe_at_the_cache_path_does_not_hang_the_merge(
    env, home, tmp_path, capture, through_a_link
):
    """SQLite would wait on it for a writer."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    new.parent.mkdir(parents=True)
    pipe = tmp_path / "a-pipe" if through_a_link else new
    os.mkfifo(pipe)
    if through_a_link:
        new.symlink_to(pipe)
    try:
        mover = threading.Thread(target=_start, args=(env, home), daemon=True)
        mover.start()
        mover.join(timeout=30)
    finally:
        _release_a_reader(pipe)

    assert not mover.is_alive(), "the merge hung on a pipe at the cache path"
    assert _logged(capture) == _CANNOT_MERGE
    assert _read("db", old["db"]) == [_ROW]


def test_a_cache_a_server_has_open_gets_the_old_rows_in_place(env, home):
    """Renaming over it would leave the server reading an orphaned inode."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    inode = os.stat(new).st_ino
    server = sqlite3.connect(new)
    try:
        assert server.execute("SELECT count(*) FROM batteries").fetchone()[0] == 0
        _start(env, home)
        assert [row[0] for row in server.execute("SELECT battery_id FROM batteries")] == [_ROW]
    finally:
        server.close()
    assert os.stat(new).st_ino == inode
    assert _retired(old["db"], home)


def test_a_cache_a_reader_holds_past_the_wait_leaves_both_files_as_they_were(
    env, home, capture, monkeypatch
):
    """The merge commits only once no reader holds the new cache; the next start merges."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    before = new.read_bytes()
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 0.2)
    reader = sqlite3.connect(new, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM sync_log").fetchone()
    try:
        mover = threading.Thread(target=_start, args=(env, home), daemon=True)
        mover.start()
        mover.join(timeout=30)
        assert not mover.is_alive(), "the merge hung on a cache a reader holds"
    finally:
        reader.execute("ROLLBACK")
        reader.close()

    assert _logged(capture) == [
        _failure("cache", "merging the database", "OperationalError"),
        _BUSY_HINT,
    ]
    assert new.read_bytes() == before
    assert _read("db", old["db"]) == [_ROW]
    _start(env, home)
    assert _read("db", new) == [_ROW]


@skip_non_posix
def test_a_merged_cache_is_made_private_and_one_behind_a_link_too(env, home, tmp_path, open_umask):
    """`get_db` made it with the umask's mode; the link stays and the file it names changes."""
    _plant(env, ("db",))
    target = tmp_path / "elsewhere.db"
    db.get_db(target).close()
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o644
    new = _new_files(home)["db"]
    new.parent.mkdir(parents=True)
    new.symlink_to(target)

    _start(env, home)

    assert new.is_symlink()
    assert _read("db", target) == [_ROW]
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600


@skip_non_posix
@pytest.mark.parametrize(
    "error, merged",
    [
        (errno.EPERM, True),
        (getattr(errno, "ENOTSUP", errno.EPERM), True),
        (getattr(errno, "EOPNOTSUPP", errno.EPERM), True),
        (errno.EIO, False),
    ],
    ids=["EPERM", "ENOTSUP", "EOPNOTSUPP", "EIO"],
)
def test_a_filesystem_that_refuses_the_chmod_still_lets_the_cache_be_merged(
    env, home, capture, open_umask, monkeypatch, error, merged
):
    """Patched on `os` itself, so the tripwire still watches the call."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()

    def fchmod(fd, mode):
        raise OSError(error, "refused")

    monkeypatch.setattr(os, "fchmod", fchmod)
    _start(env, home)

    if merged:
        assert _logged(capture) == [_MERGED_CACHE]
        assert _read("db", new) == [_ROW]
    else:
        assert _logged(capture) == [_failure("cache", "merging the database", "OSError")]
        assert _read("db", new) == []
        assert _read("db", old["db"]) == [_ROW]
    assert stat.S_IMODE(os.stat(new).st_mode) == 0o644


@skip_non_posix
def test_a_cache_owned_by_another_user_is_merged_into_but_not_changed_in_mode(
    env, home, open_umask, monkeypatch
):
    """Only a file this user owns is made private."""
    _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    inode, real_fstat = os.stat(new).st_ino, os.fstat

    def fstat(fd):
        result = real_fstat(fd)
        if result.st_ino != inode:
            return result
        values = list(result)
        values[stat.ST_UID] = result.st_uid + 1
        return os.stat_result(values)

    with monkeypatch.context() as patched:
        patched.setattr(os, "fstat", fstat)
        _start(env, home)

    assert _read("db", new) == [_ROW]
    assert stat.S_IMODE(os.stat(new).st_mode) == 0o644


def test_a_cache_removed_after_planning_gets_the_whole_old_one(env, home, capture):
    """With nothing there by the time the part runs, the old cache is placed whole."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    plan = _plan(env, home)
    new.unlink()

    migrate.apply(plan)

    assert _logged(capture) == [_MOVED_CACHE]
    assert _read("db", new) == [_ROW]
    assert _retired(old["db"], home)


@pytest.mark.skipif(not _POSIX, reason="Windows refuses to remove a file the merge holds open")
def test_a_cache_removed_just_before_sqlite_opens_it_is_not_created_again(
    env, home, capture, monkeypatch
):
    """`mode=rw`: SQLite would otherwise create it with the umask's mode and no schema."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    uri = f"file:{quote(os.fsencode(new))}?mode=rw"
    real_connect, removed = sqlite3.connect, []

    def connect(database, *args, **kwargs):
        if database == uri:
            new.unlink()
            removed.append(database)
        return real_connect(database, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "connect", connect)
        _start(env, home)

    assert removed, "the cache was never opened, so this proves nothing"
    assert _logged(capture) == [_failure("cache", "merging the database", "OperationalError")]
    assert not new.exists()
    assert _read("db", old["db"]) == [_ROW]


# --- Another account's cache ----------------------------------------------------


def _jwt(subject):
    payload = base64.urlsafe_b64encode(json.dumps({"sub": subject}).encode()).rstrip(b"=")
    return f"e30.{payload.decode()}.c2ln"


def _signed_in(path, subject):
    path.parent.mkdir(parents=True, exist_ok=True)
    token = {"access_token": _jwt(subject), "refresh_token": _jwt(subject), "expiry": 0}
    path.write_text(json.dumps(token))


def _another_accounts_cache(env, home):
    """An old cache whose token is another account's than the one at the new location."""
    old = _plant(env, ("db",))
    _signed_in(old["token"], "another-fictional-account")
    _signed_in(_new_files(home)["token"], "a-fictional-account")
    return old


def _copies(home):
    folder = _new_files(home)["db"].parent
    return sorted(p for p in folder.iterdir() if p.name.startswith(".set-aside-"))


def _aside_lines(copy):
    return [
        f"left the cache at {_OLD_DB}, because it holds another Bosch account's data; a copy is "
        f"at ~/.local/share/bosch-flow-mcp/{copy.name}",
        "to read that account's data, first copy that file elsewhere, since a later start can "
        "replace it",
        "then name your copy in BOSCH_FLOW_MCP_DB_PATH, and set BOSCH_FLOW_MCP_CONFIG_DIR to a "
        "folder signed in to that account",
    ]


@pytest.mark.parametrize("new_cache", ["absent", "present"])
def test_another_accounts_cache_is_left_whole_with_a_copy_beside_the_new_one(
    env, home, capture, new_cache
):
    """Neither placed nor merged: its bikes and history are not this account's."""
    old = _another_accounts_cache(env, home)
    new = _new_files(home)["db"]
    if new_cache == "present":
        db.get_db(new).close()

    _start(env, home)

    (copy,) = _copies(home)
    assert _logged(capture) == _aside_lines(copy)
    assert _read("db", old["db"]) == [_ROW] and not old["db"].is_symlink()
    assert _read("db", copy) == [_ROW]
    assert (new.exists() and _read("db", new) == []) if new_cache == "present" else not new.exists()
    if _POSIX:
        assert stat.S_IMODE(os.stat(copy).st_mode) == 0o600

    capture.clear()
    assert _start(env, home) is None
    assert _logged(capture) == []


def test_a_later_copy_of_another_accounts_cache_replaces_the_earlier_one(env, home):
    old = _another_accounts_cache(env, home)
    _start(env, home)
    (_new_files(home)["db"].parent / ".migrated").unlink()
    _add_battery(old["db"], "a battery the other account synced", "a later day")

    _start(env, home)

    (copy,) = _copies(home)
    assert _read("db", copy) == [_ROW, "a battery the other account synced"]


def test_another_accounts_cache_that_cannot_be_copied_is_tried_again(env, home, capture, tripwire):
    _another_accounts_cache(env, home)
    tripwire.errors["mkstemp"] = PermissionError(errno.EACCES, "denied")
    _start(env, home)
    del tripwire.errors["mkstemp"]

    assert _logged(capture) == [
        f"left the cache at {_OLD_DB}, because it holds another Bosch account's data, but could "
        "not copy it to ~/.local/share/bosch-flow-mcp (PermissionError); the next start tries "
        "again"
    ]
    assert _copies(home) == []
    assert not (_new_files(home)["db"].parent / ".migrated").exists()
    _start(env, home)
    assert len(_copies(home)) == 1


# --- Retiring the old cache ---------------------------------------------------


def _kept_record(home):
    """{old cache: stamp} as the cache's marker records them."""
    return config.read_kept(_new_files(home)["db"].parent / ".migrated")


def _no_merge(*args):
    pytest.fail("an old cache unchanged since it was merged was merged again")


@skip_non_posix
def test_an_older_release_writes_into_the_new_cache_through_the_link(env, home):
    """While its write is open, the journal sits beside the new cache, not beside the link,
    so a crash mid-write is rolled back the next time the new cache is opened."""
    old = _plant(env, ("db",))
    _start(env, home)
    new = _new_files(home)["db"]

    conn = sqlite3.connect(old["db"])
    try:
        conn.execute(_ADD_BATTERY, ("a battery an older release synced", "a later day"))
        assert Path(f"{new}-journal").is_file(), (
            "the write opened no journal, so this shows nothing"
        )
        assert not Path(f"{old['db']}-journal").exists()
        conn.commit()
    finally:
        conn.close()

    assert _read("db", new) == [_ROW, "a battery an older release synced"]


@skip_non_posix
def test_a_write_under_way_on_the_old_cache_is_refused_rather_than_lost(env, home):
    """A connection an older release opened before the retire cannot write into the
    file the link replaced; its next connection reaches the new cache."""
    old = _plant(env, ("db",))
    before = sqlite3.connect(old["db"])
    try:
        before.execute("SELECT count(*) FROM batteries").fetchone()
        _start(env, home)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            before.execute(_ADD_BATTERY, ("a battery written too late", "a later day"))
            before.commit()
    finally:
        before.close()

    after = sqlite3.connect(old["db"])
    try:
        after.execute(_ADD_BATTERY, ("a battery its next connection wrote", "a later day"))
        after.commit()
    finally:
        after.close()
    assert _read("db", _new_files(home)["db"]) == [_ROW, "a battery its next connection wrote"]


@skip_non_posix
def test_a_write_to_the_old_cache_after_the_merge_is_merged_by_the_next_start(
    env, home, capture, monkeypatch
):
    """The retire's look at the stamp, under the old cache's write lock, sees it."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    retire_cache = migrate._retire_cache

    def write_then_retire(source, destination, merged):
        _add_battery(source, "a battery written after the merge", "a later day")
        return retire_cache(source, destination, merged)

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_retire_cache", write_then_retire)
        _start(env, home)

    assert _logged(capture) == [_kept_line("it changed after it was merged"), _MERGED_CACHE]
    assert list(_kept_record(home)) == [old["db"]]
    assert _read("db", old["db"]) == [_ROW, "a battery written after the merge"]

    capture.clear()
    _start(env, home)

    assert _read("db", new) == [_ROW, "a battery written after the merge"]
    assert _retired(old["db"], home)
    assert _kept_record(home) == {}


@skip_non_posix
@pytest.mark.parametrize("why", ["busy", "no-link"])
def test_a_cache_that_could_not_be_retired_is_retired_by_the_next_start_unmerged(
    env, home, capture, tripwire, monkeypatch, why
):
    """Kept and recorded at the stamp it was merged at; unchanged, it is not merged again."""
    old = _plant(env, ("db",))
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 0.2)
    holder = None
    if why == "busy":
        retire_cache = migrate._retire_cache

        def busy_then_retire(source, destination, merged):
            nonlocal holder
            holder = sqlite3.connect(source, isolation_level=None, check_same_thread=False)
            holder.execute("BEGIN IMMEDIATE")
            return retire_cache(source, destination, merged)

        monkeypatch.setattr(migrate, "_retire_cache", busy_then_retire)
        reason = "another process is writing to it"
    else:
        tripwire.errors["symlink"] = OSError(errno.EPERM, "refused")
        reason = "it could not be replaced by a link (PermissionError)"
    try:
        _start(env, home)
    finally:
        if holder is not None:
            holder.execute("ROLLBACK")
            holder.close()
        tripwire.errors.pop("symlink", None)
        monkeypatch.undo()

    assert _logged(capture) == [_kept_line(reason), _MOVED_CACHE]
    assert list(_kept_record(home)) == [old["db"]]

    capture.clear()
    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_merge", _no_merge)
        patched.setattr(migrate, "_copy", _no_merge)
        _start(env, home)

    assert _logged(capture) == []
    assert _retired(old["db"], home)
    assert _read("db", _new_files(home)["db"]) == [_ROW]
    assert _kept_record(home) == {}


def test_a_start_killed_after_the_merge_commits_is_finished_by_the_next(env, home, monkeypatch):
    """Killed before the old cache is retired or the marker written: the next start merges
    again, adding nothing, and retires it."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()

    def killed(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_retire_cache", killed)
        with pytest.raises(KeyboardInterrupt):
            _start(env, home)

    assert _read("db", new) == [_ROW]
    assert _read("db", old["db"]) == [_ROW]
    assert not (new.parent / ".migrated").exists()

    _start(env, home)

    assert _read("db", new) == [_ROW]
    assert _retired(old["db"], home)


@pytest.mark.skipif(_POSIX, reason="POSIX retires the old cache as a link")
def test_on_windows_a_kept_cache_is_merged_again_only_once_it_changes(env, home, monkeypatch):
    old = _plant(env, ("db",))
    _start(env, home)
    assert list(_kept_record(home)) == [old["db"]]

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_merge", _no_merge)
        _start(env, home)

    _add_battery(old["db"], "a battery an older release synced", "a later day")
    _start(env, home)
    assert _read("db", _new_files(home)["db"]) == [_ROW, "a battery an older release synced"]


def test_an_old_location_is_named_in_home_form_or_described(tmp_path, monkeypatch):
    """A log line names no absolute path, which can name the user's account."""
    monkeypatch.setattr(config, "_home", lambda: tmp_path)
    under = tmp_path / ".cache" / "uv" / "archive-v0" / "id" / "lib" / "python3.13"
    assert migrate._shown(under / "bosch_flow.db") == (
        "~/.cache/uv/archive-v0/id/lib/python3.13/bosch_flow.db"
    )
    elsewhere = Path(tempfile.gettempdir()).resolve() / "not-under-the-home" / "config"
    assert migrate._shown(elsewhere) == _OLD_CONFIG
    monkeypatch.setattr(config, "_home", lambda: None)
    assert migrate._shown(under / "bosch_flow.db") == _OLD_DB


@skip_non_posix
def test_an_old_location_under_a_linked_home_is_still_in_home_form(tmp_path, monkeypatch):
    """The old location is a resolved path, and the home directory may be a link to it."""
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    (tmp_path / "linked-home").symlink_to(real_home, target_is_directory=True)
    monkeypatch.setattr(config, "_home", lambda: tmp_path / "linked-home")
    assert migrate._shown(real_home / "env" / "bosch_flow.db") == "~/env/bosch_flow.db"


# --- Each part on its own ---------------------------------------------------


def test_a_cache_that_failed_once_still_arrives_after_the_new_one_was_created(env, home, tripwire):
    old = _plant(env)
    tripwire.errors["connect"] = OSError(errno.EIO, "transient")
    _start(env, home)
    del tripwire.errors["connect"]
    assert _complete(_new_files(home), _PARTS["sign-in"])

    db.get_db(_new_files(home)["db"]).close()
    _start(env, home)

    assert _read("db", _new_files(home)["db"]) == [_ROW]
    assert _retired(old["db"], home)


def test_a_write_to_the_new_cache_during_the_merge_is_waited_for_and_kept(
    env, home, capture, monkeypatch, tripwire
):
    """The merge takes the write lock under the move's own busy timeout, so it waits."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 3)
    writer = sqlite3.connect(new, isolation_level=None, check_same_thread=False)
    writer.execute("BEGIN")
    writer.execute(_ADD_BATTERY, ("a battery a sync was writing", "a later day"))
    target = f"file:{quote(os.fsencode(new))}?mode=rw"
    timeouts, commits = [], []

    def commit_soon(index, name, args, kwargs):
        if name == "connect" and str(args[0]).endswith("?mode=rw"):
            timeouts.append(kwargs.get("timeout"))
            if args[0] == target:
                commits.append(threading.Timer(0.3, writer.execute, ("COMMIT",)))
                commits[-1].start()

    tripwire.after = commit_soon
    try:
        _start(env, home)
    finally:
        tripwire.after = None
        for commit in commits:
            commit.join()
        writer.close()

    assert commits, "the destination was never opened, so this proves nothing"
    # The merge's connection, then the retire's, which a platform that keeps the old cache skips.
    opened = [3, 3] if config._LINKS_OLD_CACHE else [3]
    assert timeouts == opened, "a cache was opened without the move's own busy timeout"
    assert _logged(capture) == [_MERGED_CACHE]
    assert _read("db", new) == ["a battery a sync was writing", _ROW]
    assert _retired(old["db"], home)


@pytest.mark.parametrize("destination", ["absent", "empty"])
def test_an_uncontended_copy_is_never_given_up(env, home, monkeypatch, destination):
    """The busy timeout is for a database another process holds, not for one that is only slow."""
    _plant(env, ("db",))
    new = _new_files(home)["db"]
    if destination == "empty":
        db.get_db(new).close()
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 0)
    _start(env, home)
    assert _read("db", new) == [_ROW]


@skip_non_posix
def test_a_start_with_only_a_refused_part_still_says_why(env, home, capture):
    old = _plant(env, ("client", "token"))
    os.chmod(old["client"].parent, 0o777)
    _start(env, home)
    assert _logged(capture) == _refused_sign_in(old["client"].parent, _ANY_CAN_WRITE)


def test_a_database_that_vanishes_after_planning_is_not_created(env, home, capture):
    old = _plant(env)
    plan = _plan(env, home)
    old["db"].unlink()
    migrate.apply(plan)
    assert _logged(capture) == [
        _failure("cache", "copying the database", "FileNotFoundError"),
        _MOVED_SIGN_IN,
    ]
    assert not old["db"].exists()
    assert not _new_files(home)["db"].exists()


def test_a_locked_database_is_left_for_the_next_start_without_hanging(
    env, home, capture, monkeypatch, tripwire
):
    old = _plant(env)
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 0.2)
    timeouts = []

    def record(index, name, args, kwargs):
        if name == "connect" and str(args[0]).startswith("file:"):
            timeouts.append(kwargs.get("timeout"))

    tripwire.after = record
    holder = sqlite3.connect(old["db"], isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        mover = threading.Thread(target=_start, args=(env, home), daemon=True)
        mover.start()
        mover.join(timeout=30)
        assert not mover.is_alive(), "the move hung on a locked database"
    finally:
        holder.execute("ROLLBACK")
        holder.close()
        tripwire.after = None

    assert timeouts == [0.2], "the move did not wait for its own busy timeout"
    assert _logged(capture) == [
        _failure("cache", "copying the database", "OperationalError"),
        _BUSY_HINT,
        _MOVED_SIGN_IN,
    ]
    assert _read("db", old["db"]) == [_ROW]
    assert not _new_files(home)["db"].exists()


def test_the_database_read_lock_is_held_from_before_the_copy_starts(env, home, tripwire):
    """Taken late, the lock lets a writer in between, and `backup()` then waits on it."""
    old = _plant(env, ("db",))
    refused = []

    def try_a_writer(index, name, args, kwargs):
        if name == "connect" and not str(args[0]).startswith("file:"):
            writer = sqlite3.connect(old["db"], timeout=0, isolation_level=None)
            try:
                writer.execute("BEGIN EXCLUSIVE")
                writer.execute("ROLLBACK")
                refused.append(False)
            except sqlite3.OperationalError:
                refused.append(True)
            finally:
                writer.close()

    tripwire.after = try_a_writer
    _start(env, home)
    tripwire.after = None

    assert refused == [True]
    assert _read("db", _new_files(home)["db"]) == [_ROW]


def test_a_part_with_nothing_to_move_is_marked_on_start(env, home):
    new = _new_files(home)
    new["token"].parent.mkdir(parents=True)
    new["token"].write_text(_TOKEN)
    _start(env, home)
    assert (new["token"].parent / ".migrated").exists()


def test_a_part_that_placed_nothing_leaves_no_marker(env, home):
    """Something other than this start put the files there since it planned."""
    _plant(env, ("client", "token"))
    plan = _plan(env, home)
    new = _new_files(home)
    new["token"].parent.mkdir(parents=True)
    for name in ("client", "token"):
        new[name].write_text("another start's copy")

    migrate.apply(plan)

    assert not (new["token"].parent / ".migrated").exists()
    for name in ("client", "token"):
        new[name].unlink()
    _start(env, home)
    assert _complete(new, _PARTS["sign-in"])


@skip_non_posix
def test_a_database_another_process_has_open_still_moves(env, home):
    old = _plant(env)
    reader = sqlite3.connect(old["db"])
    try:
        assert reader.execute("SELECT count(*) FROM batteries").fetchone()[0] == 1
        _start(env, home)
    finally:
        reader.close()
    assert _complete(_new_files(home))
    assert _retired(old["db"], home)


@pytest.mark.skipif(_POSIX, reason="POSIX links a database another process has open")
def test_on_windows_a_database_another_process_has_open_stays_and_the_set_arrives(
    env, home, capture
):
    old = _plant(env)
    reader = sqlite3.connect(old["db"])
    try:
        assert reader.execute("SELECT count(*) FROM batteries").fetchone()[0] == 1
        _start(env, home)
    finally:
        reader.close()
    assert _logged(capture) == [_MOVED_BOTH]
    assert _complete(_new_files(home))
    assert _read("db", old["db"]) == [_ROW]


def _release_a_reader(pipe):
    """Open a pipe for writing without waiting, so a reader stuck on it gets free."""
    with contextlib.suppress(OSError):
        os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))


# --- A source that changes or is swapped during the move -------------------


def test_a_token_refreshed_during_the_move_stays_where_it_is(env, home, tripwire, capture):
    old = _plant(env)
    new = _new_files(home)

    def refresh(index, name, args, kwargs):
        if name == "link" and Path(args[1]) == new["token"]:
            old["token"].write_text(_TOKEN + " ")

    tripwire.after = refresh
    _start(env, home)
    tripwire.after = None

    assert _logged(capture) == [
        _failure("sign-in", "checking the token file", "MoveAbandoned"),
        _MOVED_CACHE,
    ]
    assert not old["token"].is_symlink() and old["token"].read_text() == _TOKEN + " "
    assert not old["client"].is_symlink()
    assert not new["token"].exists() and not new["client"].exists()
    assert not (new["token"].parent / ".migrated").exists()

    _start(env, home)
    assert new["token"].read_text() == _TOKEN + " "


# Long enough to add a page, so the size changes and not only the mtime.
_LATER_ROW = "a fictional row written after the copy " * 200


@_ROUTES
def test_a_write_to_the_old_database_after_its_copy_keeps_it_where_it_is(
    env, home, tripwire, capture, monkeypatch, route
):
    """As an older release still syncing there would make. Removed, its row would be lost."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    if route == "copy":
        tripwire.errors["link"] = _LINK_UNSUPPORTED
    sync_folder = migrate._sync_folder

    def write_then_sync(folder):
        _add_battery(old["db"], _LATER_ROW, "a later day")
        sync_folder(folder)

    monkeypatch.setattr(migrate, "_sync_folder", write_then_sync)
    _start(env, home)

    assert _logged(capture) == [_failure("cache", "checking the database", "MoveAbandoned")]
    assert _read("db", old["db"]) == [_ROW, _LATER_ROW]
    assert not new.exists()
    assert not (new.parent / ".migrated").exists()


@pytest.mark.parametrize("change", ["new-mtime", "new-inode"])
def test_a_source_rewritten_to_the_same_size_is_still_seen_to_change(
    env, home, tripwire, capture, change
):
    old = _plant(env, ("client", "token"))
    new = _new_files(home)
    rewritten = _TOKEN.replace("fictional-access", "fictional-accesz")

    def rewrite(index, name, args, kwargs):
        if name == "link" and Path(args[1]) == new["token"]:
            info = os.stat(old["token"])
            if change == "new-mtime":
                old["token"].write_text(rewritten)
                os.utime(old["token"], ns=(info.st_atime_ns, info.st_mtime_ns + 10**9))
            else:
                other = old["token"].with_name("swapped-in")
                other.write_text(rewritten)
                os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
                os.replace(other, old["token"])

    tripwire.after = rewrite
    _start(env, home)
    tripwire.after = None

    assert _logged(capture) == [_failure("sign-in", "checking the token file", "MoveAbandoned")]
    assert old["token"].read_text() == rewritten
    assert not new["token"].exists()


def test_a_failed_part_takes_back_only_the_copies_it_placed(env, home, tripwire):
    """A copy placed by a hard link keeps its temporary name until the part is settled.

    Its inode stays in use, so a file created after the copy is deleted cannot
    be given its number, as ext4 can give a freed number to the next new file.
    """
    old = _plant(env, ("client", "token"))
    new = _new_files(home)
    links, calls = [], []

    def meanwhile(index, name, args, kwargs):
        calls.append((name, args))
        if name == "link" and Path(args[1]) == new["token"]:
            links.append(os.stat(new["client"]).st_nlink)
            new["client"].unlink()
            new["client"].write_text("another start's copy")
            old["token"].write_text(_TOKEN + " ")

    tripwire.after = meanwhile
    _start(env, home)
    tripwire.after = None

    assert links == [2], "the placed copy was not still held by its temporary name"
    assert new["client"].read_text() == "another start's copy"
    assert not new["token"].exists()
    unlinked = [Path(args[0]) for name, args in calls if name == "unlink"]
    temps = [i for i, path in enumerate(unlinked) if path.name.startswith(".bosch")]
    assert new["token"] in unlinked and temps, unlinked
    assert unlinked.index(new["token"]) < min(temps), "a temporary name went before the copies"
    assert sorted(p.name for p in new["token"].parent.iterdir()) == [
        ".move.lock",
        "bosch_config.json",
    ]


@pytest.mark.parametrize("name", ["db", "token"])
def test_a_new_file_that_cannot_be_examined_is_closed_and_removed(
    env, home, capture, monkeypatch, name
):
    """Windows cannot remove a file that is still open."""
    _plant(env, (name,))
    made = []
    real_mkstemp, real_fstat = tempfile.mkstemp, os.fstat

    def mkstemp(*args, **kwargs):
        made.append(real_mkstemp(*args, **kwargs))
        return made[-1]

    def fstat(fd):
        if made and fd == made[0][0]:
            raise OSError(errno.EIO, "injected failure")
        return real_fstat(fd)

    with monkeypatch.context() as patched:
        patched.setattr(tempfile, "mkstemp", mkstemp)
        patched.setattr(os, "fstat", fstat)
        _start(env, home)

    assert len(made) == 1
    fd, temp = made[0]
    try:
        with pytest.raises(OSError):
            os.fstat(fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    assert _temporary_names(Path(temp).parent) == []
    part = "cache" if name == "db" else "sign-in"
    assert _logged(capture) == [_failure(part, f"copying the {migrate._WHAT[name]}", "OSError")]


def test_a_file_reads_the_same_stamp_through_its_descriptor_and_its_path(tmp_path):
    path = tmp_path / "a-file"
    path.write_text("contents")
    fd = os.open(path, os.O_RDONLY)
    try:
        through_the_descriptor = os.fstat(fd)
    finally:
        os.close(fd)
    assert config.stamp(through_the_descriptor) == config.stamp(os.lstat(path)), (
        "fstat and lstat disagree here, so every byte-file move would be abandoned"
    )
    assert migrate._identity(through_the_descriptor) == migrate._identity(os.stat(path)), (
        "fstat and stat disagree here, so a cache linked to its own source would be merged"
    )


@skip_non_posix
def test_a_marker_path_that_is_a_link_is_not_followed(env, home, tmp_path, capture):
    _plant(env, ("client", "token"))
    folder = _new_files(home)["token"].parent
    folder.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    (folder / ".migrated").symlink_to(elsewhere)

    _start(env, home)

    assert not elsewhere.exists()
    assert "could not record that the sign-in was dealt with (OSError)" in _logged(capture)


@skip_non_posix
@pytest.mark.parametrize(
    "error, moved",
    [
        (errno.EINVAL, True),
        (getattr(errno, "EOPNOTSUPP", errno.EINVAL), True),
        (getattr(errno, "ENOTSUP", errno.EINVAL), True),
        (errno.EBADF, True),
        (errno.EIO, False),
    ],
    ids=["EINVAL", "EOPNOTSUPP", "ENOTSUP", "EBADF", "EIO"],
)
def test_a_folder_that_refuses_to_be_synced(env, home, monkeypatch, capture, error, moved):
    """Some network and FUSE filesystems refuse fsync on a folder; that alone is no failure.

    Patched on `os` itself, so the tripwire still watches the call.
    """
    old = _plant(env, ("client", "token"))
    real_fsync = os.fsync

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(error, "refused")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    _start(env, home)

    if moved:
        assert _logged(capture) == [_MOVED_SIGN_IN]
        assert _complete(_new_files(home), _PARTS["sign-in"])
    else:
        assert _logged(capture) == [_failure("sign-in", "syncing the folder", "OSError")]
        assert _complete(old, _PARTS["sign-in"])


@skip_non_posix
@pytest.mark.parametrize(
    "name, failure",
    [
        ("token", _failure("sign-in", "copying the token file", "OSError")),
        ("db", _failure("cache", "copying the database", "OSError")),
    ],
    ids=["token", "db"],
)
def test_a_source_swapped_for_a_link_after_planning_is_not_followed(
    env, home, tmp_path, capture, name, failure
):
    """Refused at the open, so the file it points at is never read."""
    old = _plant(env)
    plan = _plan(env, home)
    planted = tmp_path / "planted"
    if name == "db":
        _make_db(planted)
    else:
        planted.write_text(_TOKEN)
    old[name].unlink()
    old[name].symlink_to(planted)

    migrate.apply(plan)

    assert old[name].is_symlink() and os.readlink(old[name]) == str(planted)
    assert not _new_files(home)[name].exists()
    assert failure in _logged(capture)


def test_a_database_that_vanishes_during_the_move_is_not_created(env, home, tripwire):
    old = _plant(env, ("db",))

    def vanish(index, name, args, kwargs):
        if name == "mkstemp" and kwargs["prefix"].startswith(".bosch_flow.db."):
            old["db"].unlink()

    tripwire.after = vanish
    _start(env, home)
    tripwire.after = None

    assert not old["db"].exists()
    assert not _new_files(home)["db"].exists()


@skip_non_posix
def test_a_source_swapped_for_a_pipe_after_planning_does_not_hang_the_start(env, home):
    old = _plant(env)
    plan = _plan(env, home)
    old["token"].unlink()
    os.mkfifo(old["token"])

    mover = threading.Thread(target=migrate.apply, args=(plan,), daemon=True)
    mover.start()
    mover.join(timeout=30)

    assert not mover.is_alive(), "the move hung on a pipe"
    assert not _new_files(home)["token"].exists()


def test_a_database_replaced_after_it_was_checked_is_not_moved(env, home, tmp_path, tripwire):
    """SQLite opens the path, not the checked descriptor; the inode ties the two."""
    old = _plant(env, ("db",))
    other = tmp_path / "other.db"
    _make_db(other)

    def swap(index, name, args, kwargs):
        if name == "mkstemp" and kwargs["prefix"].startswith(".bosch_flow.db."):
            os.replace(other, old["db"])

    tripwire.after = swap
    _start(env, home)
    tripwire.after = None

    assert old["db"].exists()
    assert not _new_files(home)["db"].exists()
    assert not (_new_files(home)["db"].parent / ".migrated").exists()


@skip_non_posix
def test_a_source_owned_by_someone_else_at_copy_time_is_not_moved(env, home, capture):
    _plant(env)
    plan = _plan(env, home)
    migrate.apply(plan._replace(uid=_UID + 1))
    assert _logged(capture) == [
        _failure("cache", "copying the database", "MoveAbandoned"),
        _failure("sign-in", "copying the client config", "MoveAbandoned"),
    ]
    assert not any(path.exists() for path in _new_files(home).values())


# --- Move: never overwrites, modes, durability, the database ---------------


@_ROUTES
def test_a_destination_that_appears_after_planning_is_never_overwritten(env, home, tripwire, route):
    old = _plant(env)
    plan = _plan(env, home)
    new = _new_files(home)
    new["token"].parent.mkdir(parents=True)
    new["token"].write_text("someone else's")
    if route == "copy":
        tripwire.errors["link"] = _LINK_UNSUPPORTED

    migrate.apply(plan)

    assert new["token"].read_text() == "someone else's"
    assert not old["token"].is_symlink() and old["token"].read_text() == _TOKEN
    assert _read("client", new["client"]) == _CLIENT
    assert _read("db", new["db"]) == [_ROW]


@_ROUTES
def test_a_destination_created_while_the_copy_is_made_is_never_overwritten(
    env, home, tripwire, route
):
    old = _plant(env)
    new = _new_files(home)

    def arrive(index, name, args, kwargs):
        if name == "mkstemp" and kwargs["prefix"].startswith(f".{new['token'].name}."):
            new["token"].write_text("someone else's")

    tripwire.after = arrive
    if route == "copy":
        tripwire.errors["link"] = _LINK_UNSUPPORTED
    _start(env, home)
    tripwire.after = None

    assert new["token"].read_text() == "someone else's"
    assert old["token"].read_text() == _TOKEN and not old["token"].is_symlink()
    assert _temporary_names(new["token"].parent) == []


def test_a_planner_that_misses_an_existing_destination_still_cannot_overwrite_it(
    env, home, monkeypatch
):
    """The existence checks stay blind through the move, so a check-then-rename is caught."""
    old = _plant(env)
    new = _new_files(home)
    new["token"].parent.mkdir(parents=True)
    new["token"].write_text("someone else's")
    real_exists, real_lexists, real_path_exists = os.path.exists, os.path.lexists, Path.exists

    def blind(real):
        return lambda path, *args, **kwargs: (
            False if Path(path) == new["token"] else real(path, *args, **kwargs)
        )

    with monkeypatch.context() as patched:
        patched.setattr(os.path, "exists", blind(real_exists))
        patched.setattr(os.path, "lexists", blind(real_lexists))
        patched.setattr(Path, "exists", blind(real_path_exists))
        plan = _plan(env, home)
        assert ("token", old["token"], new["token"]) in plan.parts[1].moves
        migrate.apply(plan)

    assert new["token"].read_text() == "someone else's"
    assert old["token"].read_text() == _TOKEN


@pytest.fixture
def open_umask():
    previous = os.umask(0o022)
    yield
    os.umask(previous)


@skip_non_posix
@_ROUTES
def test_moved_files_are_private_and_the_new_leaf_directories_too(
    env, home, tripwire, open_umask, route
):
    old = _plant(env)
    for path in old.values():
        os.chmod(path, 0o644)
    if route == "copy":
        tripwire.errors["link"] = _LINK_UNSUPPORTED

    _start(env, home)

    new = _new_files(home)
    assert {name: stat.S_IMODE(os.stat(path).st_mode) for name, path in new.items()} == {
        "db": 0o600,
        "client": 0o600,
        "token": 0o600,
    }
    assert stat.S_IMODE(os.stat(new["token"].parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(new["db"].parent).st_mode) == 0o700
    for folder in (new["token"].parent, new["db"].parent):
        assert stat.S_IMODE(os.stat(folder / ".migrated").st_mode) == 0o600


@skip_non_posix
def test_an_existing_destination_directory_keeps_its_mode(env, home, open_umask):
    _plant(env)
    existing = _new_files(home)["token"].parent
    existing.mkdir(parents=True)
    os.chmod(existing, 0o755)
    _start(env, home)
    assert stat.S_IMODE(os.stat(existing).st_mode) == 0o755
    assert _complete(_new_files(home))


@skip_non_posix
def test_each_copy_and_its_folder_are_synced_before_any_source_is_retired(env, home, tripwire):
    old = _plant(env, ("client", "token"))
    folder = _new_files(home)["token"].parent
    seen = []
    tripwire.after = lambda index, name, args, kwargs: seen.append((name, args))
    _start(env, home)
    tripwire.after = None

    names = [name for name, _ in seen]
    links = [i for i, name in enumerate(names) if name == "link"]
    temps = [i for i, name in enumerate(names) if name == "mkstemp"]
    for temp, link in zip(temps, links, strict=True):
        assert "fsync" in names[temp:link], "a copy was named before it was synced"
    folder_sync = next(
        i for i, (name, args) in enumerate(seen) if name == "open" and Path(args[0]) == folder
    )
    assert names[folder_sync + 1] == "fsync"
    sources = set(old.values())
    retired = next(
        i for i, (name, args) in enumerate(seen) if name == "replace" and Path(args[1]) in sources
    )
    assert links[-1] < folder_sync < retired


def test_a_copy_made_without_hard_links_is_synced_before_it_counts(env, home, tripwire):
    _plant(env, ("client", "token"))
    tripwire.errors["link"] = _LINK_UNSUPPORTED
    seen = []
    tripwire.after = lambda index, name, args, kwargs: seen.append(name)
    _start(env, home)
    tripwire.after = None

    copies = [i for i, name in enumerate(seen) if name == "copyfileobj"]
    assert len(copies) == 2
    assert all(seen[i + 1] == "fsync" for i in copies)


def test_a_copy_made_without_hard_links_gives_up_its_temporary_name_once_placed(
    env, home, tripwire
):
    """That name holds a second copy of the file, which protects nothing."""
    _plant(env, ("client", "token"))
    new = _new_files(home)
    tripwire.errors["link"] = _LINK_UNSUPPORTED
    beside = []

    def look(index, name, args, kwargs):
        if name == "mkstemp" and kwargs["prefix"].startswith(f".{new['token'].name}."):
            beside.append(_temporary_names(new["token"].parent))

    tripwire.after = look
    _start(env, home)
    tripwire.after = None

    assert len(beside) == 1
    assert [n.startswith(f".{new['token'].name}.") for n in beside[0]] == [True], beside
    assert _complete(new, _PARTS["sign-in"])


# Rewrites committed pages, with a cache too small to hold them, and dies with
# the transaction open. Appending rows instead leaves the committed pages as
# they were, and the file alone still reads as committed.
_CRASH = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA journal_mode=DELETE")
conn.execute("PRAGMA cache_size=1")
conn.execute("CREATE TABLE batteries (id INTEGER PRIMARY KEY, battery_id TEXT)")
conn.execute("BEGIN")
conn.executemany("INSERT INTO batteries (battery_id) VALUES (?)", [(sys.argv[2],)] * 2000)
conn.execute("COMMIT")
conn.execute("BEGIN")
conn.execute("UPDATE batteries SET battery_id = ?", ("uncommitted" * 40,))
os._exit(0)
"""
_COMMITTED = [_ROW] * 2000


def _crash_mid_transaction(path):
    subprocess.run([sys.executable, "-c", _CRASH, str(path), _ROW], check=True, timeout=120)
    journal = Path(f"{path}-journal")
    assert journal.is_file() and journal.stat().st_size > 0, "no hot journal was left"


def _rows_of_a_bare_copy(db_path, tmp_path):
    copy = tmp_path / "bare-copy.db"
    copy.write_bytes(db_path.read_bytes())
    try:
        return _read("db", copy)
    except sqlite3.Error:
        return "unreadable"


def test_a_database_left_mid_transaction_arrives_as_it_was_last_committed(env, home, tmp_path):
    old = _plant(env, ("client", "token"))
    _crash_mid_transaction(old["db"])
    assert _rows_of_a_bare_copy(old["db"], tmp_path) != _COMMITTED, (
        "a copy of the file alone already reads as committed, so this proves nothing"
    )

    _start(env, home)

    new = _new_files(home)["db"]
    assert _read("db", new) == _COMMITTED
    conn = sqlite3.connect(new)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


# --- At every step, one complete set per part -------------------------------


def _usable_set_at_every_step(tmp_path, tripwire, fail_at):
    """Run a start, failing call `fail_at` if given; report every step a part had no set."""
    case = tmp_path / f"case-{fail_at}"
    module_file = fake_env(case / "env")
    old = _plant(module_file)
    home = case / "home"
    home.mkdir()
    new = _new_files(home)
    broken = []

    def complete_everywhere():
        return all(_complete(old, n) or _complete(new, n) for n in _PARTS.values())

    def check(index, name, args, kwargs):
        if not complete_everywhere():
            broken.append((index, name))

    tripwire.calls.clear()
    tripwire.fail_at = fail_at
    tripwire.after = check
    try:
        _start(module_file, home)
    finally:
        tripwire.fail_at = None
        tripwire.after = None
    if not complete_everywhere():
        broken.append(("end", None))
    return broken, list(tripwire.calls), module_file, home


@_ROUTES
def test_there_is_a_complete_set_at_every_step_even_when_any_step_fails(
    tmp_path, tripwire, subtests, route
):
    if route == "copy":
        tripwire.errors["link"] = _LINK_UNSUPPORTED
    broken, calls, _, _ = _usable_set_at_every_step(tmp_path, tripwire, None)
    assert broken == []
    assert len(calls) > 10, calls

    for index, name in enumerate(calls):
        with subtests.test(step=index, call=name):
            broken, made, module_file, home = _usable_set_at_every_step(tmp_path, tripwire, index)
            assert len(made) > index, "the failure was never injected"
            assert broken == []
            _start(module_file, home)
            assert _complete(_new_files(home)), "the next start did not finish the move"


# --- What is logged ----------------------------------------------------------


@pytest.mark.parametrize(
    "names, expected",
    [
        (("db", "client", "token"), _MOVED_BOTH),
        (("client", "token"), _MOVED_SIGN_IN),
        (("client",), _MOVED_SIGN_IN),
        (("db",), _MOVED_CACHE),
    ],
    ids=["both", "sign-in", "client-config-alone", "cache"],
)
def test_the_success_line_names_only_what_moved(env, home, capture, names, expected):
    _plant(env, names)
    _start(env, home)
    assert _logged(capture) == [expected]


def test_a_failure_is_one_fixed_line_per_part_naming_the_step_and_the_error_type(
    env, home, tripwire, capture, tmp_path
):
    _plant(env)
    tripwire.errors["mkstemp"] = PermissionError(errno.EACCES, "denied", str(tmp_path))
    _start(env, home)
    assert _logged(capture) == [
        _failure("cache", "copying the database", "PermissionError"),
        _failure("sign-in", "copying the client config", "PermissionError"),
    ]


@skip_non_posix
@pytest.mark.parametrize(
    "error", [PermissionError(errno.EACCES, "denied"), ValueError("unexpected")], ids=repr
)
def test_a_source_that_cannot_be_retired_stays_whole_and_leaves_no_stray_link(
    env, home, tripwire, capture, error
):
    old = _plant(env, ("client", "token"))
    tripwire.errors["replace"] = error
    _start(env, home)
    kind = type(error).__name__
    assert _logged(capture) == [
        f"moved the client config, but could not take it out of the previous install's "
        f"location ({kind})",
        f"moved the token file, but could not take it out of the previous install's "
        f"location ({kind})",
        _MOVED_SIGN_IN,
    ]
    assert not old["token"].is_symlink() and old["token"].read_text() == _TOKEN
    assert {p.name for p in old["token"].parent.iterdir()} == {
        "bosch_config.json",
        "bosch_tokens.json",
    }
    assert _complete(_new_files(home), _PARTS["sign-in"])


_ANY_CAN_WRITE = "its folder can be written by any user"


@skip_non_posix
def test_a_refused_part_is_logged_and_left_alone_while_the_other_moves(env, home, capture):
    old = _plant(env)
    os.chmod(old["client"].parent, 0o777)
    before = _tree(old["client"].parent)
    _start(env, home)
    assert _logged(capture) == [
        *_refused_sign_in(old["client"].parent, _ANY_CAN_WRITE),
        _MOVED_CACHE,
    ]
    assert _tree(old["client"].parent) == before
    assert not (home / ".config").exists()
    assert _read("db", _new_files(home)["db"]) == [_ROW]


# --- The tripwire itself ------------------------------------------------------


def _token_only_plan(source, destination):
    move = ("token", source, destination)
    part = config.Part("sign-in", "move", (move,), destination.parent / ".migrated")
    return config.Plan((part,), _UID)


@pytest.mark.parametrize("parent", ["existing", "missing"])
def test_the_tripwire_stops_a_move_that_leaves_the_temp_dir(env, home, parent):
    old = _plant(env, ("token",))
    outside = Path(tempfile.mkdtemp(prefix="bosch-flow-mcp-outside-"))
    target = outside if parent == "existing" else outside / "made-by-the-move"
    try:
        with pytest.raises(pytest.fail.Exception, match="outside the test's temp dir"):
            migrate.apply(_token_only_plan(old["token"], target / "bosch_tokens.json"))
        assert list(outside.iterdir()) == []
    finally:
        os.rmdir(outside)

    inside = home / "inside" / "bosch_tokens.json"
    migrate.apply(_token_only_plan(old["token"], inside))
    assert inside.read_text() == _TOKEN


# --- The real start-up path, in a child --------------------------------------

_START_SERVER = """
import sys
from bosch_flow_mcp import cli
cli.mcp.run = lambda **kwargs: sys.stderr.write("SERVER STARTED\\n")
sys.argv = ["bosch-flow-mcp"]
cli.main()
"""

_USE_THE_MOVED_FILES = """
import urllib.request
from bosch_flow_mcp import auth, db
def no_network(*args, **kwargs):
    raise AssertionError("tried to reach the network")
urllib.request.urlopen = no_network
assert auth.refresh_token() == "fictional-access"
assert auth.token_is_euda()
conn = db.get_db()
print([row[0] for row in conn.execute("SELECT battery_id FROM batteries")])
"""

# What logging puts before each line: the time and the level.
_LOG_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} [A-Z]+ ")


def _stderr(result):
    return [_LOG_PREFIX.sub("", line) for line in result.stderr.splitlines()]


def _installed(tmp_path):
    site = install_copy(purelib(tmp_path / "env", "venv"))
    home = tmp_path / "home"
    home.mkdir()
    return site, home, site / "bosch_flow_mcp" / "config.py"


def test_after_the_first_start_the_server_signs_in_and_reads_the_cache(tmp_path):
    site, home, module_file = _installed(tmp_path)
    _plant(module_file)

    started = run_child(site, home, _START_SERVER)
    assert started.returncode == 0, started.stderr
    assert started.stdout == ""
    assert _stderr(started) == [f"bosch_flow_mcp.migrate: {_MOVED_BOTH}", "SERVER STARTED"]

    used = run_child(site, home, _USE_THE_MOVED_FILES)
    assert used.returncode == 0, used.stderr
    assert used.stdout.strip() == repr([_ROW])


@skip_as_root
@skip_non_posix
def test_a_failed_move_still_starts_the_server_and_says_why_without_a_path(tmp_path):
    site, home, module_file = _installed(tmp_path)
    old = _plant(module_file)
    os.chmod(old["client"], 0o000)
    try:
        started = run_child(site, home, _START_SERVER)
    finally:
        os.chmod(old["client"], 0o600)

    assert started.returncode == 0, started.stderr
    assert started.stdout == ""
    assert _stderr(started) == [
        "bosch_flow_mcp.migrate: "
        + _failure("sign-in", "copying the client config", "PermissionError"),
        f"bosch_flow_mcp.migrate: {_MOVED_CACHE}",
        "SERVER STARTED",
    ]
    assert _complete(old, _PARTS["sign-in"])
    assert str(tmp_path) not in started.stderr


def test_under_uvx_a_start_moves_the_files_from_the_previous_version_environment(tmp_path):
    cache = tmp_path / "uv-cache"
    (cache / "archive-v0").mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    site = install_copy(purelib(cache / "archive-v0" / "new-version", "venv"))
    old = _plant(fake_env(cache / "archive-v0" / "old-version", "venv"))
    home = tmp_path / "home"
    home.mkdir()

    started = run_child(site, home, _START_SERVER)
    assert started.returncode == 0, started.stderr
    assert started.stdout == ""
    assert _stderr(started) == [f"bosch_flow_mcp.migrate: {_MOVED_BOTH}", "SERVER STARTED"]
    assert _retired(old["db"], home)

    used = run_child(site, home, _USE_THE_MOVED_FILES)
    assert used.returncode == 0, used.stderr
    assert used.stdout.strip() == repr([_ROW])


@skip_non_posix
def test_a_start_leaves_files_anyone_could_have_planted(tmp_path):
    site, home, module_file = _installed(tmp_path)
    old = _plant(module_file)
    os.chmod(old["client"].parent, 0o777)
    started = run_child(site, home, _START_SERVER)
    assert started.returncode == 0, started.stderr
    lines = [*_refused_sign_in(old["client"].parent, _ANY_CAN_WRITE), _MOVED_CACHE]
    assert _stderr(started) == [f"bosch_flow_mcp.migrate: {line}" for line in lines] + [
        "SERVER STARTED"
    ]
    assert _complete(old, _PARTS["sign-in"])
    assert not (home / ".config").exists()


@skip_as_root
@skip_non_posix
def test_an_unusable_home_is_logged_and_the_server_starts_on_the_old_paths(tmp_path):
    site, home, module_file = _installed(tmp_path)
    old = _plant(module_file)
    os.chmod(home, 0o500)
    try:
        started = run_child(site, home, _START_SERVER)
    finally:
        os.chmod(home, 0o700)

    assert started.returncode == 0, started.stderr
    lines = _fell_back_lines(
        "~/.config/bosch-flow-mcp or ~/.local/share/bosch-flow-mcp",
        "BOSCH_FLOW_MCP_CONFIG_DIR and BOSCH_FLOW_MCP_DB_PATH",
        "those folders",
    )
    assert _stderr(started) == [f"bosch_flow_mcp.migrate: {line}" for line in lines] + [
        "SERVER STARTED"
    ]
    assert _complete(old)
