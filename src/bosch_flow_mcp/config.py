"""Path resolution and constants for the Bosch Flow MCP server.

Where the files live is decided once, at import, and read-only: every module
binds these paths by value, so a later decision would not reach them all.
"""

import base64
import binascii
import contextlib
import fnmatch
import json
import os
import stat
import sys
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


MARKER_NAME = ".migrated"
# Where each file sat under the old location, in the order a move places them.
_OLD_FILES = {
    "db": Path(_DB_NAME),
    "client": Path("config") / "bosch_config.json",
    "token": Path("config") / "bosch_tokens.json",
}


class Part(NamedTuple):
    """One of the two things a plan moves, each on its own: the sign-in, or the cache."""

    name: str
    # "move": place `moves`, or merge the old database into a cache already
    # there, then write the marker. "done": nothing to move, write the marker.
    # "refused": leave the files found, for `reason`. "aside": an old cache
    # another account synced, left where it is with a copy in the data folder.
    status: str
    # (kind, source, destination) in the order they are placed; kind is
    # "db", "client" or "token".
    moves: tuple
    marker: Path
    reason: str | None = None
    # For a part left where it is: the old database, or the old sign-in's folder.
    left: Path | None = None
    # (source, stamp) for each old cache an earlier start merged and kept, still
    # as it was then, so it is only retired, never merged again.
    settled: tuple = ()


class Plan(NamedTuple):
    parts: tuple
    # The owner the sources must have, or None where files have no owners.
    uid: int | None


def _uv_cache(module_file):
    """The uv cache root, when the package runs from an environment in one of its buckets."""
    lib = Path(module_file).parent.parent.parent
    if lib.name == "Lib":
        env = lib.parent
    elif lib.name.startswith("python") and lib.parent.name == "lib":
        env = lib.parent.parent
    else:
        return None
    cache = env.parent.parent
    if fnmatch.fnmatch(env.parent.name, "archive-v*") and os.path.isfile(cache / "CACHEDIR.TAG"):
        return cache
    return None


def _found(root, wanted):
    """The old files under `root`, for a {name: destination} map.

    The link a move leaves behind, pointing at its destination, is not a file
    to move: otherwise deleting the destination later would make every start
    refuse it as a symlink.
    """
    found = {}
    for name, destination in wanted.items():
        path = root / _OLD_FILES[name]
        moved = os.path.islink(path) and os.path.realpath(path) == os.path.realpath(destination)
        if os.path.lexists(path) and not moved:
            found[name] = path
    return found


def _siblings(module_file, names):
    """The uv cache environments holding this package's old files.

    The running environment is not left out: its own old files, if any, were
    looked for first.
    """
    cache = _uv_cache(module_file)
    if cache is None:
        return []
    candidates = []
    for sibling in sorted(cache.glob("archive-v*/*")):
        for dist in [
            *sibling.glob("lib/python*/site-packages/bosch_flow_mcp-*.dist-info"),
            *sibling.glob("Lib/site-packages/bosch_flow_mcp-*.dist-info"),
        ]:
            found = _found(dist.parent.parent, names)
            if found:
                candidates.append(found)
    return candidates


def _newest(candidates):
    """The candidate with the newest token, else client config, else database."""
    for name in ("token", "client", "db"):
        holding = [c for c in candidates if name in c]
        if holding:
            return max(holding, key=lambda c: (os.lstat(c[name]).st_mtime, str(c[name])))
    return None


# On macOS everyone's primary group is `staff`, so a group-writable file or
# folder there can be written by every user.
_GROUP_IS_SHARED = sys.platform == "darwin"


# The refusals no change of owner or mode can clear: only the real file in that
# path's place can.
IS_A_LINK = "a file there is a symlink"
NOT_A_FILE = "a file there is not a regular file"


