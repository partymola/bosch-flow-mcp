"""Where the credentials and the cache live, by install layout.

Resolution is tested with explicit roots through `config.resolve_layout`. The
import itself is tested by copying the package into a fake installed tree and
importing it in a child process: in this process the package is a checkout,
and a checkout's old location is the repository itself.
"""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from bosch_flow_mcp import auth, config, db
from tests.layouts import install_copy, run_child
from tests.layouts import purelib as _purelib

_POSIX = sys.platform != "win32"
_AS_ROOT = _POSIX and os.geteuid() == 0
skip_non_posix = pytest.mark.skipif(not _POSIX, reason="POSIX file modes")
skip_as_root = pytest.mark.skipif(_AS_ROOT, reason="root bypasses permission bits")

_NAME = "bosch-flow-mcp"
_INSTALLED_SCHEMES = ["posix_prefix", "posix_venv", "nt_venv", "nt", "posix_user", "nt_user"]


def _new_paths(home):
    return home / ".config" / _NAME, home / ".local" / "share" / _NAME / "bosch_flow.db"


def _old_paths(module_file):
    root = Path(module_file).resolve().parent.parent.parent
    return root / "config", root / "bosch_flow.db"


def _plant(config_dir, db_path):
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "bosch_config.json").write_text("{}")
    (config_dir / "bosch_tokens.json").write_text("{}")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"")


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


# --- Seam A: resolution with explicit roots --------------------------------


@pytest.mark.parametrize("planted", [False, True], ids=["no-files", "files-everywhere"])
@pytest.mark.parametrize("scheme", [*_INSTALLED_SCHEMES, "dist-packages"])
def test_an_installed_package_keeps_its_files_under_the_home_directory(
    tmp_path, home, scheme, planted
):
    if scheme == "dist-packages":
        purelib = tmp_path / "usr" / "lib" / "python3" / "dist-packages"
    else:
        purelib = _purelib(tmp_path / "env", scheme)
    module_file = purelib / "bosch_flow_mcp" / "config.py"
    if planted:
        _plant(*_old_paths(module_file))
        _plant(*_new_paths(home))

    layout = config.resolve_layout(module_file, home, _xdg(tmp_path))

    assert layout.installed
    assert (layout.config_dir, layout.db_path) == _new_paths(home)
    assert layout.config_dir_is_default and layout.db_path_is_default
    assert not layout.fell_back


def _xdg(tmp_path):
    """XDG variables pointing away from the home paths, which must not move them."""
    return {
        "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
    }


