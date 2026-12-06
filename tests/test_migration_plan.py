"""Which files from a previous install are moved, from where, and when not at all.

Every tree here is fabricated under tmp_path and handed to the planner with its
roots explicit, so nothing depends on where this checkout lives.
"""

import base64
import contextlib
import json
import os
import sqlite3
import stat
import sys
import threading
from pathlib import Path

import pytest

from bosch_flow_mcp import config
from tests.layouts import fake_env as _env
from tests.layouts import purelib as _purelib

_POSIX = sys.platform != "win32"
# Everyone's primary group there is `staff`, so a group-writable source is refused.
_MACOS = sys.platform == "darwin"
_UID = os.getuid() if _POSIX else None
skip_non_posix = pytest.mark.skipif(not _POSIX, reason="POSIX ownership, modes and links")
skip_as_root = pytest.mark.skipif(_POSIX and os.geteuid() == 0, reason="root ignores modes")

_REL = {
    "db": Path("bosch_flow.db"),
    "client": Path("config") / "bosch_config.json",
    "token": Path("config") / "bosch_tokens.json",
}
_CACHE_TAG = "Signature: 8a477f597d28d172789f06886806bc55\n"


def _old(module_file):
    return Path(module_file).resolve().parent.parent.parent


def _plant(module_file, names=("db", "client", "token"), mtime=None, label="old"):
    root = _old(module_file)
    for name in names:
        path = root / _REL[name]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{label}-{name}")
        if mtime is not None:
            os.utime(path, (mtime, mtime))
    return root


def _new(home):
    data = home / ".local" / "share" / "bosch-flow-mcp"
    return {
        "db": data / "bosch_flow.db",
        "client": home / ".config" / "bosch-flow-mcp" / "bosch_config.json",
        "token": home / ".config" / "bosch-flow-mcp" / "bosch_tokens.json",
        "config_marker": home / ".config" / "bosch-flow-mcp" / ".migrated",
        "data_marker": data / ".migrated",
    }


def _plan(module_file, home, environ=None, uid=_UID):
    layout = config.resolve_layout(module_file, home, environ or {})
    return config.plan_migration(module_file, layout, uid)


def _parts(plan):
    """{part name: (status, reason)}, or {} for no plan."""
    return {} if plan is None else {p.name: (p.status, p.reason) for p in plan.parts}


def _moves(plan):
    return [move for part in plan.parts if part.status == "move" for move in part.moves]


def _labels(plan):
    """What each move carries, read from the source file's contents."""
    return [Path(source).read_text() for _, source, _ in _moves(plan)]


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


def _cache(tmp_path):
    cache = tmp_path / "uv-cache"
    (cache / "archive-v0").mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text(_CACHE_TAG)
    return cache