def _refusal(paths, uid):
    """Why these files must not be moved, or None. `uid` is None where there are no owners."""
    for path in paths:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            return IS_A_LINK
        if not stat.S_ISREG(info.st_mode):
            return NOT_A_FILE
        if uid is None:
            continue
        folder = os.stat(path.parent)
        if info.st_uid != uid:
            return "a file there belongs to another user"
        if info.st_mode & stat.S_IWOTH:
            return "a file there can be written by any user"
        if _GROUP_IS_SHARED and info.st_mode & stat.S_IWGRP:
            return "a file there can be written by others in its group"
        if folder.st_uid != uid:
            return "its folder belongs to another user"
        if folder.st_mode & stat.S_IWOTH:
            return "its folder can be written by any user"
        if _GROUP_IS_SHARED and folder.st_mode & stat.S_IWGRP:
            return "its folder can be written by others in its group"
    return None


# The default folders as the start's log lines name them.
SHOWN_CONFIG_DIR = f"~/.config/{_NAME}"
SHOWN_DATA_DIR = f"~/.local/share/{_NAME}"
SHOWN_DB_PATH = f"{SHOWN_DATA_DIR}/{_DB_NAME}"


def stamp(info):
    """What changes when a file is written or replaced: its inode, size and mtime."""
    return info.st_ino, info.st_size, info.st_mtime_ns


def db_stamp(path):
    """A database's stamp, read through a descriptor opened for it and closed again.

    Opened without following a link and without blocking. Only where this
    process holds no lock on the file: on POSIX, closing any descriptor on a
    file drops every lock the process holds on it, SQLite's included. Under a
    lock, the stamp is read with `stamp_through` from a descriptor opened
    before the connection and closed after it.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    try:
        return stamp_through(fd)
    finally:
        os.close(fd)


def stamp_through(fd):
    """The stamp of the database open on `fd`, with SQLite's file change counter in hex.

    The counter is header bytes 24 to 27, read after a seek, since Windows has
    no `pread`. SQLite raises it on every write it commits outside WAL mode,
    so a write that leaves the size and the mtime as they were is still seen.
    """
    os.lseek(fd, 24, os.SEEK_SET)
    return (*stamp(os.fstat(fd)), os.read(fd, 4).hex())


def _read_text(path):
    """A regular file's text, opened without blocking, so a pipe never holds the planner.

    A link is followed. Anything but a regular file raises OSError.
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(f"not a regular file: {path.name}")
        return handle.read().decode("utf-8")


