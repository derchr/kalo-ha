"""The Kalo integration: heating & warm water consumption from meine.kalo.de."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.selector import ConfigEntrySelector
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import KaloApiClient, KaloApiError, KaloAuthError
from .const import (
    CONSUMPTION_TYPES,
    DATA_UPDATE_INTERVAL,
    DOMAIN,
    KEEPALIVE_INTERVAL,
)
from .kalo_statistics import async_publish_months
from .parse import (
    build_publish_months,
    build_sensor_data,
    build_statistics_rows,
    update_cumulative,
)

# Official statistics-import API (lets an integration push historical
# long-term statistics through the recorder's own queue — no DB access).
# Not available in older HA versions; the import feature then disables itself.
try:
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_import_statistics
except ImportError:
    StatisticMeanType = None
    async_import_statistics = None

_LOGGER = logging.getLogger(__name__)

SERVICE_IMPORT_HISTORY = "import_history"
# unique-id suffix -> (consumption type, is total sensor). Only the total
# sensors remain — the monthly entities were removed in favour of the
# external monthly statistics (see kalo_statistics.py).
_UNIQUE_SUFFIXES = {
    "heat-total": ("HEAT", True),
    "warm_water-total": ("WARM_WATER", True),
}
# Consumption type -> (external statistic key, statistic name) for the
# monthly long-term statistics published after every data fetch.
_MONTHLY_STATISTICS = (
    ("HEAT", "heizung_monat", "Heizung pro Monat"),
    ("WARM_WATER", "warmwasser_monat", "Warmwasser pro Monat"),
)

type KaloConfigEntry = ConfigEntry[KaloRuntimeData]


@dataclass
class KaloRuntimeData:
    client: KaloApiClient
    coordinator: KaloDataCoordinator
    last_data_fetch: float = field(default=0.0)


class KaloDataCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Wakes every KEEPALIVE_INTERVAL to hold the token alive; only fetches
    consumption data every DATA_UPDATE_INTERVAL (Kalo publishes monthly)."""

    def __init__(self, hass: HomeAssistant, entry: KaloConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=KEEPALIVE_INTERVAL,
            config_entry=entry,
        )

    @property
    def runtime(self) -> KaloRuntimeData:
        return self.config_entry.runtime_data

    async def _async_update_data(self) -> dict[str, Any]:
        client: KaloApiClient = self.runtime.client
        try:
            # Keep-alive: refreshes the access token when needed, which also
            # resets the refresh token's 30-minute idle window.
            await client.ensure_access_token()

            now = time.monotonic()
            if (
                self.data is None
                or now - self.runtime.last_data_fetch
                >= DATA_UPDATE_INTERVAL.total_seconds()
            ):
                report = await client.async_fetch_report()
                details = None
                try:
                    details = await client.async_fetch_details()
                except KaloApiError as err:
                    # details only add the comparison values — not fatal
                    _LOGGER.warning("consumption-details unavailable: %s", err)
                self.runtime.last_data_fetch = now
                data = build_sensor_data(report, details)
                self._update_cumulative(data)
                self.data = data
                self._publish_monthly_statistics(report)
            return self.data
        except KaloAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except KaloApiError as err:
            raise UpdateFailed(str(err)) from err

    def _update_cumulative(self, data: dict[str, Any]) -> None:
        """Track the cumulative totals across the rolling 24-month window."""
        entry = self.config_entry
        seeding = not entry.data.get("cumulative")
        cumulative, months, changed = update_cumulative(
            entry.data.get("cumulative"),
            entry.data.get("history_months"),
            data["history"],
        )
        since = entry.data.get("history_since") or {
            ctype: (min(months[ctype]) if months.get(ctype) else None)
            for ctype in CONSUMPTION_TYPES
        }
        data["cumulative"] = cumulative
        data["data_since"] = since
        new_data = dict(entry.data)
        new_data.update(
            {
                "cumulative": cumulative,
                "history_months": months,
                "history_since": since,
            }
        )
        if seeding:
            # Snapshot of the seed window: the exact months the one-time
            # statistics import covers. A forced re-import later replays this
            # snapshot instead of the (rolled) current window, so repaired
            # rows keep the right cumulative state and post-install months
            # (which HA compiles itself) are never double-counted.
            new_data["history_seed_months"] = {
                ctype: dict(months[ctype]) for ctype in CONSUMPTION_TYPES
            }
        if changed or new_data != entry.data:
            self.hass.config_entries.async_update_entry(entry, data=new_data)

    def _publish_monthly_statistics(self, report: dict[str, Any]) -> None:
        """Publish every month of the report as external long-term statistics.

        Every month the API returns is published (past ones included), each
        under the month it belongs to. Idempotent — the recorder upserts
        per month — so re-fetches update corrected values instead of
        duplicating rows. Failures are logged inside async_publish_months
        and never break the data fetch.
        """
        published = build_publish_months(report)
        for ctype, key, name in _MONTHLY_STATISTICS:
            info = published.get(ctype) or {}
            async_publish_months(
                self.hass,
                key,
                name,
                info.get("months") or [],
                unit=info.get("unit"),
                unit_class=info.get("unit_class"),
            )