def _database(path, rows, attempts=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sync_log (v TEXT)")
    conn.execute("CREATE TABLE batteries (v TEXT)")
    conn.executemany("INSERT INTO batteries VALUES (?)", [(r,) for r in rows])
    conn.executemany("INSERT INTO sync_log VALUES (?)", [(a,) for a in attempts])
    conn.commit()
    conn.close()


# --- What a plan holds -----------------------------------------------------


@pytest.mark.parametrize("scheme", ["posix_venv", "nt_venv", "posix_user", "nt_user"])
def test_a_previous_install_in_the_same_environment_is_moved_whole(tmp_path, home, scheme):
    module_file = _env(tmp_path / "env", scheme)
    root = _plant(module_file)
    new = _new(home)

    plan = _plan(module_file, home)

    assert [(p.name, p.status, p.moves, p.marker) for p in plan.parts] == [
        ("cache", "move", (("db", root / _REL["db"], new["db"]),), new["data_marker"]),
        (
            "sign-in",
            "move",
            (
                ("client", root / _REL["client"], new["client"]),
                ("token", root / _REL["token"], new["token"]),
            ),
            new["config_marker"],
        ),
    ]
    assert plan.uid == _UID


def test_a_checkout_plans_nothing_whatever_files_exist(tmp_path, home):
    repo = tmp_path / "repo"
    (repo / "src" / "bosch_flow_mcp").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("")
    module_file = repo / "src" / "bosch_flow_mcp" / "config.py"
    _plant(module_file)
    assert _plan(module_file, home) is None


def test_the_planner_itself_moves_nothing_for_a_checkout(tmp_path, home):
    """Its own guard, not the layout's paths: these destinations differ from the old ones."""
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    new = _new(home)
    checkout = config.Layout(False, new["token"].parent, new["db"], True, True, False, False)
    installed = checkout._replace(installed=True)
    assert config.plan_migration(module_file, checkout, _UID) is None
    assert config.plan_migration(module_file, installed, _UID) is not None


def test_nothing_anywhere_plans_nothing(tmp_path, home):
    assert _plan(_env(tmp_path / "env"), home) is None


def _snapshot(root):
    """Every path under `root` with its kind, size and modification time."""
    found = {}
    for path in sorted(Path(root).rglob("*")):
        info = os.lstat(path)
        found[path] = (stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns)
    return found


def test_planning_changes_nothing(tmp_path, home):
    """Every start plans once without the lock, to learn which folders to lock."""
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    _database(_new(home)["db"], [])
    before = _snapshot(tmp_path)

    plan = _plan(module_file, home)

    assert [p.status for p in plan.parts] == ["move", "move"]
    assert _snapshot(tmp_path) == before


@skip_as_root
@skip_non_posix
def test_a_path_that_fell_back_to_the_old_location_is_not_moved(tmp_path, home):
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    os.chmod(home, 0o500)
    try:
        assert _plan(module_file, home) is None
    finally:
        os.chmod(home, 0o700)


# --- Variables -------------------------------------------------------------


@pytest.mark.parametrize("value", ["", "set"], ids=["empty", "a-path"])
@pytest.mark.parametrize(
    "variable, kept",
    [("BOSCH_FLOW_MCP_CONFIG_DIR", ["cache"]), ("BOSCH_FLOW_MCP_DB_PATH", ["sign-in"])],
    ids=["config-dir-set", "db-path-set"],
)
def test_a_path_set_by_a_variable_is_never_a_source_or_a_destination(
    tmp_path, home, variable, kept, value
):
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    chosen = tmp_path / "chosen"
    chosen.mkdir()

    plan = _plan(module_file, home, {variable: str(chosen) if value else ""})

    root = _old(module_file)
    assert [p.name for p in plan.parts] == kept
    assert all(source.is_relative_to(root) for _, source, _ in _moves(plan))
    assert all(dst.is_relative_to(home) for _, _, dst in _moves(plan))
    assert all(p.marker.is_relative_to(home) for p in plan.parts)


def test_with_both_variables_set_nothing_is_planned(tmp_path, home):
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    environ = {"BOSCH_FLOW_MCP_CONFIG_DIR": "a", "BOSCH_FLOW_MCP_DB_PATH": "b"}
    assert _plan(module_file, home, environ) is None


# --- Markers ---------------------------------------------------------------


def test_after_the_marker_nothing_is_moved_again(tmp_path, home):
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    new = _new(home)
    for marker in (new["config_marker"], new["data_marker"]):
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("")
    assert _plan(module_file, home) is None


def test_each_marker_covers_only_its_own_directory(tmp_path, home):
    module_file = _env(tmp_path / "env")
    _plant(module_file, ("db", "client"))
    new = _new(home)
    new["config_marker"].parent.mkdir(parents=True)
    new["config_marker"].write_text("")
    assert _parts(_plan(module_file, home)) == {"cache": ("move", None)}


def test_an_existing_token_at_the_destination_means_the_sign_in_was_considered(tmp_path, home):
    module_file = _env(tmp_path / "env")
    root = _plant(module_file)
    new = _new(home)
    _signed_in(new["token"], "a-fictional-account")
    _signed_in(root / _REL["token"], "a-fictional-account")
    assert _parts(_plan(module_file, home)) == {"cache": ("move", None), "sign-in": ("done", None)}


def test_a_destination_token_with_nothing_to_move_still_earns_the_marker(tmp_path, home):
    module_file = _env(tmp_path / "env")
    new = _new(home)
    new["token"].parent.mkdir(parents=True)
    new["token"].write_text("current")

    plan = _plan(module_file, home)

    assert [(p.name, p.status, p.marker) for p in plan.parts] == [
        ("sign-in", "done", new["config_marker"])
    ]


def test_a_file_already_at_its_destination_is_left_out(tmp_path, home):
    module_file = _env(tmp_path / "env")
    root = _plant(module_file)
    new = _new(home)
    new["client"].parent.mkdir(parents=True)
    new["client"].write_text("current")

    assert _moves(_plan(module_file, home)) == [
        ("db", root / _REL["db"], new["db"]),
        ("token", root / _REL["token"], new["token"]),
    ]


def test_a_client_config_alone_moves_as_the_sign_in(tmp_path, home):
    """The client config is optional, and someone can write one before signing in."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("client",))
    new = _new(home)

    plan = _plan(module_file, home)

    assert [(p.name, p.status, p.moves) for p in plan.parts] == [
        ("sign-in", "move", (("client", root / _REL["client"], new["client"]),))
    ]


# --- A cache already at the destination -------------------------------------


@pytest.mark.parametrize(
    "destination", ["holds-nothing", "holds-data", "not-a-database", "wal-mode"]
)
def test_a_cache_at_the_destination_is_planned_for_the_merge_whatever_it_holds(
    tmp_path, home, destination
):
    """The planner never opens it: the mover merges into it, or reports one it cannot read."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("db",))
    target = _new(home)["db"]
    if destination == "not-a-database":
        target.parent.mkdir(parents=True)
        target.write_bytes(b"this is not a database")
    else:
        _database(target, [] if destination == "holds-nothing" else ["a fictional row"])
    if destination == "wal-mode":
        conn = sqlite3.connect(target)
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        conn.close()
    before = sorted(p.name for p in target.parent.iterdir())

    plan = _plan(module_file, home)

    assert [(p.name, p.status, p.moves) for p in plan.parts] == [
        ("cache", "move", (("db", root / _REL["db"], target),))
    ]
    assert sorted(p.name for p in target.parent.iterdir()) == before


@skip_non_posix
@pytest.mark.parametrize("through_a_link", [False, True], ids=["pipe", "link-to-a-pipe"])
def test_a_pipe_at_the_cache_path_is_never_opened_by_the_planner(tmp_path, home, through_a_link):
    """SQLite would wait on it for a writer, so the planner would hang the start."""
    module_file = _env(tmp_path / "env")
    _plant(module_file, ("db",))
    destination = _new(home)["db"]
    destination.parent.mkdir(parents=True)
    pipe = tmp_path / "a-pipe" if through_a_link else destination
    os.mkfifo(pipe)
    if through_a_link:
        destination.symlink_to(pipe)
    plans = []
    planner = threading.Thread(target=lambda: plans.append(_plan(module_file, home)), daemon=True)
    try:
        planner.start()
        planner.join(timeout=30)
    finally:
        with contextlib.suppress(OSError):
            os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))

    assert not planner.is_alive(), "the planner hung on a pipe at the cache path"
    assert _parts(plans[0]) == {"cache": ("move", None)}


