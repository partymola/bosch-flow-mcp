"""Tests for config path resolution.

The module reads the environment at import time, so the path tests reload it
under a controlled environment and put it back afterwards.
"""

import errno
import importlib
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from bosch_flow_mcp import config
from bosch_flow_mcp.config import (
    BES3_BIKE,
    BES3_BIKES,
    BES3_REGISTRATIONS,
    BOSCH_AUTH_URL,
    BOSCH_TOKEN_URL,
    CLIENT_ID,
    DATA_ACT_API_BASE,
    MOBILE_API_BASE,
    REDIRECT_URI,
    SCOPE,
    path_exists,
)
from tests.conftest import needs_posix_permissions


class TestPathExists:
    """The same answer on every Python, where `Path.exists` differs from 3.14."""

    def test_a_missing_path_is_absent(self, tmp_path):
        assert path_exists(tmp_path / "missing") is False
        assert path_exists(tmp_path / "missing-dir" / "bosch_tokens.json") is False

    def test_a_path_under_a_file_is_absent(self, tmp_path):
        (tmp_path / "a-file").write_text("")
        assert path_exists(tmp_path / "a-file" / "bosch_tokens.json") is False

    def test_a_present_file_or_directory_exists(self, tmp_path):
        (tmp_path / "bosch_tokens.json").write_text("{}")
        assert path_exists(tmp_path / "bosch_tokens.json") is True
        assert path_exists(tmp_path) is True

    @needs_posix_permissions
    def test_a_directory_that_cannot_be_searched_raises(self, tmp_path):
        locked = tmp_path / "locked-config"
        locked.mkdir()
        (locked / "bosch_tokens.json").write_text("{}")
        locked.chmod(0)
        try:
            with pytest.raises(PermissionError):
                (locked / "bosch_tokens.json").stat()
            with pytest.raises(PermissionError):
                path_exists(locked / "bosch_tokens.json")
        finally:
            locked.chmod(0o700)

    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
    def test_a_symlink_loop_raises(self, tmp_path):
        """`Path.exists` answers False for one on every Python."""
        loop = tmp_path / "bosch_tokens.json"
        loop.symlink_to(loop)
        with pytest.raises(OSError) as exc_info:
            path_exists(loop)
        assert exc_info.value.errno == errno.ELOOP


_ENV_KEYS = ("BOSCH_FLOW_MCP_CONFIG_DIR", "BOSCH_FLOW_MCP_DB_PATH")

# This repository, found from the test's own location rather than from config.
# `conftest.py` stops the session unless the package is this checkout's source.
_REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def reload_config():
    """Reload config under a controlled environment, and back to the ambient one after."""

    def _reload_with(env):
        with patch.dict(os.environ, {}, clear=False):
            for key in _ENV_KEYS:
                os.environ.pop(key, None)
            os.environ.update(env)
            importlib.reload(config)
        return config

    yield _reload_with
    importlib.reload(config)


class TestDefaults:
    def test_a_checkout_keeps_its_files_in_the_checkout(self, reload_config):
        cfg = reload_config({})
        assert not cfg.is_installed(cfg.__file__)
        assert cfg.CONFIG_DIR == _REPO / "config"
        assert cfg.DB_PATH == _REPO / "bosch_flow.db"

    def test_credential_paths_derive_from_config_dir(self, reload_config):
        cfg = reload_config({})
        assert cfg.BOSCH_TOKENS_PATH == cfg.CONFIG_DIR / "bosch_tokens.json"
        assert cfg.BOSCH_CONFIG_PATH == cfg.CONFIG_DIR / "bosch_config.json"


class TestEnvOverrides:
    def test_config_dir_override_moves_credential_paths(self, reload_config):
        cfg = reload_config({"BOSCH_FLOW_MCP_CONFIG_DIR": "/opt/bosch/cfg"})
        assert cfg.CONFIG_DIR == Path("/opt/bosch/cfg")
        assert cfg.BOSCH_TOKENS_PATH == Path("/opt/bosch/cfg/bosch_tokens.json")
        assert cfg.BOSCH_CONFIG_PATH == Path("/opt/bosch/cfg/bosch_config.json")
        assert cfg.DB_PATH == _REPO / "bosch_flow.db"

    def test_db_path_override_alone_leaves_config_default(self, reload_config):
        cfg = reload_config({"BOSCH_FLOW_MCP_DB_PATH": "/var/data/bosch.sqlite"})
        assert cfg.DB_PATH == Path("/var/data/bosch.sqlite")
        assert cfg.CONFIG_DIR == _REPO / "config"


def test_client_id_is_public():
    """Primary client is the one-bike-app public client (no secret needed)."""
    assert CLIENT_ID == "one-bike-app"
    assert "onebikeapp-ios" in REDIRECT_URI
    assert "offline_access" in SCOPE


def test_api_urls():
    assert BOSCH_AUTH_URL.startswith("https://p9.authz.bosch.com")
    assert BOSCH_TOKEN_URL.startswith("https://p9.authz.bosch.com")
    assert MOBILE_API_BASE == "https://obc-rider-profile.prod.connected-biking.cloud"
    assert DATA_ACT_API_BASE == "https://api.bosch-ebike.com"


def test_bes3_endpoint_paths():
    assert BES3_BIKES.startswith("/bike-profile/smart-system/")
    assert "{bike_id}" in BES3_BIKE
    assert BES3_REGISTRATIONS.startswith("/bike-registration/smart-system/")
