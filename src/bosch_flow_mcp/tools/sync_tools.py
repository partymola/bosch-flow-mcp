"""Sync tool: fetch data from Bosch APIs and store in local SQLite cache."""

import contextlib
import logging
from datetime import datetime, timezone

import anyio

from .. import api, auth, db
from ..config import (
    BES3_BIKE,
    BES3_BIKES,
    BES3_CAPACITY_TESTERS,
    BES3_REGISTRATIONS,
    BES3_SERVICE_RECORDS,
    BES3_SW_UPDATES,
    DATA_ACT_API_BASE,
    MOBILE_API_BASE,
    MOBILE_BIKE_PROFILE_LIST,
    MOBILE_BIKE_PROFILE_V2,
)
from ..helpers import format_response, require_auth
from ..mcp_instance import mcp

logger = logging.getLogger(__name__)

# Data types only the EU Data Act API serves; the standard app (one-bike-app) API
# has no equivalent endpoint, so these are skipped (not silently 0) on that client.
DATA_ACT_ONLY = frozenset({"service", "software_updates", "capacity"})

REQUIRES_EUDA_MSG = (
    "Requires the EU Data Act API. Register a euda client at "
    "portal.bosch-ebike.com/data-act; not available with the standard app sign-in."
)
EUDA_EMPTY_MSG = (
    "The EU Data Act API returned no bikes. If your Bosch account is registered "
    "outside the EU, the Data Act API shares no data for it. Move bosch_config.json "
    "out of the config folder that holds your sign-in (see Configuration in the README), "
    "and keep it in case you need it again. Then run `bosch-flow-mcp auth` to use the "
    "standard app sign-in, which works for any account."
)
# Fixed text, because sync_log keeps these and empty_data_note serves them
# back to the model. An exception's own message names the request path, which
# for capacity carries a part number and a battery serial.
AUTH_FAILED_MSG = "Bosch rejected the stored credentials. Run: bosch-flow-mcp auth"
RATE_LIMITED_MSG = "Bosch is rate limiting this client. It resumes on the next sync."
API_FAILED_MSG = "Bosch could not answer this request."
# The ids are read from the cache, not from the exception, and the tools return them anyway.
BIKES_REFUSED_MSG = (
    "Skipped bikes Bosch refused access to (403): {}. "
    "Any data shown for them is from an earlier sync."
)


# ---------------------------------------------------------------------------
# Individual sync functions
# ---------------------------------------------------------------------------


UNREADABLE_BIKE_LIST_MSG = "The bike list answer could not be read."
# Stands for an `attributes` that is not an object: no list, so it raises
# unless another value holds bikes, and never reads as an empty list.
_NOT_A_BIKE_LIST = object()


def _bike_id(bike) -> str | None:
    if not isinstance(bike, dict):
        return None
    for key in ("id", "bikeId"):
        value = bike.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _bikes_in(response) -> list | None:
    """The bikes a bike list answer holds, or None if it is not a bike list at all.

    A bike list none of whose entries can be read raises: as no bikes it would
    read as the non-EU trap, whose remedy is moving the config aside.
    """
    if isinstance(response, list):
        bikes = response
    elif not isinstance(response, dict):
        return None
    else:
        data = response.get("data")
        # v1 mobile API wraps in {"data": {"attributes": {"bikes": [...]}}}
        if isinstance(data, dict):
            attrs = data.get("attributes", data)
            data = attrs.get("bikes") if isinstance(attrs, dict) else _NOT_A_BIKE_LIST
        lists = [found for found in (response.get("bikes"), data) if found is not None]
        bikes = next((found for found in lists if isinstance(found, list) and found), None)
        if bikes is None:
            if any(not isinstance(found, list) for found in lists):
                raise api.BoschAPIError(UNREADABLE_BIKE_LIST_MSG)
            if response.get("error") or response.get("errors"):
                return None
            # Single bike response - wrap in list
            if not lists and ("id" in response or "bikeId" in response):
                bikes = [response]
            else:
                return [] if not response or lists else None
    readable = [bike for bike in bikes if _bike_id(bike)]
    if bikes and not readable:
        raise api.BoschAPIError(UNREADABLE_BIKE_LIST_MSG)
    return readable