def _checkout_module_file(tmp_path, kind):
    if kind in ("src-layout", "src-layout-without-pyproject"):
        repo = tmp_path / "repo"
        (repo / "src" / "bosch_flow_mcp").mkdir(parents=True)
        if kind == "src-layout":
            (repo / "pyproject.toml").write_text("")
        return repo / "src" / "bosch_flow_mcp" / "config.py"
    if kind == "posix_home":
        return _purelib(tmp_path / "prefix", "posix_home") / "bosch_flow_mcp" / "config.py"
    if kind == "pip-target":
        return tmp_path / "target" / "bosch_flow_mcp" / "config.py"
    if kind == "source-tree-with-a-site-packages-folder":
        repo = tmp_path / "repo"
        (repo / "lib" / "site-packages" / "bosch_flow_mcp").mkdir(parents=True)
        (repo / "lib" / "pyproject.toml").write_text("")
        return repo / "lib" / "site-packages" / "bosch_flow_mcp" / "config.py"
    if kind == "uv-archive-without-site-packages":
        cache = tmp_path / "cache"
        (cache / "archive-v0" / "wheel-id" / "bosch_flow_mcp").mkdir(parents=True)
        (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172\n")
        return cache / "archive-v0" / "wheel-id" / "bosch_flow_mcp" / "config.py"
    if kind == "editable-finder":
        site = tmp_path / "env" / "lib" / "python3.13" / "site-packages"
        return site / "__editable__.bosch_flow_mcp-0.10.0" / "bosch_flow_mcp" / "config.py"
    raise AssertionError(kind)


@pytest.mark.parametrize("planted", [False, True], ids=["no-files", "files-everywhere"])
@pytest.mark.parametrize(
    "kind",
    [
        "src-layout",
        "src-layout-without-pyproject",
        "posix_home",
        "pip-target",
        "editable-finder",
        "source-tree-with-a-site-packages-folder",
        "uv-archive-without-site-packages",
    ],
)
def test_a_checkout_keeps_its_files_where_it_always_has(tmp_path, home, kind, planted):
    module_file = _checkout_module_file(tmp_path, kind)
    if planted:
        _plant(*_old_paths(module_file))
        _plant(*_new_paths(home))

    layout = config.resolve_layout(module_file, home, {})

    assert not layout.installed
    assert (layout.config_dir, layout.db_path) == _old_paths(module_file)
    assert not layout.fell_back


@skip_non_posix
@pytest.mark.parametrize(
    "linked_into, installed",
    [
        ("checkout", False),
        ("checkout-without-pyproject", False),
        ("elsewhere", False),
        ("uv-archive-without-cachedir-tag", False),
        ("uv-archive", True),
        ("site-packages", True),
    ],
)
def test_a_symlinked_package_counts_as_installed_only_where_it_resolves_into_one(
    tmp_path, home, linked_into, installed
):
    """`flit install --symlink` resolves into a checkout; uv's symlink link mode
    resolves into a bucket of its cache."""
    if linked_into in ("checkout", "checkout-without-pyproject"):
        real = tmp_path / "repo" / "src" / "bosch_flow_mcp"
        if linked_into == "checkout":
            (tmp_path / "repo").mkdir()
            (tmp_path / "repo" / "pyproject.toml").write_text("")
    elif linked_into == "elsewhere":
        real = tmp_path / "somewhere" / "bosch_flow_mcp"
    elif linked_into == "site-packages":
        real = _purelib(tmp_path / "real-env", "posix_venv") / "bosch_flow_mcp"
    else:
        real = tmp_path / "cache" / "archive-v0" / "wheel-id" / "bosch_flow_mcp"
        if linked_into == "uv-archive":
            (tmp_path / "cache" / "archive-v0").mkdir(parents=True)
            (tmp_path / "cache" / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172\n")
    real.mkdir(parents=True)
    (real / "config.py").write_text("")
    purelib = _purelib(tmp_path / "env", "posix_venv")
    purelib.mkdir(parents=True)
    (purelib / "bosch_flow_mcp").symlink_to(real, target_is_directory=True)
    module_file = purelib / "bosch_flow_mcp" / "config.py"

    layout = config.resolve_layout(module_file, home, {})

    assert layout.installed == installed
    expected = _new_paths(home) if installed else _old_paths(module_file)
    assert (layout.config_dir, layout.db_path) == expected


@pytest.mark.parametrize("installed", [True, False], ids=["installed", "checkout"])
@pytest.mark.parametrize("value", ["", "elsewhere"], ids=["empty", "a-path"])
@pytest.mark.parametrize("variable", ["BOSCH_FLOW_MCP_CONFIG_DIR", "BOSCH_FLOW_MCP_DB_PATH"])
def test_each_variable_sets_its_own_path_and_only_that(tmp_path, home, installed, value, variable):
    if installed:
        module_file = _purelib(tmp_path / "env", "posix_venv") / "bosch_flow_mcp" / "config.py"
        defaults = _new_paths(home)
    else:
        module_file = _checkout_module_file(tmp_path, "src-layout")
        defaults = _old_paths(module_file)

    layout = config.resolve_layout(module_file, home, {variable: value})

    if variable == "BOSCH_FLOW_MCP_CONFIG_DIR":
        assert (layout.config_dir, layout.db_path) == (Path(value), defaults[1])
        assert (layout.config_dir_is_default, layout.db_path_is_default) == (False, True)
    else:
        assert (layout.config_dir, layout.db_path) == (defaults[0], Path(value))
        assert (layout.config_dir_is_default, layout.db_path_is_default) == (True, False)


def test_with_no_home_directory_an_installed_package_keeps_its_old_paths(tmp_path):
    module_file = _purelib(tmp_path / "env", "posix_venv") / "bosch_flow_mcp" / "config.py"
    layout = config.resolve_layout(module_file, None, {})
    assert layout.installed
    assert (layout.config_dir, layout.db_path) == _old_paths(module_file)
    assert layout.fell_back

    both_set = {"BOSCH_FLOW_MCP_CONFIG_DIR": "a", "BOSCH_FLOW_MCP_DB_PATH": "b"}
    assert not config.resolve_layout(module_file, None, both_set).fell_back


@skip_as_root
@skip_non_posix
@pytest.mark.parametrize(
    "writable_home, config_exists, expect_new",
    [
        (True, False, (True, True)),
        (False, False, (False, False)),
        (False, True, (True, False)),
    ],
    ids=["home-writable", "home-unwritable", "home-unwritable-config-dir-exists"],
)
def test_a_home_directory_that_cannot_take_the_files_falls_back_per_path(
    tmp_path, home, writable_home, config_exists, expect_new
):
    module_file = _purelib(tmp_path / "env", "posix_venv") / "bosch_flow_mcp" / "config.py"
    new_config, new_db = _new_paths(home)
    old_config, old_db = _old_paths(module_file)
    if config_exists:
        new_config.mkdir(parents=True)
    os.chmod(home, 0o700 if writable_home else 0o500)
    try:
        layout = config.resolve_layout(module_file, home, {})
    finally:
        os.chmod(home, 0o700)

    assert layout.config_dir == (new_config if expect_new[0] else old_config)
    assert layout.db_path == (new_db if expect_new[1] else old_db)
    assert (layout.config_fell_back, layout.db_fell_back) == (not expect_new[0], not expect_new[1])
    assert layout.fell_back == (expect_new != (True, True))


@pytest.mark.parametrize("blocked", [".config", ".local"])
def test_a_file_where_a_folder_should_be_falls_back_on_every_platform(tmp_path, home, blocked):
    """The one way a home directory that exists cannot take a path on Windows."""
    module_file = _purelib(tmp_path / "env", "posix_venv") / "bosch_flow_mcp" / "config.py"
    (home / blocked).write_text("")
    # Writable and executable, so only the file's kind can make it unusable.
    os.chmod(home / blocked, 0o700)

    layout = config.resolve_layout(module_file, home, {})

    assert (layout.config_fell_back, layout.db_fell_back) == (
        blocked == ".config",
        blocked == ".local",
    )


@skip_as_root
@skip_non_posix
def test_an_existing_folder_this_user_cannot_write_falls_back(tmp_path, home):
    """As `sudo bosch-flow-mcp auth` with HOME kept can leave ~/.config/bosch-flow-mcp."""
    module_file = _purelib(tmp_path / "env", "posix_venv") / "bosch_flow_mcp" / "config.py"
    new_config, new_db = _new_paths(home)
    old_config, _ = _old_paths(module_file)
    new_config.mkdir(parents=True)
    os.chmod(new_config, 0o500)
    try:
        layout = config.resolve_layout(module_file, home, {})
    finally:
        os.chmod(new_config, 0o700)

    assert (layout.config_dir, layout.config_fell_back) == (old_config, True)
    assert (layout.db_path, layout.db_fell_back) == (new_db, False)


@skip_as_root
@skip_non_posix
@pytest.mark.parametrize(
    "environ, fell_back",
    [
        ({"BOSCH_FLOW_MCP_CONFIG_DIR": "a", "BOSCH_FLOW_MCP_DB_PATH": "b"}, False),
        ({"BOSCH_FLOW_MCP_CONFIG_DIR": "a"}, True),
        ({"BOSCH_FLOW_MCP_DB_PATH": "b"}, True),
    ],
    ids=["both-set", "config-dir-set", "db-path-set"],
)
def test_a_path_set_by_a_variable_never_counts_as_falling_back(tmp_path, home, environ, fell_back):
    module_file = _purelib(tmp_path / "env", "posix_venv") / "bosch_flow_mcp" / "config.py"
    os.chmod(home, 0o500)
    try:
        layout = config.resolve_layout(module_file, home, environ)
    finally:
        os.chmod(home, 0o700)
    assert layout.fell_back == fell_back


# --- The 0700 directory helper and its callers -----------------------------


@pytest.fixture
def open_umask():
    """0o022, the usual default, under which a plain mkdir gives 0o755."""
    previous = os.umask(0o022)
    yield
    os.umask(previous)


@skip_non_posix
def test_a_new_directory_is_private_and_an_existing_one_is_left_alone(tmp_path, open_umask):
    new = tmp_path / "parent" / "leaf"
    config.make_private_dir(new)
    assert (_mode(new.parent), _mode(new)) == (0o755, 0o700)

    existing = tmp_path / "existing"
    existing.mkdir()
    os.chmod(existing, 0o755)
    config.make_private_dir(existing)
    assert _mode(existing) == 0o755


def _setup_auth_until_the_prompt(directory, monkeypatch):
    monkeypatch.setattr(auth, "CONFIG_DIR", directory)
    monkeypatch.setattr(auth, "BOSCH_CONFIG_PATH", directory / "bosch_config.json")
    monkeypatch.setattr(auth, "BOSCH_TOKENS_PATH", directory / "bosch_tokens.json")
    monkeypatch.setattr(auth.webbrowser, "open", lambda url: None)

    def stop(prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", stop)
    with pytest.raises(KeyboardInterrupt):
        auth.setup_auth()


@skip_non_posix
@pytest.mark.parametrize("caller", ["get_db", "save_json", "setup_auth"])
def test_every_caller_creates_its_directory_private(tmp_path, monkeypatch, open_umask, caller):
    directory = tmp_path / "made-here"
    if caller == "get_db":
        db.get_db(directory / "bosch_flow.db").close()
    elif caller == "save_json":
        auth._save_json(directory / "bosch_tokens.json", {"refresh_token": "fictional"})
    else:
        _setup_auth_until_the_prompt(directory, monkeypatch)
    assert _mode(directory) == 0o700


# --- Seam B: the real import, from a copy in a fake installed tree ---------

_REPORT = """
import json
from bosch_flow_mcp import auth, config, db, helpers
print(json.dumps({
    "file": config.__file__,
    "installed": config.is_installed(config.__file__),
    "fell_back": config.FELL_BACK,
    "config": [str(config.CONFIG_DIR), str(auth.CONFIG_DIR)],
    "client": [str(config.BOSCH_CONFIG_PATH), str(auth.BOSCH_CONFIG_PATH)],
    "tokens": [str(config.BOSCH_TOKENS_PATH), str(auth.BOSCH_TOKENS_PATH),
               str(helpers.BOSCH_TOKENS_PATH)],
    "db": [str(config.DB_PATH), str(db.DB_PATH)],
}))
"""


def _report(purelib, home, prelude="", env=None):
    result = run_child(purelib, home, prelude + _REPORT, env)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert Path(report["file"]).resolve().is_relative_to(purelib.resolve()), report["file"]
    return report


def _all_equal(report, config_dir, db_path):
    def same(values, expected):
        return {Path(v).resolve() for v in values} == {Path(expected).resolve()}

    return (
        same(report["config"], config_dir)
        and same(report["client"], config_dir / "bosch_config.json")
        and same(report["tokens"], config_dir / "bosch_tokens.json")
        and same(report["db"], db_path)
    )


def test_a_child_whose_home_is_not_the_tests_runs_nothing(tmp_path, home):
    """A child has no tripwire, so a home directory left pointing elsewhere
    would let a move write there."""
    purelib = install_copy(_purelib(tmp_path / "env", "venv"))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result = run_child(
        purelib, home, "print('ran')", {"HOME": str(elsewhere), "USERPROFILE": str(elsewhere)}
    )
    assert result.returncode != 0
    assert "ran" not in result.stdout
    assert "not the test's" in result.stderr


def test_a_child_whose_site_has_no_copy_runs_nothing(tmp_path, home):
    """It stops before the import, so it never runs the checkout's own code."""
    empty_site = tmp_path / "empty-site"
    empty_site.mkdir()
    result = run_child(empty_site, home, "print('ran')")
    assert result.returncode != 0
    assert "ran" not in result.stdout
    assert "there is no copy of the package" in result.stderr


@skip_non_posix
def test_a_child_whose_copy_is_a_link_into_this_checkout_runs_nothing(tmp_path, home):
    """Imported through the link, the package resolves here, and here is its old location."""
    site = tmp_path / "site"
    site.mkdir()
    checkout = Path(__file__).resolve().parents[1] / "src" / "bosch_flow_mcp"
    (site / "bosch_flow_mcp").symlink_to(checkout, target_is_directory=True)
    result = run_child(site, home, "print('ran')")
    assert result.returncode != 0
    assert "ran" not in result.stdout
    assert "rather than the copy" in result.stderr


def test_an_installed_copy_resolves_every_module_to_the_home_paths(tmp_path, home):
    purelib = install_copy(_purelib(tmp_path / "env", "venv"))
    report = _report(purelib, home, env=_xdg(tmp_path))
    assert report["installed"] is True
    assert _all_equal(report, *_new_paths(home))
    assert list(home.iterdir()) == [], "importing created files"


def test_a_checkout_copy_resolves_every_module_to_the_old_paths(tmp_path, home):
    repo = tmp_path / "repo"
    (repo / "pyproject.toml").parent.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("")
    purelib = repo / "src"
    purelib.mkdir()
    install_copy(purelib)
    report = _report(purelib, home)
    assert report["installed"] is False
    assert _all_equal(report, repo / "config", repo / "bosch_flow.db")


@skip_as_root
@skip_non_posix
def test_an_unwritable_home_puts_every_module_on_the_old_paths(tmp_path, home):
    purelib = install_copy(_purelib(tmp_path / "env", "venv"))
    os.chmod(home, 0o500)
    try:
        report = _report(purelib, home)
    finally:
        os.chmod(home, 0o700)
    assert report["fell_back"] is True
    assert _all_equal(report, purelib.parent / "config", purelib.parent / "bosch_flow.db")


_NO_HOME = """
import pathlib
def _no_home(cls):
    raise RuntimeError("no home directory")
pathlib.Path.home = classmethod(_no_home)
"""


def test_a_home_directory_that_cannot_be_found_does_not_break_the_import(tmp_path, home):
    purelib = install_copy(_purelib(tmp_path / "env", "venv"))
    report = _report(purelib, home, prelude=_NO_HOME)
    assert report["fell_back"] is True
    assert _all_equal(report, purelib.parent / "config", purelib.parent / "bosch_flow.db")


@skip_non_posix
def test_a_relative_home_directory_is_not_used(tmp_path, home):
    purelib = install_copy(_purelib(tmp_path / "env", "venv"))
    report = _report(purelib, home, env={"HOME": "relative-home"})
    assert _all_equal(report, purelib.parent / "config", purelib.parent / "bosch_flow.db")


def test_a_fresh_install_creates_its_database_on_first_use(tmp_path, home):
    purelib = install_copy(_purelib(tmp_path / "env", "venv"))
    result = run_child(purelib, home, "from bosch_flow_mcp import db\ndb.get_db().close()\n")
    assert result.returncode == 0, result.stderr
    _, db_path = _new_paths(home)
    assert db_path.is_file()
    if _POSIX:
        assert _mode(db_path.parent) == 0o700