def test_a_cache_at_the_destination_with_nothing_to_move_earns_the_marker(tmp_path, home):
    module_file = _env(tmp_path / "env")
    _database(_new(home)["db"], ["a fictional row"])
    assert _parts(_plan(module_file, home)) == {"cache": ("done", None)}


def test_a_cache_created_while_planning_is_never_planned_as_done(tmp_path, home, monkeypatch):
    """A sync's `get_db` can create the cache while the planner looks around.

    Planned as done, the old cache would be marked as dealt with and never
    moved. A planner that finds an old cache need not look at the new one, so
    the cache is created at the planner's first look at anything.
    """
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("db",))
    destination = _new(home)["db"]
    real_exists = os.path.exists
    looks = []

    def exists(path):
        looks.append(path)
        if len(looks) == 1:
            _database(destination, [])
        return real_exists(path)

    with monkeypatch.context() as patched:
        patched.setattr(os.path, "exists", exists)
        plan = _plan(module_file, home)

    assert looks, "the planner looked at nothing, so this proves nothing"
    assert [(p.status, p.moves) for p in plan.parts] == [
        ("move", (("db", root / _REL["db"], destination),))
    ]


def _record(home, kept):
    marker = _new(home)["data_marker"]
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"kept": [[str(p), list(s)] for p, s in kept.items()]}))