def _sync_bikes(conn, is_euda: bool, refused: list[str] | None = None) -> int:
    """Fetch all bikes from the API matching the active client.

    euda token -> Data Act API; one-bike-app token -> mobile app API. The two are
    not interchangeable (each 403s on the other host), so we route, not fall back.
    """
    if is_euda:
        response = api.get(BES3_BIKES, base=DATA_ACT_API_BASE)
    else:
        response = api.get(MOBILE_BIKE_PROFILE_LIST)

    bikes = _bikes_in(response)
    if bikes is None:
        # api.get gives None for a 404 and {} for an empty body. On a euda token no
        # bikes reads as the non-EU trap, whose remedy is moving the config aside.
        if is_euda:
            raise api.BoschAPIError("The bike list answer was not a bike list.")
        return 0

    count = 0
    for bike in bikes:
        bike_id = _bike_id(bike)
        attrs = bike.get("attributes")  # v1 has attributes wrapper, v2 is flat
        if not isinstance(attrs, dict):
            attrs = bike
        db.save_bike(
            conn,
            bike_id,
            {
                "name": attrs.get("name") or attrs.get("brandName", ""),
                "brand_name": attrs.get("brandName"),
                "frame_number": attrs.get("frameNumber"),
                "raw": bike,
            },
        )
        count += 1

    conn.commit()
    return count


def _ask_per_bike(conn, path: str, base: str, refused: list[str]):
    """Yield (bike_id, answer) for each cached bike, with its id put into `path`.

    A bike Bosch answers 403 for, as one no longer on the account, is added to
    `refused` and skipped. A 403 for every bike is the sign-in's, so it is raised.
    """
    bike_rows = db.query_bikes(conn)
    for bike_row in bike_rows:
        bike_id = bike_row["bike_id"]
        try:
            response = api.get(path.format(bike_id=bike_id), base=base)
        except api.BoschForbiddenError:
            refused.append(bike_id)
            if len(refused) == len(bike_rows):
                raise
            continue
        yield bike_id, response


def _bike_profiles(conn, is_euda: bool, refused: list[str]):
    """Yield (bike_id, profile answer) for each bike, routed by the active client."""
    if not db.query_bikes(conn):
        # No bikes synced yet - try to fetch them first
        _sync_bikes(conn, is_euda)
    if is_euda:
        return _ask_per_bike(conn, BES3_BIKE, DATA_ACT_API_BASE, refused)
    return _ask_per_bike(conn, MOBILE_BIKE_PROFILE_V2, MOBILE_API_BASE, refused)


def _sync_batteries(conn, is_euda: bool, refused: list[str]) -> int:
    """Snapshot current battery state for all bikes, routed by the active client."""
    now = datetime.now(timezone.utc).isoformat()
    fetched: list[tuple[str, dict]] = []
    # Saved only once every request is made, since the first save takes the write
    # lock. In a finally, so a later bike's failure keeps the bikes before it.
    try:
        for bike_id, response in _bike_profiles(conn, is_euda, refused):
            if not response:
                continue

            # Both APIs may use flat or nested attributes
            attrs = response.get("attributes") or response
            batteries = attrs.get("batteries") or []
            for battery in batteries:
                # Derive a stable battery_id from part/serial or product name
                serial = battery.get("serialNumber") or ""
                part = battery.get("partNumber") or ""
                battery["battery_id"] = (
                    f"{part}_{serial}"
                    if (part or serial)
                    else battery.get("productName", "battery")
                )
            # Whole or not at all: a bike's latest rows are read as all its batteries.
            fetched += [(bike_id, battery) for battery in batteries]
    finally:
        for bike_id, battery in fetched:
            db.save_battery_snapshot(conn, bike_id, battery, now)

    conn.commit()
    return len(fetched)


# Singleton component sections in the mobile bike profile (one object each, vs the
# "batteries" list). antiLockBrakeSystem is null on bikes without ABS.
_MOBILE_COMPONENT_SECTIONS = (
    "driveUnit",
    "connectedModule",
    "headUnit",
    "remoteControl",
    "antiLockBrakeSystem",
)


def _is_real_component(obj) -> bool:
    """True if a profile section actually describes a component (not null/empty)."""
    return isinstance(obj, dict) and bool(
        obj.get("partNumber") or obj.get("serialNumber") or obj.get("productName")
    )


