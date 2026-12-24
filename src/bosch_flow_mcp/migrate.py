"""Move the files a previous install left in its environment to where this one keeps them.

Runs at the start of the server, `auth` and `sync`, before they open a
credential file or the database, and never for help or `--version`; the
planner reads the token files only to tell which account an old cache holds,
and opens no database. The sign-in and the cache are moved each on its own,
so one failing leaves the other moved. Within a part every file is placed
before any source is touched, and a placement never replaces an existing
file, so at each step either the part's old files or its new ones are
complete. An old cache meeting a new one already there is merged into it
instead: the history rows the new one lacks are added in one transaction,
and the old file stays until that commits.

Starts of this release take a lock in each folder they write to, and plan only
once they hold it, so two of them never move at the same time: the second
moves nothing and leaves it to the first. On a filesystem that cannot lock
files, a start moves without the lock, so two starts there are not kept
apart. An older release still running in the old environment takes no such
lock. Log lines are fixed text naming the part, the step and the error type,
and say what to do where something is left for the user. The paths they name
are under the home directory, in `~` form; an old location outside it is
described rather than named, except for a refused part, which is named in
full, since the user has to find it to deal with it.
"""

import contextlib
import errno
import hashlib
import json
import logging
import os
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

from . import config

try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

logger = logging.getLogger(__name__)

_WHERE = {"sign-in": config.SHOWN_CONFIG_DIR, "cache": config.SHOWN_DATA_DIR}
_WHAT = {"db": "database", "client": "client config", "token": "token file"}
LOCK_NAME = ".move.lock"
# What the cache's marker is written under before it takes its name.
MARKER_PREFIX = config.MARKER_NAME
# The parts that write into their destination folder, and so need its lock.
_WRITES = ("move", "done", "aside")


def _writes(part):
    """Whether a part writes into its folder: a refused cache is recorded in the cache's marker."""
    return part.status in _WRITES or (part.name == "cache" and part.status == "refused")


# The name a copy of an old cache that is not merged is kept under, hidden in
# the data folder, one per old cache, which the server never opens.
ASIDE_PREFIX = ".set-aside-"
# How long to wait for a lock another process holds on a database.
_BUSY_SECONDS = 5
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_BINARY = getattr(os, "O_BINARY", 0)
# What some network and FUSE filesystems answer to fsync on a folder.
_FOLDER_SYNC_UNSUPPORTED = {
    errno.EINVAL,
    errno.EBADF,
    getattr(errno, "ENOTSUP", errno.EINVAL),
    getattr(errno, "EOPNOTSUPP", errno.EINVAL),
}
# What some network and FUSE filesystems answer to a chmod.
_CHMOD_UNSUPPORTED = {
    errno.EPERM,
    getattr(errno, "ENOTSUP", errno.EPERM),
    getattr(errno, "EOPNOTSUPP", errno.EPERM),
}
# What some network and FUSE filesystems answer to every lock.
_LOCKS_UNSUPPORTED = {
    errno.ENOLCK,
    errno.ENOSYS,
    getattr(errno, "ENOTSUP", errno.ENOSYS),
    getattr(errno, "EOPNOTSUPP", errno.ENOSYS),
}


# The tables a merge carries into a cache already there, the history Bosch does
# not serve again, each with what makes an old row the same as one the new
# cache holds. That is the table's whole unique key, compared with IS, since
# SQLite never counts two NULL keys as a clash, so no row that key would refuse
# reaches the insert. An undated capacity test also compares
# its JSON, as `db.save_capacity_test` does. A service record or a software
# update whose key holds a NULL compares its JSON too: their writers keep every
# such row, so the key alone would fold different records into one. Bikes and
# components are fetched again as they stand, and an old one could belong to a
# bike no longer on the account, which Bosch refuses in every sync that asks
# per bike; `sync_log` records only attempts.
_MERGED = {
    "batteries": "m.bike_id IS o.bike_id AND m.battery_id IS o.battery_id "
    "AND m.captured_at IS o.captured_at",
    "soc_snapshots": "m.bike_id IS o.bike_id AND m.captured_at IS o.captured_at",
    "capacity_tests": "m.part_number IS o.part_number AND m.serial_number IS o.serial_number "
    "AND m.test_date IS o.test_date AND (o.test_date IS NOT NULL OR m.raw_json IS o.raw_json)",
    "service_records": "m.bike_id IS o.bike_id AND m.record_id IS o.record_id "
    "AND (o.record_id IS NOT NULL OR m.raw_json IS o.raw_json)",
    "software_updates": "m.bike_id IS o.bike_id AND m.installed_at IS o.installed_at "
    "AND m.component IS o.component "
    "AND (o.installed_at IS NOT NULL AND o.component IS NOT NULL OR m.raw_json IS o.raw_json)",
}


