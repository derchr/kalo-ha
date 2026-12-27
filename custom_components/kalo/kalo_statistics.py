"""Long-term external statistics for Kalo monthly consumption.

The consumptions-report covers a rolling 24-month window. Publishing the
months as external statistics (statistic IDs "<DOMAIN>:<key>") keeps every
month the API ever reported available independently of the sensor entities
and of that window; the rows are queryable via the recorder.get_statistics
action.

Publishing goes through the recorder's official import queue
(recorder.statistics.async_add_external_statistics) — no direct DB access.
The recorder upserts per month, so republishing the same or corrected
months updates their rows instead of duplicating them.

Like the HA callbacks it wraps, this module must be called from the event
loop thread.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from homeassistant.core import HomeAssistant

# Official statistics-import API; guarded so very old HA versions only lose
# the statistics publishing instead of breaking the whole integration.
try:
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import (
        async_add_external_statistics,
    )
except ImportError:  # pragma: no cover - very old HA
    StatisticMeanType = None
    async_add_external_statistics = None

_LOGGER = logging.getLogger(__name__)

# Domain of this integration (manifest.json). Statistic IDs are
# "<DOMAIN>:<key>" and the metadata source must match that domain.
DOMAIN = "kalo"


def async_publish_months(
    hass: HomeAssistant,
    statistic_key: str,
    name: str,
    months: list[tuple[int, int, float]],
    unit: str | None = None,
    unit_class: str | None = None,
) -> None:
    """Publish (year, month, value) triples as one long-term statistic.

    `months` carries the month each consumption value belongs to (taken
    from the Kalo data, not the fetch date). Rows are one per month at the
    top of the month (mean = min = max = the month's consumption); missing
    values must be filtered out by the caller — 0.0 is a real value.
    """
    if async_add_external_statistics is None:  # pragma: no cover - very old HA
        _LOGGER.warning(
            "This Home Assistant version has no external statistics API — "
            "skipping statistic '%s'",
            statistic_key,
        )
        return
    try:
        rows: list[dict[str, Any]] = []
        for year, month, value in months:
            if value is None:
                continue
            rows.append(
                {
                    "start": datetime(year, month, 1, tzinfo=timezone.utc),
                    "mean": value,
                    "min": value,
                    "max": value,
                }
            )
        if not rows:
            return
        async_add_external_statistics(
            hass,
            {
                "statistic_id": f"{DOMAIN}:{statistic_key}",
                "name": name,
                # The recorder requires source == statistic_id's domain.
                "source": DOMAIN,
                "unit_of_measurement": unit,
                "unit_class": unit_class,
                # Monthly consumption is a measurement: mean/min/max, no sum.
                "mean_type": StatisticMeanType.ARITHMETIC,
                "has_mean": True,
                "has_sum": False,
            },
            rows,
        )
    except Exception:  # noqa: BLE001 - statistics must never break a fetch
        _LOGGER.exception("Failed to publish statistic '%s'", statistic_key)