def _collect_components_euda() -> dict[str, list[tuple[str, dict]]]:
    """Map bike_id -> [(component_type, raw)] from the Data Act registrations endpoint."""
    response = api.get(BES3_REGISTRATIONS, base=DATA_ACT_API_BASE)
    result: dict[str, list[tuple[str, dict]]] = {}
    if not response:
        return result

    registrations = response if isinstance(response, list) else response.get("registrations", [])
    if not registrations and isinstance(response, dict):
        registrations = response.get("data", [])

    for reg in registrations:
        bike_id = reg.get("bikeId") or reg.get("bike_id")
        if not bike_id:
            continue
        comps = result.setdefault(bike_id, [])
        for comp in reg.get("components") or []:
            if not isinstance(comp, dict):
                continue
            component_type = (
                comp.get("componentType") or comp.get("type") or comp.get("productGroup", "unknown")
            )
            comps.append((component_type, comp))
        # Some registrations carry bike-level component objects directly.
        for key in ("driveUnit", "battery", "display", "connectedModule", "remoteControl"):
            if isinstance(reg.get(key), dict):
                comps.append((key, reg[key]))
    return result


def _collect_components_mobile(
    conn, is_euda: bool, refused: list[str]
) -> dict[str, list[tuple[str, dict]]]:
    """Map bike_id -> [(component_type, raw)] from each bike's mobile /v2 profile.

    The mobile bike profile carries every component inline (batteries, drive unit,
    ConnectModule, head unit, remote, ABS) with part/serial/firmware - so a standard
    app sign-in gets the same component data the Data Act registrations would.
    """
    result: dict[str, list[tuple[str, dict]]] = {}
    for bike_id, response in _bike_profiles(conn, is_euda, refused):
        if not isinstance(response, dict):
            continue
        attrs = response.get("attributes", response)
        if not isinstance(attrs, dict):
            continue
        comps: list[tuple[str, dict]] = []
        for batt in attrs.get("batteries") or []:
            if _is_real_component(batt):
                comps.append(("battery", batt))
        for key in _MOBILE_COMPONENT_SECTIONS:
            section = attrs.get(key)
            # Normally a single object; tolerate a list defensively.
            candidates = section if isinstance(section, list) else [section]
            for item in candidates:
                if _is_real_component(item):
                    comps.append((key, item))
        if comps:
            result[bike_id] = comps
    return result


def _sync_components(conn, is_euda: bool, refused: list[str]) -> int:
    """Sync component registrations, routed by the active client.

    Components are current-state: each bike's set is replaced (not accumulated) so a
    switch between the euda and one-bike-app clients does not leave a stale union.
    """
    if is_euda:
        bike_components = _collect_components_euda()
    else:
        bike_components = _collect_components_mobile(conn, is_euda, refused)

    count = 0
    for bike_id, comps in bike_components.items():
        if not comps:
            continue
        db.delete_components_for_bike(conn, bike_id)
        for component_type, raw in comps:
            db.save_component(conn, bike_id, component_type, raw)
            count += 1

    conn.commit()
    return count


def _sync_service(conn, is_euda: bool, refused: list[str]) -> int:
    """Fetch service book records for all bikes (Data Act only; euda-gated)."""
    count = 0
    path = BES3_SERVICE_RECORDS + "?bikeId={bike_id}"
    for bike_id, response in _ask_per_bike(conn, path, DATA_ACT_API_BASE, refused):
        if not response:
            continue
        records = response if isinstance(response, list) else response.get("serviceRecords", [])
        if not records and isinstance(response, dict):
            records = response.get("data", [])
        for record in records:
            db.save_service_record(conn, bike_id, record)
            count += 1
    conn.commit()
    return count


def _sync_software_updates(conn, is_euda: bool, refused: list[str]) -> int:
    """Fetch software update history for all bikes (Data Act only; euda-gated)."""
    count = 0
    # Paginate: fetch up to 100 records
    path = BES3_SW_UPDATES + "?bikeId={bike_id}&limit=100&offset=0"
    for bike_id, response in _ask_per_bike(conn, path, DATA_ACT_API_BASE, refused):
        if not response:
            continue
        updates = (
            response if isinstance(response, list) else response.get("installationReports", [])
        )
        if not updates and isinstance(response, dict):
            updates = response.get("data", [])
        for update in updates:
            db.save_software_update(conn, bike_id, update)
            count += 1
    conn.commit()
    return count


def _battery_components(conn) -> list[dict]:
    """Every cached battery, however it is spelled, since Bosch owns these values."""
    spellings = [t for t in db.component_types(conn) if t.casefold() in ("battery", "batteries")]
    return db.query_components(conn, bike_id=None, component_type=spellings)


def _test_date(test: dict) -> str | None:
    """The first date in text or as a number; anything else cannot be stored as one."""
    for key in ("testDate", "date"):
        value = test.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return None