class MoveAbandoned(Exception):
    """A source, or the cache it was to go into, is no longer what was planned."""


class CacheUnreadable(Exception):
    """The new cache cannot be read as one, so nothing is merged into it."""


class SourceUnreadable(Exception):
    """SQLite cannot read the old cache, or it fails its check: it is not placed or merged."""


def run():
    """Move whatever a previous install left behind, and say what happened. Never raises."""
    if config.FELL_BACK:
        fell_back = config.fell_back_folders()
        logger.warning(
            "could not use %s, so the old location in this environment is used this time; "
            "make %s your own and writable, and the next start moves your files there",
            " or ".join(folder for folder, _ in fell_back),
            "that folder" if len(fell_back) == 1 else "those folders",
        )
        variables = [variable for _, variable in fell_back]
        logger.warning(
            "to keep them elsewhere instead, move them there yourself and set %s, which stops "
            "the move%s",
            " and ".join(variables),
            (
                f"; {config.DB_PATH_VARIABLE} names the database file, not a folder"
                if config.DB_PATH_VARIABLE in variables
                else ""
            ),
        )
    try:
        move(config.pending_migration)
    except Exception as e:
        logger.warning(
            "could not look for files from the previous install's location (%s)",
            type(e).__name__,
        )


def move(planner):
    """Take the move lock, plan with `planner` while holding it, and apply the plan.

    A first plan made without the lock only says whether there is anything to
    do and which folders to lock; it is discarded. If another start holds any
    of those locks, this one moves nothing.
    """
    plan = planner()
    if plan is None:
        return
    folders = sorted({part.marker.parent for part in plan.parts if _writes(part)})
    try:
        held = _take(folders)
    except Exception as e:
        logger.warning(
            "could not take the lock to move files from the previous install's location (%s); "
            "the next start tries again",
            type(e).__name__,
        )
        logger.warning(
            "if this repeats, check that you can write to %s, and that %s there is a file, "
            "not a link",
            " and ".join(_home_form(folder) or str(folder) for folder in folders),
            LOCK_NAME,
        )
        return
    if held is None:
        logger.debug("another start is moving files from the previous install's location")
        return
    try:
        plan = planner()
        if plan is not None:
            ours = tuple(
                part for part in plan.parts if not _writes(part) or part.marker.parent in folders
            )
            apply(plan._replace(parts=ours))
    finally:
        _release(held)


def _take(folders):
    """Lock each folder's lock file, or None if another process holds one.

    A folder on a filesystem that cannot lock files is used without its lock.
    """
    held = []
    unlocked = False
    try:
        for folder in folders:
            config.make_private_dir(folder)
            fd = os.open(folder / LOCK_NAME, os.O_RDWR | os.O_CREAT | _NOFOLLOW | _BINARY, 0o600)
            try:
                locked = _try_lock(fd)
            except BaseException:
                os.close(fd)
                raise
            if locked is None:
                os.close(fd)
                unlocked = True
                continue
            if not locked:
                os.close(fd)
                _release(held)
                return None
            held.append(fd)
    except BaseException:
        _release(held)
        raise
    if unlocked:
        logger.warning(
            "this filesystem cannot lock files, so the files from the previous install's "
            "location are moved without the lock"
        )
    return held


def _try_lock(fd):
    """An exclusive lock that does not wait.

    False if another process holds it, None if the filesystem cannot lock files.
    """
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as e:
            if e.errno in (errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK)):
                return False
            raise
        return True
    except OSError as e:
        if e.errno in _LOCKS_UNSUPPORTED:
            return None
        raise


def _release(held):
    for fd in held:
        try:
            if fcntl is None:
                with contextlib.suppress(OSError):
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)


def _home_form(path):
    """`path` in `~` form, or None where it is not under the home directory."""
    try:
        home = config._home()
        bases = [] if home is None else [home, home.resolve()]
    except (OSError, RuntimeError):
        bases = []
    for base in bases:
        if path.is_relative_to(base):
            return "~/" + path.relative_to(base).as_posix()
    return None


def _shown(path):
    """`path` in `~` form, or described where it is not under the home directory.

    A log line names no absolute path, which can name the user's account.
    """
    named = _home_form(path)
    if named is not None:
        return named
    return f"{path.name} in the folder that holds the previous install's site-packages"


