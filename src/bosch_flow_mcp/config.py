"""Path resolution and constants for the Bosch Flow MCP server.

Where the files live is decided once, at import, and read-only: every module
binds these paths by value, so a later decision would not reach them all.
"""

import fnmatch
import os
from pathlib import Path
from typing import NamedTuple

CONFIG_DIR_VARIABLE = "BOSCH_FLOW_MCP_CONFIG_DIR"
DB_PATH_VARIABLE = "BOSCH_FLOW_MCP_DB_PATH"
_NAME = "bosch-flow-mcp"
_DB_NAME = "bosch_flow.db"
_SITE_DIRS = {"site-packages", "dist-packages"}


class Layout(NamedTuple):
    installed: bool
    config_dir: Path
    db_path: Path
    config_dir_is_default: bool
    db_path_is_default: bool
    # An installed default could not be used, so the old location is.
    config_fell_back: bool
    db_fell_back: bool

    @property
    def fell_back(self):
        return self.config_fell_back or self.db_fell_back


def old_root(module_file) -> Path:
    """Where releases up to 0.10.0 kept both files: beside the package's parent."""
    return Path(module_file).resolve().parent.parent.parent


def _in_uv_bucket(path):
    return any(
        fnmatch.fnmatch(p.name, "archive-v*") and os.path.isfile(p.parent / "CACHEDIR.TAG")
        for p in path.parents
    )


def is_installed(module_file) -> bool:
    """Whether the package sits in an installed tree rather than in a checkout.

    Installed needs `site-packages` or `dist-packages` above the package, and
    the resolved package there too, or resolving into a uv cache bucket, which
    is where uv's symlink link mode points. Anything else counts as a checkout,
    so a layout nobody foresaw moves nothing.
    """
    module_file = Path(module_file)
    if module_file.parent.parent.name not in _SITE_DIRS:
        return False
    resolved = module_file.resolve()
    if resolved.parent.parent.name not in _SITE_DIRS and not _in_uv_bucket(resolved):
        return False
    return not os.path.exists(old_root(module_file) / "pyproject.toml")


def _creatable(directory: Path) -> bool:
    """Whether this user can write the directory, or create it.

    A file where a folder should be makes it unusable on every platform.
    Whether this user may write is decided on POSIX only: on Windows
    `os.access` ignores ACLs and answers yes for any folder.
    """
    probe = directory
    while not os.path.exists(probe):
        if probe.parent == probe:
            return False
        probe = probe.parent
    return os.path.isdir(probe) and os.access(probe, os.W_OK | os.X_OK)


def resolve_layout(module_file, home, environ) -> Layout:
    """Where the files live, from explicit roots. `home` is None when unusable.

    A variable counts as set when present, even empty.
    """
    installed = is_installed(module_file)
    root = old_root(module_file)
    old_config, old_db = root / "config", root / _DB_NAME
    config_dir, db_path = old_config, old_db
    config_default = CONFIG_DIR_VARIABLE not in environ
    db_default = DB_PATH_VARIABLE not in environ
    config_fell_back = db_fell_back = False
    if installed and home is None:
        config_fell_back, db_fell_back = config_default, db_default
    elif installed:
        config_dir = home / ".config" / _NAME
        db_path = home / ".local" / "share" / _NAME / _DB_NAME
        if config_default and not _creatable(config_dir):
            config_dir, config_fell_back = old_config, True
        if db_default and not _creatable(db_path.parent):
            db_path, db_fell_back = old_db, True
    return Layout(
        installed,
        config_dir if config_default else Path(environ[CONFIG_DIR_VARIABLE]),
        db_path if db_default else Path(environ[DB_PATH_VARIABLE]),
        config_default,
        db_default,
        config_fell_back,
        db_fell_back,
    )


def _home():
    try:
        home = Path.home()
    except Exception:
        return None
    return home if home.is_absolute() else None


