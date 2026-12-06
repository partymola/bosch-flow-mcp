"""What the suite's own isolation guarantees.

No input to the server exercises this: it is a claim about `conftest.py`, and
every other test still passes if its fixtures are deleted. A test that reaches
the real home directory, the network, or a module path left pointing at the
checkout passes on a machine with no credentials, which is what CI is.
"""

import importlib
import json
import os
import pkgutil
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

import pytest

import bosch_flow_mcp
from bosch_flow_mcp import api, auth, config, db, migrate
from tests import isolation

_REPO = Path(__file__).resolve().parents[1]

# A port nothing listens on, so a dropped refusal fails these with no egress.
NOTHING_LISTENS = "http://127.0.0.1:1"


def test_the_suite_cannot_reach_the_network():
    with pytest.raises(pytest.fail.Exception, match="reached the network"):
        urllib.request.urlopen(NOTHING_LISTENS)


def test_the_refusal_crosses_the_catch_all_around_a_refresh(tmp_path, monkeypatch):
    """`refresh_token` ends in `except Exception`, which reports an
    `AssertionError` as an ordinary network failure. `Failed` derives from
    `BaseException`."""
    tokens = tmp_path / "bosch_tokens.json"
    tokens.write_text(json.dumps({"access_token": "a", "refresh_token": "r", "expiry": 0}))
    monkeypatch.setattr(auth, "BOSCH_TOKENS_PATH", tokens)
    monkeypatch.setattr(auth, "BOSCH_TOKEN_URL", NOTHING_LISTENS)
    with pytest.raises(pytest.fail.Exception, match="reached the network"):
        auth.refresh_token()


def test_a_data_request_is_refused_too(monkeypatch):
    monkeypatch.setattr(api, "refresh_token", lambda: "fictional")
    with pytest.raises(pytest.fail.Exception, match="reached the network"):
        api.get("/v1/bike-profile", base=NOTHING_LISTENS)


def test_no_fake_token_is_left_behind_by_another_module():
    """Run alone this proves little, so the suite's order is what it relies on:
    `tests/test_api.py` runs first and replaces this name for its own tests."""
    assert api.refresh_token is auth.refresh_token


def test_the_config_turns_an_unhandled_thread_exception_into_an_error(request):
    """A thread keeps `Failed` to itself, and pytest reports that only as a
    warning, so the refusal needs this filter to fail anything. This reads the
    setting; it does not drive a thread."""
    filters = request.config.getini("filterwarnings")
    assert "error::pytest.PytestUnhandledThreadExceptionWarning" in filters


# --- The paths ------------------------------------------------------------


def _module_paths():
    """Every public module-level Path in the package, as (name, path)."""
    found = []
    for info in pkgutil.walk_packages(bosch_flow_mcp.__path__, "bosch_flow_mcp."):
        module = importlib.import_module(info.name)
        for attr, value in vars(module).items():
            if isinstance(value, Path) and not attr.startswith("_"):
                found.append((f"{info.name}.{attr}", value))
    return found


def test_the_package_under_test_is_this_checkout():
    assert isolation.checkout_problem(bosch_flow_mcp.__file__, _REPO) is None


def test_an_installed_package_or_another_tree_is_refused(tmp_path):
    installed = tmp_path / "lib" / "python3.13" / "site-packages" / "bosch_flow_mcp" / "__init__.py"
    other = tmp_path / "elsewhere" / "src" / "bosch_flow_mcp" / "__init__.py"
    ours = _REPO / "src" / "bosch_flow_mcp" / "__init__.py"
    assert "installed" in isolation.checkout_problem(installed, _REPO)
    assert "not this checkout" in isolation.checkout_problem(other, _REPO)
    assert isolation.checkout_problem(ours, _REPO) is None