def _named(path):
    """`path` in `~` form, else in full: for a part left to the user, who has to find it."""
    return _home_form(path) or str(path)


def apply(plan):
    """Carry out a plan from `config.plan_migration`. Never raises an `Exception`.

    A part left where it is is logged with its reason and where its old files
    are, since there is no other report of it. Every start that plans under the
    lock logs it: a start that finds another holding the lock leaves the
    report to that one.
    """
    moved, merged, record = [], False, _Record()
    for part in plan.parts:
        if part.status == "refused" and part.name == "cache":
            _refused_cache(part, plan.uid, record)
        elif part.status == "refused":
            logger.warning("left the sign-in at %s, because %s", _named(part.left), part.reason)
            for line in way_out(part.name, part.reason):
                logger.warning(line)
        elif part.status == "done" and part.name == "cache":
            record.settle(part, {})
        elif part.status == "done":
            _mark(part)
        elif part.status == "aside":
            _aside(part, plan.uid, record)
        elif part.status == "move":
            done = _move(part, plan.uid, record)
            if done == "placed" and part.name not in moved:
                moved.append(part.name)
            merged = merged or done == "merged"
    record.write()
    if moved:
        logger.info(
            "moved the %s from the previous install's location to %s",
            " and the ".join(moved),
            " and ".join(_WHERE[name] for name in moved),
        )
    if merged:
        logger.info("merged the previous install's cache into the one in %s", _WHERE["cache"])


def _move(part, uid, record):
    """Move one part: "placed" if this run placed any of its files, "merged" if it
    merged an old cache into the new one, else None.

    A source that changed after its copy was taken, such as a token another
    process refreshed, is left where it is and the part's copies are removed.
    A copy placed by a hard link keeps its temporary name until the part is
    settled.
    """
    placed = []
    try:
        return _settle(part, uid, placed, record)
    finally:
        for *_, temp in placed:
            if temp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(temp)


def _settle(part, uid, placed, record):
    """Place or merge each file of the part, then retire the sources and mark it.

    The old database goes into a cache already at its destination by a merge,
    which adds rows and never removes one, so it is not taken back when the
    part fails: the rows it added stay, and the next start adds only the rest.
    An old cache an earlier start merged and kept, unchanged since, is only
    retired.
    """
    merged, settled = [], dict(part.settled)
    step = "creating the folders"
    try:
        for _, _, destination in part.moves:
            config.make_private_dir(destination.parent)
        for kind, source, destination in part.moves:
            step = f"copying the {_WHAT[kind]}"
            if source in settled:
                merged.append((kind, source, destination, settled[source]))
                continue
            if not (kind == "db" and os.path.lexists(destination)):
                result = _copy(kind, source, destination, uid)
                if result is not None:
                    copied, inode, temp = result
                    placed.append((kind, source, destination, copied, inode, temp))
                    continue
            if kind == "db":
                step = "merging the database"
                merged.append((kind, source, destination, _merge(source, destination, uid)))
        step = "syncing the folder"
        _sync_folder(part.marker.parent)
        for kind, source, _, copied, *_ in placed + merged:
            step = f"checking the {_WHAT[kind]}"
            now = config.db_stamp(source) if kind == "db" else config.stamp(os.lstat(source))
            if now != copied:
                raise MoveAbandoned
    except CacheUnreadable:
        _remove(placed)
        record.fail()
        logger.warning(
            "could not merge the cache into %s, because that file is not a cache this server "
            "can read; the old cache stays where it is",
            config.SHOWN_DB_PATH,
        )
        logger.warning("moving that file aside lets the next start bring the old cache there")
        return None
    except SourceUnreadable:
        _remove(placed)
        _unreadable(part, uid, record)
        return None
    except Exception as e:
        _remove(placed)
        if part.name == "cache":
            record.fail()
        logger.warning(
            "could not move the %s from the previous install's location (%s: %s); "
            "it stays there and the next start tries again",
            part.name,
            step,
            type(e).__name__,
        )
        # SQLite's own text tells a locked database from one it cannot open.
        if isinstance(e, sqlite3.OperationalError) and "locked" in str(e):
            logger.warning(
                "if this repeats, another process is holding the database: quit every MCP "
                "client, and any older release still running, then start one again"
            )
        return None
    kept, brought = {}, {}
    for kind, source, destination, copied, *_ in placed + merged:
        if kind != "db":
            _retire(kind, source, destination)
            continue
        brought[source] = copied
        if not _retire_cache(source, destination, copied):
            kept[source] = copied
    # Placing nothing means something other than this start put files there
    # since it planned; the next start plans from whatever it finds. A cache
    # part always places or merges, so this is the sign-in's alone.
    if part.name == "cache":
        record.settle(part, kept, brought)
    elif placed:
        _mark(part)
    if placed:
        return "placed"
    if any(source not in settled for _, source, *_ in merged):
        return "merged"
    return None