@pytest.mark.parametrize(
    "case, status, settled",
    [
        ("unchanged", "move", True),
        ("changed", "move", False),
        ("gone", "done", False),
        ("now-the-retire-link", "done", False),
    ],
)
def test_a_cache_an_earlier_start_kept_is_retired_or_merged_again_by_its_stamp(
    tmp_path, home, case, status, settled
):
    """Where the old cache is always kept, as on Windows, an unchanged one has nothing to do."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("db",))
    old = root / _REL["db"]
    _record(home, {old: config.db_stamp(old)})
    if case == "changed":
        old.write_text("a later write to the old cache")
    elif case == "gone":
        old.unlink()
    elif case == "now-the-retire-link":
        if not _POSIX:
            pytest.skip("symlinks need privileges on Windows")
        _database(_new(home)["db"], [])
        old.unlink()
        old.symlink_to(_new(home)["db"])

    plan = _plan(module_file, home)

    if settled and not config._LINKS_OLD_CACHE:
        assert plan is None
        return
    (part,) = plan.parts

    assert part.status == status
    assert part.moves == ((("db", old, _new(home)["db"]),) if status == "move" else ())
    assert part.settled == (((old, config.db_stamp(old)),) if settled else ())


def test_only_the_kept_caches_are_looked_at_once_the_cache_is_marked(tmp_path, home):
    """A cache found anywhere else after the first start is not moved."""
    module_file = _env(tmp_path / "env")
    _plant(module_file, ("db",))
    _record(home, {})
    assert _plan(module_file, home) is None


@skip_non_posix
def test_a_kept_cache_that_became_a_link_elsewhere_is_refused(tmp_path, home):
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("db",))
    old = root / _REL["db"]
    _record(home, {old: config.db_stamp(old)})
    old.unlink()
    old.symlink_to(tmp_path / "elsewhere.db")

    assert _parts(_plan(module_file, home)) == {"cache": ("refused", "a file there is a symlink")}


@pytest.mark.parametrize("contents", ["not json", '{"kept": 3}', "[]"])
def test_a_cache_marker_that_cannot_be_read_plans_the_cache_afresh(tmp_path, home, contents):
    """A merge adds nothing twice, so planning afresh loses nothing."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("db",))
    marker = _new(home)["data_marker"]
    marker.parent.mkdir(parents=True)
    marker.write_text(contents)

    assert _moves(_plan(module_file, home)) == [("db", root / _REL["db"], _new(home)["db"])]


def test_a_part_left_where_it_is_records_where_its_old_files_are(tmp_path, home):
    """The start's line is the only report, so it has to say where they are."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file)
    for name in ("db", "token"):
        (root / _REL[name]).unlink()
        (root / _REL[name]).mkdir()

    plan = _plan(module_file, home)

    assert {p.name: (p.status, p.left) for p in plan.parts} == {
        "cache": ("refused", root / _REL["db"]),
        "sign-in": ("refused", root / "config"),
    }


# --- Whose cache it is ---------------------------------------------------------


def _jwt(subject):
    """A token shaped as Bosch's are: a JWT whose payload names the account."""
    payload = base64.urlsafe_b64encode(json.dumps({"sub": subject}).encode()).rstrip(b"=")
    return f"e30.{payload.decode()}.c2ln"


def _signed_in(path, subject):
    path.parent.mkdir(parents=True, exist_ok=True)
    token = {"access_token": _jwt(subject), "refresh_token": _jwt(subject), "expiry": 0}
    path.write_text(json.dumps(token))