def token_subject(path):
    """The account a token file was signed in to: its tokens' `sub` claim, or None.

    Bosch's tokens are JWTs; the claim is read from the payload without
    checking the signature, which only the issuer can. The access token is
    read first, then the refresh token. None for a file that holds neither
    in that shape, or that is not a regular file.
    """
    try:
        data = json.loads(_read_text(path))
        for field in ("access_token", "refresh_token"):
            token = data.get(field)
            parts = token.split(".") if isinstance(token, str) else []
            if len(parts) != 3:
                continue
            payload = parts[1] + "=" * (-len(parts[1]) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
            subject = claims.get("sub") if isinstance(claims, dict) else None
            if isinstance(subject, str) and subject:
                return subject
    except (OSError, ValueError, AttributeError, binascii.Error):
        return None
    return None


def _same_account(db_source, live_token, moving_token):
    """Whether an old cache was synced by the account this install is signed in to.

    The token beside it decides: none there, the link a move left to the live
    token, the very token this start moves, or a token for the same account.
    The live token is the one at the new location, else the one this start
    moves; with neither, no account can be matched.
    """
    beside = db_source.parent / _OLD_FILES["token"]
    if not os.path.lexists(beside):
        return True
    if os.path.islink(beside) and os.path.realpath(beside) == os.path.realpath(live_token):
        return True
    if moving_token is not None and beside == moving_token:
        return True
    live = live_token if os.path.exists(live_token) else moving_token
    subject = None if live is None else token_subject(live)
    return subject is not None and token_subject(beside) == subject


# Why an old cache synced by another account is not merged.
ANOTHER_ACCOUNT = "it holds another Bosch account's data"


def read_record(marker):
    """What the cache's marker records, as ({old cache: stamp} kept, {old cache: stamp} copied).

    The first holds each old cache kept, with the stamp it was merged at, or
    an empty one for a refused cache. The second holds each refused cache
    copied aside, with its stamp when copied. None when the record cannot be
    read. An empty marker records nothing.
    """
    try:
        text = _read_text(marker)
        record = json.loads(text) if text.strip() else {}
        return tuple(
            {Path(path): tuple(value) for path, value in record.get(key, [])}
            for key in ("kept", "copies")
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def read_kept(marker):
    """{old cache: stamp} for each cache the cache's marker records as kept, or None.

    None when the record cannot be read, so the cache is planned afresh: a
    merge adds nothing twice.
    """
    record = read_record(marker)
    return None if record is None else record[0]


# Whether a retire can leave a link where the old cache was. On Windows a link
# needs a privilege, so the old cache is always kept there.
_LINKS_OLD_CACHE = sys.platform != "win32"


def _cache_part(path, destinations, marker, uid, moving_token, settled=()):
    """The part for one old cache, found or recorded: refused, set aside, or moved."""
    reason = _refusal([path], uid)
    if reason:
        return Part("cache", "refused", (), marker, reason, left=path)
    move = (("db", path, destinations["db"]),)
    if not _same_account(path, destinations["token"], moving_token):
        return Part("cache", "aside", move, marker, ANOTHER_ACCOUNT, left=path)
    return Part("cache", "move", move, marker, settled=settled)


def _kept_parts(kept, destinations, marker, uid, moving_token):
    """A cache part for each old cache the marker records, which are all a start looks at.

    Each goes through the same decision as a cache found at a first start. One
    gone, or now the link a retire leaves, is dropped. One that changed since
    it was merged is merged again; one that did not is only retired, and
    where the old cache is always kept there is nothing to do for it. One
    refused or failed when it was recorded is looked at again.
    """
    parts, waiting = [], False
    for source, merged in kept.items():
        if not os.path.lexists(source) or (
            os.path.islink(source)
            and os.path.realpath(source) == os.path.realpath(destinations["db"])
        ):
            continue
        unchanged = False
        with contextlib.suppress(OSError):
            unchanged = not _refusal([source], uid) and db_stamp(source) == merged
        if unchanged and not _LINKS_OLD_CACHE:
            waiting = True
            continue
        settled = ((source, merged),) if unchanged else ()
        parts.append(_cache_part(source, destinations, marker, uid, moving_token, settled))
    if parts or waiting:
        return parts
    return [Part("cache", "done", (), marker)]


def plan_migration(module_file, layout, uid):
    """What to move from a previous install's location, part by part, or None.

    Reads only. `layout` is the one the modules were given at import, so a
    plan never moves files somewhere this run is not reading. A part whose
    marker exists, or whose path a variable sets or fell back, is left out,
    except the old caches the cache's marker records. The sign-in comes from
    one source; each old cache is a part of its own, and a recorded one is
    decided as a found one is. Each part succeeds or fails alone.
    """
    if not layout.installed:
        return None
    root = old_root(module_file)
    destinations = {
        "db": layout.db_path,
        "client": layout.config_dir / _OLD_FILES["client"].name,
        "token": layout.config_dir / _OLD_FILES["token"].name,
    }
    # The last name of each part is the file that decides it.
    db_moves = layout.db_path_is_default and not layout.db_fell_back
    config_moves = layout.config_dir_is_default and not layout.config_fell_back
    candidates = [("cache", db_moves, ("db",)), ("sign-in", config_moves, ("client", "token"))]
    open_parts, parts, recorded = [], [], None
    for name, eligible, names in candidates:
        marker = destinations[names[-1]].parent / MARKER_NAME
        if not eligible:
            continue
        kept = read_kept(marker) if name == "cache" and os.path.exists(marker) else {}
        if kept:
            recorded = (kept, marker)
        elif not os.path.exists(marker) or kept is None:
            open_parts.append((name, names, marker))
    if not open_parts and recorded is None:
        return None

    # The sign-in comes whole from one environment: this one, else the sibling
    # with the newest token, else with the newest client config.
    sign_in = {n: destinations[n] for p, names, _ in open_parts if p != "cache" for n in names}
    source = {}
    if sign_in:
        source = _found(root, sign_in) or _newest(_siblings(module_file, sign_in)) or {}
    # The token this start moves, which is only one with none at the new location.
    moving_token = None
    if sign_in and not os.path.exists(destinations["token"]):
        moving_token = source.get("token")
    if recorded is not None:
        kept, marker = recorded
        parts += _kept_parts(kept, destinations, marker, uid, moving_token)
    for name, names, marker in open_parts:
        if name == "cache":
            parts += _cache_parts(module_file, destinations, marker, uid, moving_token)
            continue
        found = {n: source[n] for n in names if n in source}
        if os.path.exists(destinations["token"]):
            parts.append(Part(name, "done", (), marker))
            continue
        if not found:
            continue
        moves = tuple(
            (n, found[n], destinations[n])
            for n in names
            if n in found and not os.path.exists(destinations[n])
        )
        reason = _refusal([path for _, path, _ in moves], uid)
        if reason:
            left = next(iter(found.values())).parent
            parts.append(Part(name, "refused", (), marker, reason, left=left))
        else:
            parts.append(Part(name, "move" if moves else "done", moves, marker))
    return Plan(tuple(parts), uid) if parts else None


def _cache_parts(module_file, destinations, marker, uid, moving_token):
    """A cache part for each old cache found: in this environment, and in every uv sibling.

    Every one is planned, not only one environment's, since each can hold
    history the others lack. The one beside the token this start moves comes
    first, so it is the one placed whole when there is no new cache yet, its
    sync log with it, and the rest are merged into it. A cache found is always
    moved, even into a cache that exists by now: the mover merges it, so a
    cache a sync creates meanwhile cannot get the old one marked done.
    """
    destination = destinations["db"]
    wanted = {"db": destination}
    found = [_found(old_root(module_file), wanted).get("db")]
    found += [candidate["db"] for candidate in _siblings(module_file, wanted)]
    # The running environment is found resolved and again among the siblings,
    # where a link in the uv cache's path leaves it unresolved.
    real = {}
    for path in found:
        if path is not None:
            real.setdefault(os.path.realpath(path), path)
    sources = list(real.values())
    if moving_token is not None:
        sources.sort(key=lambda path: path.parent / _OLD_FILES["token"] != moving_token)
    if not sources:
        return [Part("cache", "done", (), marker)] if os.path.exists(destination) else []
    return [_cache_part(path, destinations, marker, uid, moving_token) for path in sources]


_LAYOUT = resolve_layout(Path(__file__), _home(), os.environ)


def pending_migration():
    """The move this installation would make now, planned against its own layout."""
    return plan_migration(Path(__file__), _LAYOUT, os.getuid() if hasattr(os, "getuid") else None)


CONFIG_DIR_FELL_BACK = _LAYOUT.config_fell_back
DB_PATH_FELL_BACK = _LAYOUT.db_fell_back
FELL_BACK = _LAYOUT.fell_back
# Tokens, and the optional client config
CONFIG_DIR = _LAYOUT.config_dir
# The SQLite cache
DB_PATH = _LAYOUT.db_path


def fell_back_folders():
    """Each default folder this run could not use, with the variable that sets it instead."""
    folders = [
        (CONFIG_DIR_FELL_BACK, SHOWN_CONFIG_DIR, CONFIG_DIR_VARIABLE),
        (DB_PATH_FELL_BACK, SHOWN_DATA_DIR, DB_PATH_VARIABLE),
    ]
    return [(folder, variable) for fell_back, folder, variable in folders if fell_back]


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