def _aside(part, uid, record):
    """Leave each old cache of the part where it is, with a copy in the data folder.

    The copy outlives the environment the old cache is in. A later start can
    replace it, so the line says to copy it elsewhere before reading it.
    Marked only once every copy is made, so a start that fails to make one
    tries again.
    """
    for _, source, destination in part.moves:
        try:
            copy = _set_aside(source, destination.parent, uid)
        except Exception as e:
            record.fail()
            logger.warning(
                "left the cache at %s, because %s, but could not copy it to %s (%s); the next "
                "start tries again",
                _shown(source),
                part.reason,
                config.SHOWN_DATA_DIR,
                type(e).__name__,
            )
            return
        logger.warning(
            "left the cache at %s, because %s; a copy is at %s",
            _shown(source),
            part.reason,
            f"{config.SHOWN_DATA_DIR}/{copy.name}",
        )
        logger.warning(
            "to read that account's data, first copy that file elsewhere, since a later start "
            "can replace it"
        )
        logger.warning(
            "then name your copy in %s, and set %s to a folder signed in to that account",
            config.DB_PATH_VARIABLE,
            config.CONFIG_DIR_VARIABLE,
        )
    record.settle(part, {})


def _unreadable(part, uid, record):
    """Leave an old cache SQLite cannot read where it is, with a copy, and mark it dealt with.

    It is not looked at again, so the copy, which outlives the environment it
    is in, is made first, byte for byte, since SQLite would refuse it again.
    A start that cannot make the copy tries again.
    """
    _, source, destination = part.moves[0]
    try:
        copy = _set_aside(source, destination.parent, uid, through_sqlite=False)
    except Exception as e:
        record.fail()
        logger.warning(
            "could not read the cache at %s, nor copy it to %s (%s); it stays there and the "
            "next start tries again",
            _shown(source),
            config.SHOWN_DATA_DIR,
            type(e).__name__,
        )
        return
    logger.warning(
        "could not read the cache at %s, so it stays there; a copy is at %s, kept in case "
        "it can be read some other way",
        _shown(source),
        f"{config.SHOWN_DATA_DIR}/{copy.name}",
    )
    record.settle(part, {})


def _refused_cache(part, uid, record):
    """Say why an old cache is refused and how to deal with it, and keep a copy while it waits.

    The line names the old cache in full, in `~` form where it can, since the
    user has to find it to deal with it. A uv cache prune can remove the
    environment it is in before the reason goes away. The copy is made byte
    for byte, never through SQLite, since the file may have been planted, and
    only from a regular file this user owns, opened without following a
    link; an unchanged one is not copied again. Recorded, so each start looks
    at it again and says why, with the old cache's stamp from just before the
    copy, so the copy is removed once a later start brings the old cache
    across at that stamp. Whatever the copy holds, the new cache then holds
    the old cache as it stood at that stamp.
    """
    copy = None
    try:
        before = config.db_stamp(part.left)
        copy = _set_aside(part.left, part.marker.parent, uid, through_sqlite=False)
        record.copied[part.left] = before
    except Exception:
        pass
    kept = "" if copy is None else f"; a copy is kept at {config.SHOWN_DATA_DIR}/{copy.name}"
    logger.warning("left the cache at %s, because %s%s", _named(part.left), part.reason, kept)
    for line in way_out(part.name, part.reason):
        logger.warning(line)
    record.settle(part, {part.left: ()})


def way_out(name, reason):
    """The lines that tell the user how to bring a refused part across, by its reason.

    A link, or a file of another kind, stays refused whoever owns it: only the
    real file in its place, or the variable set to the real file, clears it.
    Any other reason is an owner or a mode, which the user can change.
    """
    restart = "quit every MCP client and start them again"
    wrong_kind = reason in (config.IS_A_LINK, config.NOT_A_FILE)
    if name == "cache" and wrong_kind:
        return [
            f"to bring it across, put the real file in that one's place, then {restart}",
            f"or set {config.DB_PATH_VARIABLE} to the real file, which stops the move; if you "
            "do not trust it, leave it there",
        ]
    if name == "cache":
        return [
            "to bring it across, make it and its folder your own and writable by you alone",
            f"after that, {restart}; if you do not trust it, leave it there",
        ]
    if wrong_kind:
        return [
            "to bring it across, replace the linked files in that folder with the real ones, "
            f"then {restart}",
            f"or set {config.CONFIG_DIR_VARIABLE} to a folder that holds the real files under "
            "their usual names, bosch_tokens.json and bosch_config.json, which stops the move; "
            "or sign in afresh with bosch-flow-mcp auth",
        ]
    return [
        "to bring it across, make those files and their folder your own and writable by you alone",
        f"after that, {restart}; or sign in afresh with bosch-flow-mcp auth",
    ]


