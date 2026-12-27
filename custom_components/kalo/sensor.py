"""Sensor platform for the Kalo integration."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import KaloConfigEntry, device_info_for
from .const import CONSUMPTION_TYPES

_LOGGER = logging.getLogger(__name__)

SENSOR_TYPES = {
    "HEAT": {"key": "heat", "translation": "heat"},
    "WARM_WATER": {"key": "warm_water", "translation": "warm_water"},
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KaloConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        [
            KaloConsumptionSensor(entry, coordinator, ctype)
            for ctype in CONSUMPTION_TYPES
        ]
        + [
            KaloTotalSensor(entry, coordinator, ctype)
            for ctype in CONSUMPTION_TYPES
        ]
    )


class KaloConsumptionSensor(SensorEntity):
    """Monthly heating or warm water consumption (kWh).

    State = value of the latest closed month. Attributes carry the period,
    reference value, previous-year comparison and the full 24-month history.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "kWh"
    _attr_has_entity_name = True

    def __init__(
        self,
        entry: KaloConfigEntry,
        coordinator,
        consumption_type: str,
    ) -> None:
        self._entry = entry
        self._coordinator = coordinator
        self._type = consumption_type
        meta = SENSOR_TYPES[consumption_type]
        self._attr_translation_key = meta["translation"]
        self._attr_unique_id = f"{entry.entry_id}-{meta['key']}"
        self._attr_device_info = device_info_for(entry)

    @property
    def available(self) -> bool:
        return self._coordinator.last_update_success

    def _current(self) -> dict[str, Any]:
        data = self._coordinator.data or {}
        return (data.get("current") or {}).get(self._type) or {}

    def _history(self) -> list[dict[str, Any]]:
        data = self._coordinator.data or {}
        return (data.get("history") or {}).get(self._type) or []

    @property
    def native_value(self) -> float | None:
        return self._current().get("value")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        current = self._current()
        attrs: dict[str, Any] = {
            "period": current.get("period"),
            "estimated": current.get("estimated"),
            "reference_value": current.get("reference"),
            "previous_year_period": current.get("previous_period"),
            "previous_year_value": current.get("previous_value"),
            "percentage_from_previous": current.get("percentage_from_previous"),
            "percentage_from_reference": current.get("percentage_from_reference"),
            "history": self._history(),
        }
        return {k: v for k, v in attrs.items() if v is not None}


class KaloTotalSensor(SensorEntity):
    """Cumulative heating or warm water consumption (kWh).

    State = sum of all months the API has ever reported for this entry
    (seeded with the 24-month window at first setup, then increased by
    each newly published month; corrections adjust it, months rolling out
    of the API's window do not decrease it). `data_since` shows the first
    counted month. state_class total_increasing -> usable in the energy
    dashboard and compiled into long-term statistics by HA itself.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = "kWh"
    _attr_has_entity_name = True

    def __init__(
        self,
        entry: KaloConfigEntry,
        coordinator,
        consumption_type: str,
    ) -> None:
        self._entry = entry
        self._coordinator = coordinator
        self._type = consumption_type
        meta = SENSOR_TYPES[consumption_type]
        self._attr_translation_key = f"{meta['translation']}_total"
        self._attr_unique_id = f"{entry.entry_id}-{meta['key']}-total"
        self._attr_device_info = device_info_for(entry)

    @property
    def available(self) -> bool:
        return self._coordinator.last_update_success

    def _data(self) -> dict[str, Any]:
        return self._coordinator.data or {}

    @property
    def native_value(self) -> float | None:
        return (self._data().get("cumulative") or {}).get(self._type)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "data_since": (self._data().get("data_since") or {}).get(self._type),
        }
        return {k: v for k, v in attrs.items() if v is not None}