@pytest.mark.parametrize(
    "beside, live, status",
    [
        ("same-account", "at-the-new-location", "move"),
        ("another-account", "at-the-new-location", "aside"),
        ("not-a-jwt", "at-the-new-location", "aside"),
        ("none", "at-the-new-location", "move"),
        ("another-account", "none", "aside"),
        ("none", "none", "move"),
    ],
)
def test_an_old_cache_is_merged_only_for_the_account_signed_in(
    tmp_path, home, beside, live, status
):
    """Matched by the token beside it, against the one at the new location.

    With no account signed in to match, a cache with a token beside it is set aside.
    """
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("db",))
    config_marker = _new(home)["config_marker"]
    config_marker.parent.mkdir(parents=True)
    config_marker.write_text("")
    if live != "none":
        _signed_in(_new(home)["token"], "a-fictional-account")
    if beside == "not-a-jwt":
        (root / _REL["token"]).parent.mkdir(parents=True)
        (root / _REL["token"]).write_text('{"access_token": "opaque", "refresh_token": "opaque"}')
    elif beside != "none":
        account = "a-fictional-account" if beside == "same-account" else "another-account"
        _signed_in(root / _REL["token"], account)

    (part,) = _plan(module_file, home).parts

    assert (part.name, part.status) == ("cache", status)
    assert part.moves == (("db", root / _REL["db"], _new(home)["db"]),)
    assert part.reason == (config.ANOTHER_ACCOUNT if status == "aside" else None)


def test_the_token_this_start_moves_is_the_account_matched(tmp_path, home):
    """A cache and a token in the same old environment go together."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("db",))
    _signed_in(root / _REL["token"], "a-fictional-account")

    assert _parts(_plan(module_file, home)) == {"cache": ("move", None), "sign-in": ("move", None)}


@skip_non_posix
def test_the_link_a_move_left_for_the_token_matches_the_account(tmp_path, home):
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("db",))
    _signed_in(_new(home)["token"], "a-fictional-account")
    (root / "config").mkdir()
    (root / _REL["token"]).symlink_to(_new(home)["token"])

    assert _parts(_plan(module_file, home)) == {"cache": ("move", None), "sign-in": ("done", None)}


@pytest.mark.parametrize(
    "contents",
    [
        "not json",
        '{"access_token": 3}',
        '{"access_token": "a.b"}',
        '{"access_token": "a.!!!.c"}',
        '{"access_token": "a.bm90IGpzb24.c"}',
        '{"access_token": "a.WzFd.c"}',
        '{"access_token": "a.eyJzdWIiOiAzfQ.c"}',
    ],
)
def test_a_token_that_names_no_account_matches_none(tmp_path, contents):
    path = tmp_path / "bosch_tokens.json"
    path.write_text(contents)
    assert config.token_subject(path) is None


def test_the_refresh_token_names_the_account_when_the_access_token_does_not(tmp_path):
    path = tmp_path / "bosch_tokens.json"
    path.write_text(json.dumps({"access_token": "opaque", "refresh_token": _jwt("an-account")}))
    assert config.token_subject(path) == "an-account"


# --- The move's own leftover link --------------------------------------------


@skip_non_posix
@pytest.mark.parametrize(
    "points_at, refused", [("destination", False), ("elsewhere", True)], ids=str
)
def test_the_link_a_move_left_behind_is_not_a_planted_file(tmp_path, home, points_at, refused):
    """Deleting the destination later must not make every start refuse the link."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("client", "token"))
    new = _new(home)
    for name in ("client", "token"):
        target = new[name] if points_at == "destination" else tmp_path / f"elsewhere-{name}"
        (root / _REL[name]).unlink()
        (root / _REL[name]).symlink_to(target)

    plan = _plan(module_file, home)

    if refused:
        assert _parts(plan) == {"sign-in": ("refused", "a file there is a symlink")}
    else:
        assert plan is None


# --- Which source: own environment, then uv cache siblings ----------------


@pytest.mark.parametrize(
    "case, expected",
    [("in-a-bucket", True), ("no-cachedir-tag", False), ("not-a-bucket", False)],
)
def test_a_uv_cache_environment_is_recognised(tmp_path, case, expected):
    cache = tmp_path / "cache"
    bucket = cache / ("archive-v0" if case != "not-a-bucket" else "environments-v2")
    bucket.mkdir(parents=True)
    if case != "no-cachedir-tag":
        (cache / "CACHEDIR.TAG").write_text(_CACHE_TAG)
    module_file = _purelib(bucket / "env-id", "posix_venv") / "bosch_flow_mcp" / "config.py"
    assert (config._uv_cache(module_file) is not None) is expected


def test_the_own_environment_beats_a_sibling_with_newer_files(tmp_path, home):
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    _plant(module_file, mtime=1_000, label="own")
    _plant(_env(cache / "archive-v0" / "sibling"), mtime=2_000, label="sibling")

    assert _labels(_plan(module_file, home)) == ["own-db", "own-client", "own-token"]