def _aside_name(source):
    """The hidden name an old cache's copy is kept under, from the old cache's path."""
    return f"{ASIDE_PREFIX}{hashlib.sha256(os.fsencode(source)).hexdigest()[:16]}.db"


def _set_aside(source, folder, uid, through_sqlite=True):
    """Copy an old cache to its hidden name in `folder`, replacing an earlier copy; the path.

    The name comes from the old cache's path, so a later start replaces its
    own copy rather than adding one. Copied through SQLite, as a move copies,
    and byte for byte where SQLite cannot read it or `through_sqlite` is
    false. A byte copy as large as the old cache and no older is current, and
    left as it is.
    """
    config.make_private_dir(folder)
    copy = folder / _aside_name(source)
    fd, info = _opened(source, uid)
    os.close(fd)
    if not through_sqlite and os.path.isfile(copy) and not os.path.islink(copy):
        held = os.stat(copy)
        if held.st_size == info.st_size and held.st_mtime_ns >= info.st_mtime_ns:
            return copy
    descriptor, temp = tempfile.mkstemp(dir=folder, prefix=ASIDE_PREFIX, suffix=".tmp")
    try:
        os.close(descriptor)
        try:
            if not through_sqlite:
                raise SourceUnreadable
            _backup(source, info.st_ino, temp)
        except SourceUnreadable:
            _copy_bytes(source, temp, uid)
        os.replace(temp, copy)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    return copy


def _copy_bytes(source, temp, uid):
    """Copy a regular file this user owns into `temp`, byte for byte, and sync it."""
    fd, _ = _opened(source, uid)
    with os.fdopen(fd, "rb") as handle:
        out = os.open(temp, os.O_WRONLY | os.O_TRUNC | _BINARY)
        with os.fdopen(out, "wb") as copied:
            shutil.copyfileobj(handle, copied)
            copied.flush()
            os.fsync(copied.fileno())


def _sync_folder(folder):
    """Make the new names durable before any old file goes, where the filesystem can.

    Windows cannot open a folder, and some filesystems refuse to sync one.
    """
    if sys.platform == "win32":
        return
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in _FOLDER_SYNC_UNSUPPORTED:
            raise
    finally:
        os.close(fd)


def _remove(placed):
    """Take back the copies this run placed, where the destination still holds their inode.

    A copy placed by a hard link is still held by its temporary name, so its
    inode number cannot be given to a file created meanwhile. A copy made
    where hard links are refused is known by its inode number alone.
    """
    for _, _, destination, _, inode, _ in placed:
        with contextlib.suppress(OSError):
            if os.lstat(destination).st_ino == inode:
                os.unlink(destination)


def _mark(part):
    """Write the sign-in's marker."""
    try:
        config.make_private_dir(part.marker.parent)
        flags = os.O_WRONLY | os.O_CREAT | _NOFOLLOW
        os.close(os.open(part.marker, flags, 0o600))
    except Exception as e:
        logger.warning(
            "could not record that the %s was dealt with (%s)", part.name, type(e).__name__
        )


