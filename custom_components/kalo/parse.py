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


def build_statistics_rows(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Recorder statistics rows (one per month) for async_import_statistics.

    Each row: {"start": aware UTC datetime at the top of the month,
    "mean"/"min"/"max"/"sum"/"state": value, "last_reset": None}.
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
        rows.append(
            {
                "start": start,
                "mean": value,
                "min": value,
                "max": value,
                "sum": value,
                "state": value,
                "last_reset": None,
            }
        )
    return rows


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