@pytest.mark.parametrize(
    "case, found",
    [
        ("in-a-cache-bucket", True),
        ("bucket-without-cachedir-tag", False),
        ("not-in-a-bucket", False),
        ("sibling-without-our-dist-info", False),
        ("sibling-with-another-package-dist-info", False),
    ],
)
def test_siblings_are_searched_only_inside_a_uv_cache_and_only_for_this_package(
    tmp_path, home, case, found
):
    cache = _cache(tmp_path)
    if case == "bucket-without-cachedir-tag":
        (cache / "CACHEDIR.TAG").unlink()
    bucket = cache / "archive-v0" if case != "not-in-a-bucket" else cache / "envs"
    module_file = _env(bucket / "running")
    dist = {
        "sibling-without-our-dist-info": None,
        "sibling-with-another-package-dist-info": "withings_mcp-0.11.0.dist-info",
    }.get(case, "bosch_flow_mcp-0.9.0.dist-info")
    _plant(_env(bucket / "sibling", dist=dist), label="sibling")

    plan = _plan(module_file, home)

    if found:
        assert _labels(plan) == ["sibling-db", "sibling-client", "sibling-token"]
    else:
        assert plan is None


def _python312_env(root):
    site = root / "lib" / "python3.12" / "site-packages"
    (site / "bosch_flow_mcp").mkdir(parents=True)
    (site / "bosch_flow_mcp-0.9.0.dist-info").mkdir()
    return site / "bosch_flow_mcp" / "config.py"


@pytest.mark.parametrize("where", ["other-python-minor", "other-bucket"])
def test_a_sibling_is_found_on_another_python_and_in_another_bucket(tmp_path, home, where):
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    if where == "other-python-minor":
        sibling = _python312_env(cache / "archive-v0" / "sibling")
    else:
        sibling = _env(cache / "archive-v1" / "sibling")
    _plant(sibling, label="sibling")

    assert _labels(_plan(module_file, home)) == ["sibling-db", "sibling-client", "sibling-token"]


@skip_non_posix
def test_under_uv_symlink_link_mode_siblings_are_found_from_the_unresolved_path(tmp_path, home):
    cache = _cache(tmp_path)
    wheel = cache / "archive-v0" / "wheel-id" / "bosch_flow_mcp"
    wheel.mkdir(parents=True)
    (wheel / "config.py").write_text("")
    site = cache / "archive-v0" / "running" / "lib" / "python3.13" / "site-packages"
    site.mkdir(parents=True)
    (site / "bosch_flow_mcp").symlink_to(wheel, target_is_directory=True)
    module_file = site / "bosch_flow_mcp" / "config.py"
    _plant(_env(cache / "archive-v0" / "sibling"), label="sibling")

    assert _labels(_plan(module_file, home)) == ["sibling-db", "sibling-client", "sibling-token"]


@pytest.mark.parametrize("scheme", ["posix_venv", "nt_venv"])
def test_the_newest_token_picks_the_sign_in_and_its_cache_is_placed_first(tmp_path, home, scheme):
    """Every sibling's cache is moved; the one beside the token moved comes first."""
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running", scheme)
    roots = {
        "a": _plant(_env(cache / "archive-v0" / "a", scheme), mtime=1_000, label="a"),
        "b": _plant(_env(cache / "archive-v0" / "b", scheme), ("db",), mtime=2_000, label="b"),
    }
    _plant(_env(cache / "archive-v0" / "c", scheme), ("client", "db"), mtime=3_000, label="c")
    for name, mtime in (("a", 1_000), ("b", 2_000)):
        _signed_in(roots[name] / _REL["token"], "a-fictional-account")
        os.utime(roots[name] / _REL["token"], (mtime, mtime))

    plan = _plan(module_file, home)

    envs = [source.relative_to(cache / "archive-v0").parts[0] for _, source, _ in _moves(plan)]
    assert envs == ["b", "a", "c", "b"]
    assert [kind for kind, _, _ in _moves(plan)] == ["db", "db", "db", "token"]