class _Record:
    """What a start's cache parts did, written to the cache's marker once they are all done.

    Each old cache is a part of its own, and the record is updated, not
    replaced: a part that settles drops its own sources and adds those it
    kept, with the stamp each was merged at, or an empty stamp for a refused
    one, which the next start looks at again. A source gone since, or now the
    link a retire leaves, is dropped too. Where any cache part failed and no
    marker exists yet, none is written, so the next start looks at every old
    cache again rather than only at those this start recorded. Where one
    exists, a failed part's entry stays as it was.

    It also holds the stamp each refused cache had when its copy was made.
    Once a start brings that old cache across at that same stamp, the copy
    holds nothing the new cache lacks, so it is removed. A copy whose old
    cache changed since, or was never brought across, stays.
    """

    def __init__(self):
        self.marker = None
        self.drop, self.keep = set(), {}
        self.copied, self.brought = {}, {}
        self.failed = False

    def settle(self, part, kept, brought=None):
        self.marker = part.marker
        self.drop.update(source for _, source, _ in part.moves)
        self.keep.update(kept)
        self.brought.update(brought or {})

    def fail(self):
        self.failed = True

    def write(self):
        """Replace the marker in one step, so a start reads the old record or the new one.

        A copy brought across is removed only once the record that forgets it
        is in place, so a start killed between the two leaves the copy.
        """
        if self.marker is None or (self.failed and not os.path.lexists(self.marker)):
            return
        folder = self.marker.parent
        destination = folder / Path(config.SHOWN_DB_PATH).name
        held = config.read_record(self.marker) if os.path.lexists(self.marker) else None
        entries, copies = held or ({}, {})
        for source in self.drop:
            entries.pop(source, None)
        entries.update(self.keep)
        copies.update(self.copied)
        spent = [s for s, stamp in self.brought.items() if copies.get(s) == stamp]
        for source in spent:
            del copies[source]
        record = {
            "kept": [
                [str(source), list(stamp)]
                for source, stamp in entries.items()
                if os.path.lexists(source)
                and not (
                    os.path.islink(source)
                    and os.path.realpath(source) == os.path.realpath(destination)
                )
            ],
            "copies": [
                [str(source), list(stamp)]
                for source, stamp in copies.items()
                if os.path.lexists(folder / _aside_name(source))
            ],
        }
        temp = None
        try:
            config.make_private_dir(self.marker.parent)
            descriptor, temp = tempfile.mkstemp(dir=self.marker.parent, prefix=f"{MARKER_PREFIX}.")
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(record, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.marker)
            temp = None
        except Exception as e:
            logger.warning("could not record that the cache was dealt with (%s)", type(e).__name__)
            return
        finally:
            if temp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(temp)
        for source in spent:
            with contextlib.suppress(OSError):
                os.unlink(folder / _aside_name(source))


def _opened(source, uid):
    """Open a source without following a link, and check what was opened.

    The planner checked the path; this checks the file actually read, so a
    link swapped in after planning is not followed. Opened without blocking,
    since opening a pipe for reading waits for a writer.
    """
    fd = os.open(source, os.O_RDONLY | _NOFOLLOW | _NONBLOCK | _BINARY)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or (uid is not None and info.st_uid != uid):
        os.close(fd)
        raise MoveAbandoned
    return fd, info


@contextlib.contextmanager
def _held(path, follow=False):
    """A descriptor on a database, opened before any connection to it and closed after.

    On POSIX a lock belongs to the process, file by file, and closing any
    descriptor on a file drops every lock the process holds on it, SQLite's
    included. So a stamp read, or a chmod made, while a connection holds a
    lock goes through one of these. Opened without blocking, and without
    following a link unless `follow`, so a link swapped in for an old cache
    is refused before SQLite opens the file it names.
    """
    fd = os.open(path, os.O_RDONLY | (0 if follow else _NOFOLLOW) | _NONBLOCK | _BINARY)
    try:
        yield fd
    finally:
        os.close(fd)


def _stamp_held(fd, path):
    """The stamp of the database open on `fd`, or None where `path` no longer names it.

    The path is looked at with lstat, never an open, so a link or another file
    swapped in since `fd` was opened reads as a change: an lstat of a link is
    the link's own inode.
    """
    if _identity(os.lstat(path)) != _identity(os.fstat(fd)):
        return None
    return config.stamp_through(fd)


def _copy(kind, source, destination, uid):
    """Copy `source` to `destination`.

    Returns the source's stamp as copied, the inode this run created at
    `destination` and the temporary name still linked to the copy, which the
    caller removes, or None if a file is already at the destination and is
    kept. A copy made where hard links are refused is a file of its own, so
    its temporary name is removed at once and None is returned for it.
    """
    fd, info = _opened(source, uid)
    if kind == "db":
        os.close(fd)
    else:
        with os.fdopen(fd, "rb") as handle:
            data = handle.read()
    descriptor, temp = tempfile.mkstemp(dir=destination.parent, prefix=f".{destination.name}.")
    try:
        if kind == "db":
            try:
                inode = os.fstat(descriptor).st_ino
            finally:
                os.close(descriptor)
            copied = _backup(source, info.st_ino, temp)
        else:
            copied = config.stamp(info)
            with os.fdopen(descriptor, "wb") as handle:
                inode = os.fstat(descriptor).st_ino
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        placed = _place(temp, inode, destination)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    if placed is None:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        return None
    if placed != inode:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        temp = None
    return copied, placed, temp


