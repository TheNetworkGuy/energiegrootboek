"""Diagnostic sensors: is the ledger being filled?"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import EnergiegrootboekConfigEntry
from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergiegrootboekConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([LastSampleSensor(entry)])


class LastSampleSensor(SensorEntity):
    """Timestamp of the last successful write, with ledger statistics."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_sample"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, entry: EnergiegrootboekConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_last_sample"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name="Energiegrootboek"
        )
        self._stats: dict[str, Any] = {}

    async def async_added_to_hass(self) -> None:
        sampler = self._entry.runtime_data.sampler
        sampler.listeners.append(self._schedule_refresh)
        self.async_on_remove(lambda: sampler.listeners.remove(self._schedule_refresh))

    @callback
    def _schedule_refresh(self) -> None:
        self.hass.async_create_task(self._async_refresh())

    async def _async_refresh(self) -> None:
        ledger = self._entry.runtime_data.ledger
        try:
            self._stats = await self.hass.async_add_executor_job(ledger.stats)
        except Exception:  # noqa: BLE001
            self._stats = {}
        self.async_write_ha_state()

    @property
    def native_value(self) -> datetime | None:
        return self._entry.runtime_data.sampler.last_tick

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        sampler = self._entry.runtime_data.sampler
        return {
            **self._stats,
            "channels": [s.channel for s in sampler.specs],
            "last_error": sampler.last_error,
        }