@pytest.mark.parametrize(
    "names, expected",
    [(("client", "db"), ["a-db", "b-db", "b-client"]), (("db",), ["a-db", "b-db"])],
    ids=["no-token-anywhere", "no-token-or-client-anywhere"],
)
def test_without_tokens_the_newest_client_file_picks_the_sign_in_and_every_cache_moves(
    tmp_path, home, names, expected
):
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    _plant(_env(cache / "archive-v0" / "a"), names, mtime=1_000, label="a")
    _plant(_env(cache / "archive-v0" / "b"), names, mtime=2_000, label="b")

    assert _labels(_plan(module_file, home)) == expected


@pytest.mark.parametrize("sign_in", ["open", "dealt-with"])
def test_a_sibling_with_only_a_newer_token_does_not_hide_anothers_cache(tmp_path, home, sign_in):
    """The cache is looked for in every sibling, not in the one the sign-in comes from."""
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    _plant(_env(cache / "archive-v0" / "a"), ("token",), mtime=2_000, label="a")
    _plant(_env(cache / "archive-v0" / "b"), ("db",), mtime=1_000, label="b")
    if sign_in == "dealt-with":
        marker = _new(home)["config_marker"]
        marker.parent.mkdir(parents=True)
        marker.write_text("")

    expected = ["b-db", "a-token"] if sign_in == "open" else ["b-db"]
    assert _labels(_plan(module_file, home)) == expected


def test_the_own_environment_and_every_sibling_holding_a_cache_each_get_a_part(tmp_path, home):
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    _plant(module_file, ("db",), label="own")
    _plant(_env(cache / "archive-v0" / "b"), ("db",), label="b")
    _plant(_env(cache / "archive-v0" / "a"), ("db",), label="a")
    _plant(_env(cache / "archive-v0" / "no-cache"), ("client",), label="none")

    plan = _plan(module_file, home)

    assert [(p.name, p.status) for p in plan.parts] == [("cache", "move")] * 3 + [
        ("sign-in", "move")
    ]
    assert _labels(plan) == ["own-db", "a-db", "b-db", "none-client"]


def test_each_old_cache_is_refused_or_set_aside_on_its_own(tmp_path, home):
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    _signed_in(_new(home)["token"], "a-fictional-account")
    planted = _plant(_env(cache / "archive-v0" / "a"), ("db",), label="a")
    (planted / _REL["db"]).unlink()
    (planted / _REL["db"]).mkdir()
    other = _plant(_env(cache / "archive-v0" / "b"), ("db",), label="b")
    _signed_in(other / _REL["token"], "another-account")
    _plant(_env(cache / "archive-v0" / "c"), ("db",), label="c")

    plan = _plan(module_file, home)

    assert [(p.status, p.left) for p in plan.parts if p.name == "cache"] == [
        ("refused", planted / _REL["db"]),
        ("aside", other / _REL["db"]),
        ("move", None),
    ]


def test_a_tie_is_broken_by_the_path(tmp_path, home):
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    for name in ("a", "b"):
        _plant(_env(cache / "archive-v0" / name), mtime=1_000, label=name)

    assert _labels(_plan(module_file, home))[0] == "b-db"


# --- Sources that are not moved --------------------------------------------


