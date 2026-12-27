"""Pure parsing helpers for Kalo consumption payloads (no HA imports)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .const import CONSUMPTION_TYPES


def extract_value(entry: dict[str, Any]) -> float | None:
    """Consumption values are normally numbers; older payloads occasionally
    carried {"source": "0.0", "parsedValue": 0} objects — handle both."""
    value = entry.get("value")
    if isinstance(value, dict):
        value = value.get("parsedValue")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_report(report: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Normalize consumptions-report into {type: [per-month dicts]}, ascending.

    Each per-month dict: {"period": "2026-11", "value": float|None,
    "reference": float|None, "estimated": bool}
    """
    result: dict[str, list[dict[str, Any]]] = {t: [] for t in CONSUMPTION_TYPES}
    for period, entries in (report.get("consumptions") or {}).items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ctype = entry.get("consumptionType")
            if ctype not in result:
                continue
            result[ctype].append(
                {
                    "period": period,
                    "value": extract_value(entry),
                    "reference": entry.get("referenceValue"),
                    "estimated": bool(entry.get("estimated")),
                }
            )
    for entries in result.values():
        entries.sort(key=lambda item: item["period"])
    return result


def parse_details(details: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Normalize consumption-details into {type: current-view dict}.

    Per type: {"period", "value", "estimated", "reference",
    "previous_period", "previous_value", "percentage_from_previous",
    "percentage_from_reference", "unit"} — empty dict if absent.
    """
    result: dict[str, dict[str, Any]] = {}
    current = details.get("currentConsumptions") or {}
    for ctype in CONSUMPTION_TYPES:
        block = current.get(ctype) or {}
        cur = block.get("currentConsumption") or {}
        prev = block.get("previousConsumption") or {}
        result[ctype] = {
            "period": cur.get("period"),
            "value": extract_value(cur) if cur else None,
            "estimated": bool(cur.get("estimated")),
            "reference": cur.get("referenceValue"),
            "previous_period": prev.get("period"),
            "previous_value": extract_value(prev) if prev else None,
            "percentage_from_previous": block.get("percentageFromPrevious"),
            "percentage_from_reference": block.get("percentageFromReference"),
            "unit": block.get("unit"),
        }
    return result


def build_statistics_rows(
    entries: list[dict[str, Any]], *, total: bool = False
) -> list[dict[str, Any]]:
    """Recorder statistics rows (one per month) for async_import_statistics.

    Field sets mirror HA's own compilation (sensor/recorder.py
    DEFAULT_STATISTICS): measurement -> mean/min/max, total_increasing -> sum
    only. Rows need a tz-aware `start` exactly at the top of the hour.
    """
    rows: list[dict[str, Any]] = []
    for entry in entries:
        value = entry.get("value")
        period = entry.get("period")
        if value is None or not period:
            continue
        try:
            start = datetime.strptime(period, "%Y-%m").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        row: dict[str, Any] = {
            "start": start,
            "mean": None,
            "min": None,
            "max": None,
            "sum": None,
            "state": None,
            "last_reset": None,
        }
        if total:
            row["sum"] = value  # consumption increase during that month
        else:
            row["mean"] = row["min"] = row["max"] = value
        rows.append(row)
    rows.sort(key=lambda r: r["start"])
    if total:
        # HA's own compiler stores per period: sum = increase during the
        # period, state = cumulative value at the period END (sensor/recorder.py:
        # stat["sum"]/_sum, stat["state"]/new_state). The history panel plots
        # `state` for total_increasing — rows without it render empty.
        running = 0.0
        for row in rows:
            running = round(running + row["sum"], 2)
            row["state"] = running
    return rows


# API unit string -> (HA unit, unit_class). Unknown or absent units yield
# (None, None) — the recorder accepts unitless statistics.
_UNIT_MAP: dict[str, tuple[str | None, str | None]] = {
    "KWH": ("kWh", "energy"),
    "M3": ("m³", "volume"),
    "M³": ("m³", "volume"),
    "CBM": ("m³", "volume"),
}


def build_publish_months(
    report: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Monthly values + unit per consumption type for statistics publishing.

    Returns {ctype: {"months": [(year, month, value), ...],
    "unit": str | None, "unit_class": str | None}}.

    The year/month come from the report's period keys — the month the
    consumption belongs to, not the fetch date. Months are ascending;
    entries without a usable value are skipped (0.0 is a real value and
    is kept). The unit is taken from the newest month that carries one
    and mapped to an HA unit/unit_class pair.
    """
    collected: dict[str, list[tuple[int, int, float, str | None]]] = {
        t: [] for t in CONSUMPTION_TYPES
    }
    for period, entries in ((report or {}).get("consumptions") or {}).items():
        if not isinstance(entries, list):
            continue
        try:
            year_s, month_s = period.split("-")
            year, month = int(year_s), int(month_s)
        except ValueError:
            continue
        if not 1 <= month <= 12:
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ctype = entry.get("consumptionType")
            if ctype not in collected:
                continue
            value = extract_value(entry)
            if value is None:
                continue
            collected[ctype].append((year, month, value, entry.get("unit")))
    result: dict[str, dict[str, Any]] = {}
    for ctype in CONSUMPTION_TYPES:
        rows = sorted(collected[ctype], key=lambda item: (item[0], item[1]))
        unit_token = next((tok for (_, _, _, tok) in reversed(rows) if tok), None)
        unit, unit_class = _UNIT_MAP.get((unit_token or "").upper(), (None, None))
        result[ctype] = {
            "months": [(y, m, v) for (y, m, v, _) in rows],
            "unit": unit,
            "unit_class": unit_class,
        }
    return result


