"""Fake install trees, and a child interpreter that imports the package from one."""

import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

from bosch_flow_mcp import config

SRC_PACKAGE = Path(config.__file__).resolve().parent
# A child has no tripwire, so nothing runs unless its home is the test's.
_PRELUDE = """
import os
import pathlib
import sys
_home = pathlib.Path(os.path.abspath(pathlib.Path.home())).resolve()
assert _home.is_relative_to(pathlib.Path({home!r}).resolve()), (
    "the child's home directory is " + str(_home) + ", not the test's"
)
assert (pathlib.Path({site!r}) / "bosch_flow_mcp" / "__init__.py").is_file(), (
    "there is no copy of the package in " + {site!r}
)
sys.path.insert(0, {site!r})
import bosch_flow_mcp
assert pathlib.Path(bosch_flow_mcp.__file__).resolve().is_relative_to(
    pathlib.Path({site!r}).resolve()
), "imported " + bosch_flow_mcp.__file__ + " rather than the copy"
"""


def purelib(root, scheme):
    names = ("base", "platbase", "userbase", "installed_base", "installed_platbase")
    return Path(sysconfig.get_path("purelib", scheme, vars={n: str(root) for n in names}))


def fake_env(root, scheme="posix_venv", dist="bosch_flow_mcp-0.10.0.dist-info"):
    """A fake environment at `root`: the package's module path and a dist-info.

    Returns the module file `config.py` would have there, which need not exist.
    """
    site = purelib(root, scheme)
    (site / "bosch_flow_mcp").mkdir(parents=True)
    if dist:
        (site / dist).mkdir()
    return site / "bosch_flow_mcp" / "config.py"


def install_copy(site):
    """Copy the package into `site`, as an installer would, with its dist-info."""
    shutil.copytree(
        SRC_PACKAGE, site / "bosch_flow_mcp", ignore=shutil.ignore_patterns("__pycache__")
    )
    (site / "bosch_flow_mcp-0.0.0.dist-info").mkdir()
    return site


def run_child(site, home, code, env=None):
    """Run `code` in a fresh interpreter that imports the copy in `site`, from `home`.

    `-I` ignores every PYTHON* variable, so the copy goes on the path in the
    prelude, which fails the child unless its home directory is under `home`,
    `site` holds the package before it is imported, and the copy is what it
    imported. `-B` keeps bytecode out of it. The home variables are
    overwritten, never dropped first, so a child that missed the overwrite
    would still have the sandbox's and be stopped by the prelude.
    """
    child_env = {
        k: v for k, v in os.environ.items() if not k.startswith(("BOSCH_FLOW_MCP_", "XDG_"))
    }
    drive, rest = os.path.splitdrive(str(home))
    child_env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        HOMEDRIVE=drive,
        HOMEPATH=rest,
        APPDATA=str(Path(home) / "appdata"),
        LOCALAPPDATA=str(Path(home) / "localappdata"),
    )
    child_env.update(env or {})
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", _PRELUDE.format(site=str(site), home=str(home)) + code],
        env=child_env,
        cwd=home,
        capture_output=True,
        text=True,
        timeout=120,
    )
