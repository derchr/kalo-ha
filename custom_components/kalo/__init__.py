"""The Kalo integration: heating & warm water consumption from meine.kalo.de."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import KaloApiClient, KaloApiError, KaloAuthError
from .const import DATA_UPDATE_INTERVAL, DOMAIN, KEEPALIVE_INTERVAL
from .parse import build_sensor_data

_LOGGER = logging.getLogger(__name__)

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
                self.data = build_sensor_data(report, details)
            return self.data
        except KaloAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except KaloApiError as err:
            raise UpdateFailed(str(err)) from err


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
    return True


async def async_unload_entry(hass: HomeAssistant, entry: KaloConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, ["sensor"])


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