def _make_private(fd, uid):
    """Make a cache merged into 0600, as a moved file is, through `fd`, which `_merge` holds.

    `get_db` created it with the umask's mode. Changed only if it is a regular
    file this user owns; a filesystem that refuses the chmod leaves it so.
    """
    if uid is None:
        return
    try:
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_uid == uid:
            os.fchmod(fd, 0o600)
    except OSError as e:
        if e.errno not in _CHMOD_UNSUPPORTED:
            raise


def _identity(info):
    return info.st_dev, info.st_ino


def _columns(conn, schema, table):
    """The column names of `schema.table`, empty if it has no such table."""
    return [row[1] for row in conn.execute(f'PRAGMA "{schema}".table_info("{table}")')]


def _open_cache(destination):
    """The new cache, opened and locked for a merge, or CacheUnreadable.

    Its write lock is taken first, with BEGIN IMMEDIATE under the busy
    timeout: attaching the old cache before it fails to commit while anything
    reads the old file. `mode=rw`, so a cache removed meanwhile is not created
    afresh. A busy cache is an ordinary failure, for the next start to try
    again.
    """
    uri = f"file:{quote(os.fsencode(destination))}?mode=rw"
    target = sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS, isolation_level=None)
    try:
        target.execute("BEGIN IMMEDIATE")
        if not all(_columns(target, "main", table) for table in _MERGED):
            raise CacheUnreadable
    except sqlite3.OperationalError:
        target.close()
        raise
    except sqlite3.DatabaseError:
        target.close()
        raise CacheUnreadable from None
    except BaseException:
        target.close()
        raise
    return target


def _merge(source, destination, uid):
    """Add the old cache's history rows that the new cache lacks, in one transaction.

    Returns the old cache's stamp, read under its read lock, which the merge
    holds until it commits. The old cache is attached by URI with `mode=rw`,
    so one removed meanwhile is not created empty, and checked with
    `quick_check` before anything is read from it. `id` is never copied, so
    an old row is added under a new id; a row the new cache already holds
    by its key, as `_MERGED` reads it, is not added, so the new cache's row
    stays. A table the old cache lacks is skipped; a column it has that the
    new cache lacks stops the merge, since that column's values would go
    with the old file. Anything but a regular file at the destination is
    refused before SQLite opens it, since SQLite would wait on a pipe for a
    writer. The descriptors the stamp and the chmod go through are opened
    before the connection and closed after it, so neither drops a lock it
    holds.
    """
    fd, info = _opened(source, uid)
    os.close(fd)
    if _identity(os.stat(destination)) == _identity(info):
        raise MoveAbandoned
    if not stat.S_ISREG(os.stat(destination).st_mode):
        raise CacheUnreadable
    with _held(source) as old_fd, _held(destination, follow=True) as new_fd:
        target = _open_cache(destination)
        try:
            old = f"file:{quote(os.fsencode(source))}?mode=rw"
            _checked_old(target, "old", attach=old)
            stamp = _stamp_held(old_fd, source)
            if stamp is None or stamp[0] != info.st_ino:
                raise MoveAbandoned
            for table, same in _MERGED.items():
                old_columns = _columns(target, "old", table)
                new_columns = _columns(target, "main", table)
                if set(old_columns) - set(new_columns):
                    raise MoveAbandoned
                columns = [c for c in new_columns if c != "id" and c in old_columns]
                if columns:
                    names = ", ".join(f'"{c}"' for c in columns)
                    picked = ", ".join(f'o."{c}"' for c in columns)
                    target.execute(
                        f'INSERT INTO main."{table}" ({names}) SELECT {picked} '
                        f'FROM old."{table}" AS o '
                        f'WHERE NOT EXISTS (SELECT 1 FROM main."{table}" AS m WHERE {same})'
                    )
            _make_private(new_fd, uid)
            target.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                target.execute("ROLLBACK")
            raise
        finally:
            target.close()
    return stamp


def _checked_old(conn, schema, attach=None):
    """Attach the old cache as `schema` if `attach` names it, and run `quick_check` on it.

    A busy, locked or missing database is an ordinary failure, for the next
    start to try again; anything else SQLite refuses, or a check that finds
    damage, raises SourceUnreadable.
    """
    try:
        if attach is not None:
            conn.execute(f'ATTACH ? AS "{schema}"', (attach,))
        result = conn.execute(f'PRAGMA "{schema}".quick_check').fetchone()[0]
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError:
        raise SourceUnreadable from None
    if result != "ok":
        raise SourceUnreadable


