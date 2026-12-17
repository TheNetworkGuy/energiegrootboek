"""Energiegrootboek: an energy ledger for Home Assistant.

Phase 1: measure every meter each minute and store it, with the dynamic
prices per slot, in an append-only SQLite ledger. The cost allocation core
(phase 2) recalculates everything from this ledger.
"""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .const import DB_FILENAME
from .core.ledger import Ledger
from .sampler import Sampler

PLATFORMS: list[Platform] = [Platform.SENSOR]


@dataclass
class RuntimeData:
    ledger: Ledger
    sampler: Sampler


type EnergiegrootboekConfigEntry = ConfigEntry[RuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: EnergiegrootboekConfigEntry) -> bool:
    config = {**entry.data, **entry.options}
    ledger = Ledger(hass.config.path(DB_FILENAME))
    await hass.async_add_executor_job(ledger.open)
    sampler = Sampler(hass, config, ledger)
    try:
        await sampler.async_start()
    except ValueError as err:
        await hass.async_add_executor_job(ledger.close)
        raise ConfigEntryNotReady(str(err)) from err

    entry.runtime_data = RuntimeData(ledger, sampler)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: EnergiegrootboekConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        data = entry.runtime_data
        await data.sampler.async_stop()
        await hass.async_add_executor_job(data.ledger.close)
    return unloaded


async def _async_reload(hass: HomeAssistant, entry: EnergiegrootboekConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
