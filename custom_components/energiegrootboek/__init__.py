"""Energiegrootboek: an energy ledger for Home Assistant.

Phase 1: measure every meter each minute and store it, with the dynamic
prices per slot, in an append-only SQLite ledger. The cost allocation core
(phase 2) recalculates everything from this ledger.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .const import DB_FILENAME, DOMAIN
from .calculator import Calculator
from .core.ledger import Ledger
from .sampler import Sampler
from .validator import Validator

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
EXPORT_DIR = "energiegrootboek_export"
EXPORT_SCHEMA = vol.Schema({
    vol.Optional("period", default="day"): vol.In(["hour", "day", "month"]),
    vol.Optional("start"): cv.date,
    vol.Optional("end"): cv.date,
})


@dataclass
class RuntimeData:
    ledger: Ledger
    sampler: Sampler
    calculator: Calculator
    validator: Validator


type EnergiegrootboekConfigEntry = ConfigEntry[RuntimeData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async def export(call: ServiceCall) -> ServiceResponse:
        entries = [e for e in hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED]
        if not entries:
            raise ServiceValidationError("Energiegrootboek is not loaded")
        calc = entries[0].runtime_data.calculator
        today = dt_util.now().date()
        start: date = call.data.get("start") or today.replace(month=1, day=1)
        end: date = call.data.get("end") or today + timedelta(days=1)
        if end <= start:
            raise ServiceValidationError("end must be after start")
        period = call.data["period"]

        def local(d: date) -> datetime:
            return dt_util.start_of_local_day(d)

        folder = hass.config.path(EXPORT_DIR)
        path = os.path.join(folder, f"energiegrootboek_{start}_{end}_{period}.csv")

        def write() -> int:
            os.makedirs(folder, exist_ok=True)
            return calc.export_csv(path, local(start), local(end), period)

        rows = await hass.async_add_executor_job(write)
        return {"path": path, "rows": rows}

    hass.services.async_register(
        DOMAIN, "export", export, schema=EXPORT_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    return True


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

    calculator = Calculator(hass, config, ledger)
    sampler.listeners.append(lambda: hass.async_create_task(calculator.async_refresh()))
    await calculator.async_refresh(force_month=True)
    validator = Validator(hass, config, ledger)
    if validator.enabled:
        calculator.listeners.append(validator.schedule)
        await validator.async_check()
    entry.runtime_data = RuntimeData(ledger, sampler, calculator, validator)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: EnergiegrootboekConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        data = entry.runtime_data
        data.sampler.listeners.clear()
        data.calculator.listeners.clear()
        data.validator.stop()
        await data.sampler.async_stop()
        await hass.async_add_executor_job(data.ledger.close)
    return unloaded


async def _async_reload(hass: HomeAssistant, entry: EnergiegrootboekConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