def _tests_in(response) -> list[dict]:
    """The capacity tests a tester answer holds."""
    if isinstance(response, dict):
        held = [response[key] for key in ("capacityTests", "data") if key in response]
        tests = next((value for value in held if isinstance(value, list) and value), None)
        if tests is not None:
            response = tests
        else:
            # An object counts as a test only if it has a date, since an
            # envelope holding no test would otherwise be stored as one.
            bare = next((value for value in held if isinstance(value, dict)), None)
            if bare is None and not held:
                bare = response
            response = [bare] if bare is not None and _test_date(bare) else []
    if not isinstance(response, list):
        return []
    return [test for test in response if isinstance(test, dict)]


def _sync_capacity(conn, is_euda: bool, refused: list[str]) -> int:
    """Fetch battery capacity tester data for all battery components (Data Act only)."""
    battery_comps = _battery_components(conn)
    if not battery_comps:
        # With none cached, 0 records would settle as ok even if the components failed.
        _sync_components(conn, is_euda, refused)
        battery_comps = _battery_components(conn)

    count = 0
    seen = set()
    for comp in battery_comps:
        part = comp.get("part_number")
        serial = comp.get("serial_number")
        if not part or not serial:
            continue
        key = (part, serial)
        if key in seen:
            continue
        seen.add(key)

        response = api.get(
            f"{BES3_CAPACITY_TESTERS}?partNumber={part}&serialNumber={serial}",
            base=DATA_ACT_API_BASE,
        )
        if not response:
            continue
        for test in _tests_in(response):
            db.save_capacity_test(conn, part, serial, _test_date(test), test)
            count += 1

    conn.commit()
    return count


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

# Order saves requests: bikes first, because the types that need bike IDs read what
# it stores, and components before capacity, which reads battery part/serial from it.
_SYNC_DISPATCH = {
    "bikes": _sync_bikes,
    "batteries": _sync_batteries,
    "components": _sync_components,
    "service": _sync_service,
    "software_updates": _sync_software_updates,
    "capacity": _sync_capacity,
}

_ALL_TYPES = list(_SYNC_DISPATCH)


def _write_row(conn, dtype: str, status: str, records: int = 0, note: str = "") -> None:
    """Write the row, and never let writing it end the run.

    A locked database, as with a CLI sync alongside an MCP session, raises here.
    A type that finished has already committed its data, so its result is left
    as it stands. After a failure part-way through a type, this row's commit is
    what persists an earlier bike's data, and the rollback discards it if the
    row cannot be written. A refused commit leaves the write lock held, which
    the rollback releases.
    """
    try:
        db.log_sync(conn, dtype, status, records, note)
    except Exception as e:
        logger.error("Could not record the sync of %s (%s)", dtype, type(e).__name__)
        with contextlib.suppress(Exception):
            conn.rollback()


def _record_failure(
    conn, dtype: str, status: str, code: str, note: str, row_status: str = "error"
) -> dict:
    """Write the failure's row and build its result.

    row_status is what lands in sync_log and defaults to "error", which is
    not in _SETTLED_SYNC_STATUSES, so auto-sync retries on the next read. The
    caller's own status can be finer-grained than that.
    """
    _write_row(conn, dtype, row_status, note=note)
    return {"status": status, "records": 0, "code": code, "message": note}