def test_a_suite_importing_an_installed_copy_stops_before_any_test(tmp_path):
    """Installed, the package's own default paths would be the ones under test."""
    site = tmp_path / "lib" / "python3.13" / "site-packages"
    site.mkdir(parents=True)
    shutil.copytree(
        Path(bosch_flow_mcp.__file__).parent,
        site / "bosch_flow_mcp",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    run = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-q",
            f"{__file__}::test_the_suite_cannot_reach_the_network",
        ],
        cwd=_REPO,
        env={**os.environ, "PYTHONPATH": str(site)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode != 0
    assert "refusing to run: the package under test is installed" in run.stdout + run.stderr
    assert "passed" not in run.stdout


def test_each_test_has_credential_files_of_its_own(tmp_path):
    """Over and above the sandbox: a token one test writes never reaches another."""
    assert auth.BOSCH_TOKENS_PATH.parent == tmp_path
    assert auth.BOSCH_CONFIG_PATH.parent == tmp_path


def test_the_home_directory_is_the_sandbox():
    assert Path.home().resolve().is_relative_to(isolation.SANDBOX)


def test_every_path_the_package_holds_is_in_the_sandbox(tmp_path_factory):
    """In the sandbox, or in pytest's temp dir where a fixture points a test's own."""
    paths = _module_paths()
    assert paths, "found no module-level paths, so this check sees nothing"
    outside = isolation.paths_outside(paths, isolation.SANDBOX)
    assert isolation.paths_outside(outside, tmp_path_factory.getbasetemp()) == []


def test_a_path_into_the_checkout_is_reported():
    planted = [("planted", _REPO / "bosch_flow.db"), ("fine", isolation.SANDBOX / "bosch_flow.db")]
    assert isolation.paths_outside(planted, isolation.SANDBOX) == [planted[0]]


def test_a_database_opened_without_a_path_is_the_tests_own(tmp_path):
    """Opened, not read from a setting: what counts is where `get_db()` writes."""
    assert db.DB_PATH.parent == tmp_path
    db.get_db().close()
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".db"] == [db.DB_PATH.name]


def test_the_database_stays_the_tests_own_when_the_shell_names_another(tmp_path):
    """A developer's shell can name the real database, and isolation that only
    filled in a missing value would leave every test using it."""
    real = tmp_path / "real.db"
    run = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-q",
            f"{__file__}::test_a_database_opened_without_a_path_is_the_tests_own",
            f"{__file__}::test_every_path_the_package_holds_is_in_the_sandbox",
        ],
        cwd=_REPO,
        env={**os.environ, "BOSCH_FLOW_MCP_DB_PATH": str(real)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stdout
    assert not real.exists()


# --- The tripwire ---------------------------------------------------------

_PATHLESS = {"copyfileobj", "fchmod", "fsync"}


def _outside_call(name, inside, outside):
    """(module, args, kwargs) calling `name` on a path outside the temp dirs."""
    target = outside / "planted"
    return {
        "link": (os, (inside, target), {}),
        "replace": (os, (inside, target), {}),
        "rename": (os, (inside, target), {}),
        "symlink": (os, (inside, target), {}),
        "unlink": (os, (target,), {}),
        "remove": (os, (target,), {}),
        "rmdir": (os, (target,), {}),
        "mkdir": (os, (target,), {}),
        "makedirs": (os, (target,), {}),
        "chmod": (os, (target, 0o600), {}),
        "open": (os, (target, os.O_WRONLY | os.O_CREAT, 0o600), {}),
        "mkstemp": (tempfile, (), {"dir": outside}),
        # No folder named means the system temp dir, which no test owns.
        "mkstemp-without-a-folder": (tempfile, (), {}),
        "connect": (sqlite3, (str(target),), {}),
        "connect-uri": (sqlite3, (f"file:{target}?mode=rwc",), {"uri": True}),
    }[name]


_CASES = sorted({*isolation.TOUCHES} - _PATHLESS | {"connect-uri", "mkstemp-without-a-folder"})


def test_every_watched_call_that_takes_a_path_has_a_case_here():
    assert {case.split("-")[0] for case in _CASES} == set(isolation.TOUCHES) - _PATHLESS


@pytest.mark.parametrize("case", _CASES)
def test_the_tripwire_stops_each_watched_call_outside_the_temp_dirs(tmp_path, tripwire, case):
    inside = tmp_path / "inside"
    inside.write_text("")
    outside = Path(tempfile.mkdtemp(prefix="bosch-flow-mcp-outside-"))
    try:
        module, args, kwargs = _outside_call(case, inside, outside)
        watched = getattr(tripwire.module(module), case.split("-")[0])
        with pytest.raises(pytest.fail.Exception, match="outside the test's temp dir"):
            watched(*args, **kwargs)
        assert list(outside.iterdir()) == []
    finally:
        shutil.rmtree(outside)


def test_the_tripwire_lets_a_call_inside_the_temp_dirs_through(tmp_path, tripwire):
    tripwire.module(os).mkdir(tmp_path / "made")
    assert (tmp_path / "made").is_dir()


def test_an_unclassified_call_fails_rather_than_passing_unwatched(tripwire):
    with pytest.raises(pytest.fail.Exception, match="not classified"):
        tripwire.module(shutil).rmtree


def test_the_mover_and_the_directory_helper_run_through_the_tripwire(tripwire):
    watched = [
        migrate.os,
        migrate.tempfile,
        migrate.sqlite3,
        migrate.shutil,
        config.os,
    ]
    assert all(getattr(module, "_tripwire", None) is tripwire for module in watched)