@contextlib.contextmanager
def _reading(source, inode):
    """A connection holding the old database's read lock, and the database's stamp.

    `mode=rw` so a database that vanished meanwhile is not created afresh. The
    lock is taken first, under a busy timeout, because `backup()` waits without
    limit on a database another process has locked; SQLite rolls back a hot
    journal as it takes it, and the old cache must pass `quick_check`. SQLite
    opens the path, not the checked descriptor, so the inode is compared under
    the lock: that catches a swap that lasts. The stamp's descriptor outlives
    the connection, so the lock holds to the copy's end.
    """
    with _held(source) as fd:
        uri = f"file:{quote(os.fsencode(source))}?mode=rw"
        reader = sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS, isolation_level=None)
        try:
            reader.execute("BEGIN")
            _checked_old(reader, "main")
            stamp = _stamp_held(fd, source)
            if stamp is None or stamp[0] != inode:
                raise MoveAbandoned
            yield reader, stamp
        finally:
            reader.close()


def _backup(source, inode, temp):
    """Copy a database into a new file through SQLite, which syncs it. Returns the stamp.

    The target is a temporary file this start just made, which nothing else
    opens, so `backup()` never waits on it.
    """
    with _reading(source, inode) as (reader, stamp):
        writer = sqlite3.connect(temp)
        try:
            reader.backup(writer)
        finally:
            writer.close()
        return stamp


def _place(temp, inode, destination):
    """Give `temp`'s contents the name `destination`, unless something has it already.

    Returns the inode now at `destination`, or None if the name was taken. A
    hard link names the finished file in one step and fails if the name is
    taken. Where hard links are refused, an exclusive create does the same
    with a copy; a copy that fails part-way is removed, since it is ours.
    """
    try:
        os.link(temp, destination)
        return inode
    except FileExistsError:
        return None
    except OSError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY
    try:
        fd = os.open(destination, flags, 0o600)
    except FileExistsError:
        return None
    try:
        created = os.fstat(fd).st_ino
        with os.fdopen(fd, "wb") as handle, open(temp, "rb") as copied:
            shutil.copyfileobj(copied, handle)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(destination)
        raise
    return created


def _link_in_place(source, destination):
    """Replace `source` with a link to `destination` in one step."""
    link = source.with_name(f".{source.name}.{secrets.token_hex(8)}")
    os.symlink(destination, link)
    try:
        os.replace(link, source)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(link)
        raise


def _retire_cache(source, destination, merged):
    """Replace the old cache with a link to the new one; True if it was.

    On POSIX, under the old cache's write lock, and only while its stamp is
    still the one the merge or copy carried, so no row written to it since is
    lost. An older release still running from that environment then opens the
    new cache through the link, and SQLite puts the journal beside the file a
    link names, not beside the link. A write it had under way on the old file
    is refused by SQLite once the path names another file, rather than lost.
    Otherwise the old file is kept, and the line says why and the way out; a
    later start merges it again if it changed. On Windows, where a link needs
    a privilege, it is always kept, and that alone is not reported. The
    stamp's descriptor outlives the connection, so the lock holds until the
    link is in place.
    """
    if not config._LINKS_OLD_CACHE:
        return False
    uri = f"file:{quote(os.fsencode(source))}?mode=rw"
    with contextlib.ExitStack() as held:
        try:
            fd = held.enter_context(_held(source))
            conn = sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS, isolation_level=None)
        except Exception as e:
            _kept(source, f"it could not be opened ({type(e).__name__})")
            return False
        held.callback(conn.close)
        try:
            conn.execute("BEGIN IMMEDIATE")
            if _stamp_held(fd, source) != merged:
                _kept(source, "it changed after it was merged")
                return False
            _link_in_place(source, destination)
            return True
        except sqlite3.OperationalError:
            _kept(source, "another process is writing to it")
            return False
        except Exception as e:
            _kept(source, f"it could not be replaced by a link ({type(e).__name__})")
            return False


def _kept(source, reason):
    logger.warning(
        "brought the cache across, but left the old file at %s, because %s; a later start "
        "brings across anything added to it",
        _shown(source),
        reason,
    )


def _retire(kind, source, destination):
    """Deal with the client config or the token file once its copy is in place.

    On POSIX each is replaced by a link to its new copy, so an older release
    still running from that environment, which reads both through their old
    paths and saves the token through its link, keeps its sign-in.
    """
    try:
        if sys.platform != "win32":
            _link_in_place(source, destination)
        else:
            os.unlink(source)
    except Exception as e:
        logger.warning(
            "moved the %s, but could not take it out of the previous install's location (%s)",
            _WHAT[kind],
            type(e).__name__,
        )