def update_cumulative(
    stored_cumulative: dict[str, float] | None,
    stored_months: dict[str, dict[str, float]] | None,
    history: dict[str, list[dict[str, Any]]],
) -> tuple[dict[str, float], dict[str, dict[str, float]], bool]:
    """Month-delta bookkeeping for the cumulative (total) sensors.

    The API serves a ROLLING 24-month window, so summing the window would
    make a "total" sensor drop every month (the oldest month rolls off).
    Instead we track the cumulative sum across window changes:

    - a month new to the window adds its value,
    - a corrected month adds the difference,
    - a month rolling OUT of the window is ignored (already counted).

    Returns (cumulative, months, changed); `months` maps type -> {period: value}
    for the current window. First run seeds with the full window sum.
    """
    months: dict[str, dict[str, float]] = {}
    for ctype in CONSUMPTION_TYPES:
        months[ctype] = {
            e["period"]: e["value"]
            for e in history.get(ctype) or []
            if e.get("value") is not None and e.get("period")
        }
    if not stored_cumulative or not stored_months:
        return (
            {
                ctype: round(sum(months[ctype].values()), 2)
                for ctype in CONSUMPTION_TYPES
            },
            months,
            True,
        )
    cumulative: dict[str, float] = {}
    changed = False
    for ctype in CONSUMPTION_TYPES:
        old = stored_months.get(ctype) or {}
        new = months[ctype]
        delta = 0.0
        for period, value in new.items():
            if period not in old:
                delta += value
            elif old[period] != value:
                delta += value - old[period]
        cumulative[ctype] = round(
            float(stored_cumulative.get(ctype, 0.0)) + delta, 2
        )
        if delta != 0.0 or old != new:
            changed = True
    return cumulative, months, changed


def build_sensor_data(
    report: dict[str, Any] | None, details: dict[str, Any] | None
) -> dict[str, Any]:
    """Combine report + details into the coordinator's data structure.

    Returns {"history": {...}, "current": {...}} where current per type
    prefers the details endpoint and falls back to the newest report month.
    """
    history = parse_report(report) if report else {t: [] for t in CONSUMPTION_TYPES}
    parsed_details = parse_details(details) if details else {}
    current: dict[str, dict[str, Any]] = {}
    for ctype in CONSUMPTION_TYPES:
        det = parsed_details.get(ctype) or {}
        if det.get("period") and det.get("value") is not None:
            current[ctype] = det
            continue
        entries = history.get(ctype) or []
        if entries:
            latest = entries[-1]
            current[ctype] = {
                "period": latest["period"],
                "value": latest["value"],
                "estimated": latest["estimated"],
                "reference": latest["reference"],
                "previous_period": None,
                "previous_value": None,
                "percentage_from_previous": None,
                "percentage_from_reference": None,
                "unit": "KWH",
            }
        else:
            current[ctype] = {}
    return {"history": history, "current": current}