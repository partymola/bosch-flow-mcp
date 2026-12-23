"""Battery trend analysis tool."""

from collections import defaultdict
from datetime import date
from typing import Literal

import anyio

from .. import db
from ..helpers import EARLIEST_DATE, empty_data_note, format_response, parse_date, require_auth
from ..mcp_instance import mcp
from .sync_tools import auto_sync_if_stale


def _week_key(dt_str: str) -> str:
    """Return ISO week key (YYYY-Www) from an ISO datetime string."""
    d = date.fromisoformat(dt_str[:10])
    iso = d.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _month_key(dt_str: str) -> str:
    return dt_str[:7]  # YYYY-MM


def _quarter_key(dt_str: str) -> str:
    d = date.fromisoformat(dt_str[:10])
    q = (d.month - 1) // 3 + 1
    return f"{d.year}-Q{q}"


_PERIOD_KEY_FNS = {
    "weekly": _week_key,
    "monthly": _month_key,
    "quarterly": _quarter_key,
}

# Unpacked from the dispatch rather than written out, so the schema offers
# exactly the periods there is a key function for.
TrendPeriod = Literal[*_PERIOD_KEY_FNS]


@mcp.tool(structured_output=False)
@require_auth
async def bosch_battery_trends(
    bike_id: str | None = None,
    period: TrendPeriod = "monthly",
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    """Analyse battery health trends for your Bosch eBike over time.

    Computes per-period averages and deltas for:
    - Charge cycle count (total, rate of accumulation)
    - Average battery level at time of sync
    - Lifetime energy delivered (total kWh ever pushed through the battery)
    - Remaining energy trend (indicates capacity degradation over time)

    A declining remaining_energy_wh at a constant charge level indicates
    the battery capacity is degrading. Compare early and recent snapshots
    for a long-term health picture.

    charge_cycles_start and charge_cycles_end are the lowest and highest readings in
    the period. charge_cycles_added counts from the battery's last reading before the
    period, so it can be more than the difference between them.

    Args:
        bike_id: Optional bike UUID. If omitted, includes all bikes.
        period: Aggregation period. Options: "weekly", "monthly" (default), "quarterly".
        start_date: Start date (YYYY-MM-DD, YYYY-MM, Nd, or None for all data).
        end_date: End date. Default: today.
    """
    if start_date or end_date:
        start, end = parse_date(start_date or EARLIEST_DATE, end_date)
        start_str, end_str = start.isoformat(), end.isoformat()
    else:
        start_str, end_str = EARLIEST_DATE, "2999-12-31"
    await anyio.to_thread.run_sync(lambda: auto_sync_if_stale("batteries"))
    conn = db.get_db()
    try:
        # From the first one held, since the first period counts its cycles from the
        # reading before the range.
        held = db.query_batteries(conn, bike_id, EARLIEST_DATE, end_str)
        snapshots = [s for s in held if s["captured_at"] >= start_str]
        note = empty_data_note(conn, "batteries", fallback_type="bikes") if not snapshots else {}
    finally:
        conn.close()

    if not snapshots:
        return format_response(
            {
                "message": "No battery data in that date range."
                if start_date or end_date
                else "No battery data found. Run bosch_sync first.",
                "trends": [],
                **note,
            }
        )

    key_fn = _PERIOD_KEY_FNS[period]

    # Group by (bike_id, battery_id, period)
    groups: dict[tuple, list[dict]] = defaultdict(list)
    # The last cycle count of each (bike_id, battery_id) before the period at hand.
    last_cycles: dict[tuple, int] = {}
    for snap in held:
        battery = (snap["bike_id"], snap.get("battery_id") or "battery")
        if snap["captured_at"] >= start_str:
            groups[*battery, key_fn(snap["captured_at"])].append(snap)
        elif snap["charge_cycles_total"] is not None:
            last_cycles[battery] = snap["charge_cycles_total"]

    trends = []
    for (b_id, bat_id, p), snaps in sorted(groups.items()):
        valid_levels = [s["battery_level"] for s in snaps if s["battery_level"] is not None]
        valid_cycles = [
            s["charge_cycles_total"] for s in snaps if s["charge_cycles_total"] is not None
        ]
        valid_remaining = [
            s["remaining_energy_wh"] for s in snaps if s["remaining_energy_wh"] is not None
        ]
        valid_lifetime = [
            s["delivered_wh_lifetime"] for s in snaps if s["delivered_wh_lifetime"] is not None
        ]

        cycles_added = None
        if valid_cycles:
            before = last_cycles.get((b_id, bat_id))
            if before is not None and before <= min(valid_cycles):
                cycles_added = max(valid_cycles) - before
            elif len(valid_cycles) >= 2:
                cycles_added = max(valid_cycles) - min(valid_cycles)
            last_cycles[b_id, bat_id] = valid_cycles[-1]

        trends.append(
            {
                "bike_id": b_id,
                "battery_id": bat_id,
                "period": p,
                "snapshots": len(snaps),
                "avg_battery_level_pct": round(sum(valid_levels) / len(valid_levels), 1)
                if valid_levels
                else None,
                "charge_cycles_end": max(valid_cycles) if valid_cycles else None,
                "charge_cycles_start": min(valid_cycles) if valid_cycles else None,
                "charge_cycles_added": cycles_added,
                "avg_remaining_energy_wh": round(sum(valid_remaining) / len(valid_remaining), 1)
                if valid_remaining
                else None,
                "max_delivered_wh_lifetime": max(valid_lifetime) if valid_lifetime else None,
            }
        )

    return format_response(
        {
            "period": period,
            "bike_id": bike_id,
            "data_points": len(snapshots),
            "trends": trends,
        }
    )