def run_sync(data_types: list[str]) -> dict:
    """Run sync outside MCP context (for CLI/auto-sync use). Returns a per-type dict.

    Each request is routed by the active token's client (auth.token_is_euda): a euda
    token uses the EU Data Act API, the one-bike-app token uses the mobile app API.
    Per-type result: {"status", "records"} always, plus {"code", "message"} when not
    "ok", or when "ok" but a bike Bosch refused was skipped. Statuses: ok | empty
    (euda non-EU trap) | unavailable (Data-Act-only on the app client) | error |
    auth_error | rate_limited - never a silent 0.
    """
    results: dict[str, dict] = {}
    is_euda = auth.token_is_euda()

    with contextlib.closing(db.get_db()) as conn:
        for dtype in data_types:
            sync_fn = _SYNC_DISPATCH.get(dtype)
            if sync_fn is None:
                results[dtype] = {
                    "status": "error",
                    "records": 0,
                    "code": "unknown_type",
                    "message": f"Unknown type: {dtype}",
                }
                continue

            # Data-Act-only type on a non-euda client: skip the doomed call, say why.
            if dtype in DATA_ACT_ONLY and not is_euda:
                _write_row(conn, dtype, "unavailable", note=REQUIRES_EUDA_MSG)
                results[dtype] = {
                    "status": "unavailable",
                    "records": 0,
                    "code": "requires_euda",
                    "message": REQUIRES_EUDA_MSG,
                }
                continue

            refused: list[str] = []
            try:
                # These ask per bike, and would settle as ok with none even if the list failed.
                if dtype in ("service", "software_updates") and not db.query_bikes(conn):
                    _sync_bikes(conn, is_euda)
                count = sync_fn(conn, is_euda, refused)
                # A euda token with no bikes is the non-EU trap, whichever tool asked first.
                euda_empty = count == 0 and is_euda and not db.query_bikes(conn)
                # These do not need the list, so only now can it say why they found nothing.
                if euda_empty and dtype in ("components", "capacity"):
                    _sync_bikes(conn, is_euda)
                    euda_empty = not db.query_bikes(conn)
            except api.BoschAuthError:
                # A dead token is the failure that will not clear itself, so
                # it is the one worth finding later.
                results[dtype] = _record_failure(
                    conn, dtype, "auth_error", "auth", AUTH_FAILED_MSG, row_status="auth_error"
                )
                continue
            except api.BoschRateLimitError:
                results[dtype] = _record_failure(
                    conn, dtype, "rate_limited", "rate_limited", RATE_LIMITED_MSG
                )
                continue
            except api.BoschAPIError as e:
                # Type only. These messages name the request path, which for
                # capacity carries a part and a battery serial - and the row
                # is read back by empty_data_note and served to the model on
                # every later empty read.
                results[dtype] = _record_failure(
                    conn, dtype, "error", "error", f"{API_FAILED_MSG} ({type(e).__name__})"
                )
                continue
            except Exception as e:
                results[dtype] = _record_failure(
                    conn,
                    dtype,
                    "error",
                    "error",
                    f"{API_FAILED_MSG} (unexpected {type(e).__name__})",
                )
                continue

            if euda_empty:
                _write_row(conn, dtype, "empty", note=EUDA_EMPTY_MSG)
                results[dtype] = {
                    "status": "empty",
                    "records": 0,
                    "code": "euda_empty",
                    "message": EUDA_EMPTY_MSG,
                }
                continue

            results[dtype] = {"status": "ok", "records": count}
            note = BIKES_REFUSED_MSG.format(", ".join(refused)) if refused else ""
            if note:
                results[dtype] |= {"code": "bikes_refused", "message": note}
            _write_row(conn, dtype, "ok", count, note)

    return results


def auto_sync_if_stale(data_type: str) -> None:
    """Sync data_type if never synced or last sync was before today.

    Failures are silently suppressed - the caller should still query the cache.
    """
    try:
        with contextlib.closing(db.get_db()) as conn:
            last_sync = db.get_last_sync_time(conn, data_type)

        today_utc = datetime.now(timezone.utc).date()
        if last_sync is not None and last_sync.date() >= today_utc:
            return

        run_sync([data_type])
    except Exception:
        logger.debug("Auto-sync failed for %s", data_type, exc_info=True)


# ---------------------------------------------------------------------------
# MCP tool
# ---------------------------------------------------------------------------


@mcp.tool(structured_output=False)
@require_auth
async def bosch_sync(data_types: str = "all") -> str:
    """Sync Bosch eBike data to the local cache.

    Fetches data from Bosch and stores it in SQLite. The source depends on your
    sign-in: a standard Bosch eBike Flow account uses the mobile app API; an EU Data
    Act (euda) client uses the Data Act API. Run this to populate the cache before
    using other bosch_get_* tools, or to refresh after a ride or charge cycle.

    Bikes are identified automatically from your Bosch Flow account.
    Battery snapshots build a time series for health trend analysis.

    Service records, software-update history and capacity-tester data are only
    available with a euda (EU Data Act) client; with a standard sign-in they report
    status "unavailable" rather than an empty result.

    Args:
        data_types: What to sync. Options: "all", "bikes", "batteries",
            "components", "service", "software_updates", "capacity".
            Comma-separated for multiple, e.g. "bikes,batteries". Default: "all".

    Returns a per-type summary: status (ok/empty/unavailable/error/auth_error/
    rate_limited), record count, and a message explaining any non-ok result or
    naming any bike that was skipped.
    """
    types = [t.strip() for t in data_types.split(",")]
    if "all" in types:
        types = _ALL_TYPES

    results = await anyio.to_thread.run_sync(lambda: run_sync(types))
    return format_response(results)