async def async_setup_entry(hass: HomeAssistant, entry: KaloConfigEntry) -> bool:
    """Set up Kalo from a config entry."""
    client = KaloApiClient(
        async_get_clientsession(hass),
        entry.data["email"],
        entry.data["password"],
    )
    # Restore discovered resource IDs (re-discovery happens on auth errors).
    client.account_id = entry.data.get("account_id")
    client.billing_unit_number = entry.data.get("billing_unit_number")
    client.residential_unit_number = entry.data.get("residential_unit_number")
    client.occupancy_uuid = entry.data.get("occupancy_uuid")
    client.address = entry.data.get("address") or {}

    coordinator = KaloDataCoordinator(hass, entry)
    entry.runtime_data = KaloRuntimeData(client=client, coordinator=coordinator)

    await coordinator.async_config_entry_first_refresh()

    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])

    _register_import_service(hass)
    # Idempotent: re-imports/updates the same months on every setup.
    hass.async_create_background_task(
        _auto_import_history(hass, entry),
        f"{DOMAIN}_import_history_{entry.entry_id}",
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: KaloConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, ["sensor"])


# ------------------------------------------------------- history statistics import


def _register_import_service(hass: HomeAssistant) -> None:
    if hass.data.get(f"{DOMAIN}_service_registered"):
        return
    hass.services.async_register(
        DOMAIN,
        SERVICE_IMPORT_HISTORY,
        _handle_import_history_service,
        schema=vol.Schema(
            {
                vol.Optional("config_entry"): ConfigEntrySelector(),
                vol.Optional("force", default=False): vol.Boolean(),
            }
        ),
    )
    hass.data[f"{DOMAIN}_service_registered"] = True


async def _handle_import_history_service(call: ServiceCall) -> None:
    hass = call.hass
    entries = hass.config_entries.async_entries(DOMAIN)
    entry_id = call.data.get("config_entry")
    if entry_id:
        entry = next((e for e in entries if e.entry_id == entry_id), None)
        if entry is None:
            _LOGGER.error("Kalo entry %s not found", entry_id)
            return
    elif len(entries) == 1:
        entry = entries[0]
    else:
        _LOGGER.error(
            "Multiple Kalo entries configured — specify config_entry for the "
            "%s service",
            SERVICE_IMPORT_HISTORY,
        )
        return
    await import_history_for_entry(hass, entry, force=call.data.get("force", False))


async def _auto_import_history(hass: HomeAssistant, entry: KaloConfigEntry) -> None:
    """Import once the sensor entities registered (runs on every setup)."""
    for _ in range(30):  # wait up to ~60 s for entity registration
        if _registered_entity_ids(er.async_get(hass), entry):
            break
        await asyncio.sleep(2)
    else:
        _LOGGER.warning(
            "Kalo entities did not register in time; run the '%s' service "
            "manually if history is missing",
            SERVICE_IMPORT_HISTORY,
        )
        return
    await import_history_for_entry(hass, entry)


def _registered_entity_ids(
    reg: er.EntityRegistry, entry: KaloConfigEntry
) -> list[tuple[str, bool, str]]:
    """List (consumption type, is_total, entity_id) via the sensors' unique IDs."""
    wanted = {
        f"{entry.entry_id}-{suffix}": kind
        for suffix, kind in _UNIQUE_SUFFIXES.items()
    }
    found: list[tuple[str, bool, str]] = []
    for ent in reg.entities.values():
        if ent.unique_id in wanted:
            ctype, is_total = wanted[ent.unique_id]
            found.append((ctype, is_total, ent.entity_id))
    return found