@skip_non_posix
@pytest.mark.parametrize(
    "case, parts",
    [
        ("regular", {"cache": ("move", None), "sign-in": ("move", None)}),
        (
            "token-is-a-symlink",
            {"cache": ("move", None), "sign-in": ("refused", "a file there is a symlink")},
        ),
        (
            "database-is-a-symlink",
            {"cache": ("refused", "a file there is a symlink"), "sign-in": ("move", None)},
        ),
        (
            "token-is-a-directory",
            {"cache": ("move", None), "sign-in": ("refused", "a file there is not a regular file")},
        ),
        (
            "owned-by-another-user",
            {
                "cache": ("refused", "a file there belongs to another user"),
                "sign-in": ("refused", "a file there belongs to another user"),
            },
        ),
        (
            "folder-owned-by-another-user",
            {"cache": ("move", None), "sign-in": ("refused", "its folder belongs to another user")},
        ),
        (
            "folder-writable-by-anyone",
            {
                "cache": ("move", None),
                "sign-in": ("refused", "its folder can be written by any user"),
            },
        ),
        (
            "folder-writable-by-the-group",
            {
                "cache": ("move", None),
                "sign-in": (
                    ("refused", "its folder can be written by others in its group")
                    if _MACOS
                    else ("move", None)
                ),
            },
        ),
        (
            "token-writable-by-anyone",
            {
                "cache": ("move", None),
                "sign-in": ("refused", "a file there can be written by any user"),
            },
        ),
        (
            "folder-writable-by-the-group-on-macos",
            {
                "cache": ("move", None),
                "sign-in": ("refused", "its folder can be written by others in its group"),
            },
        ),
        (
            "token-writable-by-the-group",
            {
                "cache": ("move", None),
                "sign-in": (
                    ("refused", "a file there can be written by others in its group")
                    if _MACOS
                    else ("move", None)
                ),
            },
        ),
        (
            "token-writable-by-the-group-on-macos",
            {
                "cache": ("move", None),
                "sign-in": ("refused", "a file there can be written by others in its group"),
            },
        ),
    ],
)
def test_a_source_that_could_be_planted_is_not_moved_and_only_its_part_stops(
    tmp_path, home, monkeypatch, case, parts
):
    module_file = _env(tmp_path / "env")
    root = _plant(module_file)
    uid = _UID
    if case == "token-is-a-directory":
        (root / _REL["token"]).unlink()
        (root / _REL["token"]).mkdir()
    elif case == "token-is-a-symlink":
        (tmp_path / "elsewhere").write_text("planted")
        (root / _REL["token"]).unlink()
        (root / _REL["token"]).symlink_to(tmp_path / "elsewhere")
    elif case == "database-is-a-symlink":
        (tmp_path / "elsewhere.db").write_text("planted")
        (root / _REL["db"]).unlink()
        (root / _REL["db"]).symlink_to(tmp_path / "elsewhere.db")
    elif case == "owned-by-another-user":
        uid = _UID + 1
    elif case == "folder-owned-by-another-user":
        monkeypatch.setattr(config, "os", _ForeignFolder(config.os, root / "config"))
    elif case == "folder-writable-by-anyone":
        os.chmod(root / "config", 0o777)
    elif case == "folder-writable-by-the-group":
        os.chmod(root / "config", 0o775)
    elif case == "token-writable-by-anyone":
        os.chmod(root / _REL["token"], 0o666)
    elif case == "folder-writable-by-the-group-on-macos":
        # Everyone's primary group there is `staff`.
        monkeypatch.setattr(config, "_GROUP_IS_SHARED", True)
        os.chmod(root / "config", 0o775)
    elif case == "token-writable-by-the-group":
        os.chmod(root / _REL["token"], 0o660)
    elif case == "token-writable-by-the-group-on-macos":
        monkeypatch.setattr(config, "_GROUP_IS_SHARED", True)
        os.chmod(root / _REL["token"], 0o660)

    plan = _plan(module_file, home, uid=uid)

    assert _parts(plan) == parts
    assert all(p.moves == () for p in plan.parts if p.status == "refused")


@pytest.mark.parametrize(
    "case, sign_in",
    [
        ("token-is-a-directory", ("refused", "a file there is not a regular file")),
        ("token-and-folder-writable-by-anyone", ("move", None)),
    ],
)
def test_where_files_have_no_owners_only_the_kind_of_file_is_checked(tmp_path, home, case, sign_in):
    """As on Windows, where the plan's owner is None. Runs on every platform."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file)
    token = root / _REL["token"]
    if case == "token-is-a-directory":
        token.unlink()
        token.mkdir()
    else:
        os.chmod(token, 0o666)
        os.chmod(root / "config", 0o777)

    plan = _plan(module_file, home, uid=None)

    assert _parts(plan) == {"cache": ("move", None), "sign-in": sign_in}


class _ForeignFolder:
    """`os` as the planner sees it, but with one folder owned by somebody else.

    Building that for real needs root.
    """

    def __init__(self, real, folder):
        self._real = real
        self._folder = Path(folder)

    def __getattr__(self, name):
        return getattr(self._real, name)

    def stat(self, path, *args, **kwargs):
        result = self._real.stat(path, *args, **kwargs)
        if Path(path) != self._folder:
            return result
        values = list(result)
        values[stat.ST_UID] = result.st_uid + 1
        return os.stat_result(values)