def make_private_dir(path):
    """Create a missing directory 0700, leaving an existing one as it is.

    Windows ignores the mode and governs access by inherited ACLs.
    """
    if not os.path.isdir(path):
        os.makedirs(path, mode=0o700, exist_ok=True)


_LAYOUT = resolve_layout(Path(__file__), _home(), os.environ)

CONFIG_DIR_FELL_BACK = _LAYOUT.config_fell_back
DB_PATH_FELL_BACK = _LAYOUT.db_fell_back
FELL_BACK = _LAYOUT.fell_back
# Tokens, and the optional client config
CONFIG_DIR = _LAYOUT.config_dir
# The SQLite cache
DB_PATH = _LAYOUT.db_path

# Token file path
BOSCH_TOKENS_PATH = CONFIG_DIR / "bosch_tokens.json"
# Optional config override (custom EUDA client_id / client_secret for Data Act API)
BOSCH_CONFIG_PATH = CONFIG_DIR / "bosch_config.json"


def path_exists(path: Path) -> bool:
    """Whether `path` exists, raising any OSError other than its absence.

    Not `Path.exists`, which answers False for a symlink loop, and from Python
    3.14 for a path in a directory that cannot be searched.
    """
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


# --- OAuth (Bosch Keycloak) ---
BOSCH_AUTH_URL = "https://p9.authz.bosch.com/auth/realms/obc/protocol/openid-connect/auth"
BOSCH_TOKEN_URL = "https://p9.authz.bosch.com/auth/realms/obc/protocol/openid-connect/token"

# Primary client: one-bike-app (public client, PKCE, no secret needed)
CLIENT_ID = "one-bike-app"
REDIRECT_URI = "onebikeapp-ios://com.bosch.ebike.onebikeapp/oauth2redirect"
SCOPE = "openid offline_access"

# --- API base URLs ---
# Mobile API (primary - proven to work with one-bike-app tokens)
MOBILE_API_BASE = "https://obc-rider-profile.prod.connected-biking.cloud"
# Data Act API (secondary - may work with one-bike-app tokens, same Keycloak realm)
DATA_ACT_API_BASE = "https://api.bosch-ebike.com"

# --- Mobile API endpoint paths ---
MOBILE_BIKE_PROFILE_LIST = "/v1/bike-profile"
MOBILE_BIKE_PROFILE_V2 = "/v2/bike-profile/{bike_id}"
MOBILE_STATE_OF_CHARGE = "/v1/state-of-charge/{bike_id}"

# --- Activity API (rider-activity service) ---
# Per-ride data, served on its own host. Reachable with the standard one-bike-app
# token (scope activity:user:read, audience obc-rider-activity) - NOT the Data Act
# tier. (The BES3_ACTIVITIES path below is Data-Act-gated and 403s a standard token.)
ACTIVITY_API_BASE = "https://obc-rider-activity.prod.connected-biking.cloud"
ACTIVITY_LIST = "/v1/activity"
ACTIVITY_DETAIL = "/v1/activity/{activity_id}/detail"

# --- BES3 (Smart System) Data Act endpoint paths ---
BES3_BIKES = "/bike-profile/smart-system/v1/bikes"
BES3_BIKE = "/bike-profile/smart-system/v1/bikes/{bike_id}"
BES3_ACTIVITIES = "/activity/smart-system/v1/activities"
BES3_ACTIVITY_DETAILS = "/activity/smart-system/v1/activities/{activity_id}/details"
BES3_REGISTRATIONS = "/bike-registration/smart-system/v1/registrations"
BES3_CAPACITY_TESTERS = "/diagnosis-field-data/smart-system/v1/capacity-testers"
BES3_SERVICE_RECORDS = "/service-book/smart-system/v1/service-records"
BES3_BIKE_PASSES = "/bike-pass/smart-system/v1/bike-passes"
BES3_SW_UPDATES = "/software-update/smart-system/v1/installation-reports"