def _statistics_metadata(entity_id: str, is_total: bool) -> dict[str, Any]:
    """Metadata matching what HA's own compilation would create (sensor/recorder.py
    DEFAULT_STATISTICS): measurement -> mean/min/max (ARITHMETIC),
    total_increasing -> sum only (mean_type NONE). Mismatched fields would
    flip-flop the statistics_meta row on every import."""
    if StatisticMeanType is None:  # pragma: no cover - very old HA
        mean_type: Any = 0 if is_total else 1
    else:
        mean_type = (
            StatisticMeanType.NONE if is_total else StatisticMeanType.ARITHMETIC
        )
    return {
        "statistic_id": entity_id,
        # "recorder" source + entity_id statistic_id merges the imported
        # months into the entity's own long-term statistics stream.
        "source": "recorder",
        "unit_of_measurement": "kWh",
        "unit_class": "energy",
        "has_mean": not is_total,
        "has_sum": is_total,
        "mean_type": mean_type,
        "name": None,
    }


async def import_history_for_entry(
    hass: HomeAssistant, entry: KaloConfigEntry, *, force: bool = False
) -> None:
    """Push the 24-month history into HA's long-term statistics (once).

    Uses the official recorder import API — no DB access. Runs a single
    time per config entry (`history_imported` flag): months that appear
    AFTER the import are tracked by HA itself, because the cumulative
    sensor's state jumps make the recorder compile its own sum rows for
    them. Re-importing those months would double-count them.

    `force` re-imports despite the flag (repair path). With a seed
    snapshot it replays exactly the originally imported months; without
    one it falls back to the current window (only safe while no post-
    install month has been published yet).
    """
    if async_import_statistics is None:
        _LOGGER.warning(
            "This Home Assistant version has no statistics import API — "
            "history backfill unavailable"
        )
        return
    already_imported = bool(entry.data.get("history_imported"))
    if already_imported and not force:
        _LOGGER.info(
            "History already imported for this entry — later months are "
            "tracked by Home Assistant itself"
        )
        return
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        _LOGGER.warning("Kalo entry %s is not set up", entry.entry_id)
        return
    history = (runtime.coordinator.data or {}).get("history") or {}
    seed_snapshot = entry.data.get("history_seed_months")
    if force and seed_snapshot:
        history = {
            ctype: [
                {"period": period, "value": value}
                for period, value in sorted(snapshot.items())
            ]
            for ctype, snapshot in seed_snapshot.items()
        }
    elif force and already_imported:
        _LOGGER.warning(
            "Force re-import without a seed snapshot — using the current "
            "window; months published after installation may already be "
            "compiled by Home Assistant and could end up double-counted"
        )
    entities = _registered_entity_ids(er.async_get(hass), entry)
    if not entities:
        _LOGGER.warning(
            "No Kalo sensor entities registered for entry %s", entry.entry_id
        )
        return
    imported_any = False
    for ctype, is_total, entity_id in entities:
        rows = build_statistics_rows(history.get(ctype) or [], total=is_total)
        if not rows:
            _LOGGER.warning("No history data for %s — skipping", entity_id)
            continue
        try:
            async_import_statistics(
                hass, _statistics_metadata(entity_id, is_total), rows
            )
        except Exception:  # noqa: BLE001 - validation errors surface here
            _LOGGER.exception("Statistics import failed for %s", entity_id)
            continue
        imported_any = True
        _LOGGER.info(
            "Imported %d months of %s history into %s%s",
            len(rows),
            ctype,
            entity_id,
            " (total)" if is_total else "",
        )
    if imported_any:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "history_imported": True}
        )


def device_info_for(entry: KaloConfigEntry) -> DeviceInfo:
    address = entry.data.get("address") or {}
    city = address.get("city")
    name = f"Kalo {city}" if city else "Kalo Verbrauch"
    return DeviceInfo(
        identifiers={(DOMAIN, entry.data.get("account_id") or entry.entry_id)},
        name=name,
        manufacturer="Kalo / Beyonnex",
        model="Bewohnerportal",
        configuration_url="https://meine.kalo.de/bewohnerportal/",
    )