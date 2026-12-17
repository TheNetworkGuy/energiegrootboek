"""Sensors: ledger diagnostics and the preview allocation (today / this month)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import EnergiegrootboekConfigEntry
from .calculator import Calculator
from .const import CONF_CONSUMERS, DOMAIN
from .core.channels import slugify
from .core.preview import Totals

EUR = "EUR"
EUR_KWH = "EUR/kWh"


@dataclass(frozen=True)
class Metric:
    key: str
    name: str
    unit: str
    value: Callable[[Totals], float]
    diagnostic: bool = False


def _metrics(consumers: list[dict[str, str]]) -> list[Metric]:
    kwh, eur = UnitOfEnergy.KILO_WATT_HOUR, EUR
    metrics = [
        Metric("import_kwh", "Import", kwh, lambda t: t.import_kwh),
        Metric("export_kwh", "Export", kwh, lambda t: t.export_kwh),
        Metric("solar_kwh", "Solar", kwh, lambda t: t.solar_kwh),
        Metric("solar_self_kwh", "Solar used locally", kwh, lambda t: t.solar_self_kwh),
        Metric("house_kwh", "House", kwh, lambda t: t.house_kwh),
        Metric("house_solar_kwh", "House from solar", kwh, lambda t: t.house_solar_kwh),
        Metric("imbalance_kwh", "Imbalance", kwh, lambda t: t.imbalance_kwh, True),
        Metric("unpriced_kwh", "Without price", kwh, lambda t: t.unpriced_kwh, True),
        Metric("import_eur", "Import cost", eur, lambda t: t.import_eur),
        Metric("export_eur", "Export revenue", eur, lambda t: t.export_eur),
        Metric("net_eur", "Energy bill", eur, lambda t: t.net_eur),
        Metric("house_eur", "House cost", eur, lambda t: t.house_eur),
    ]
    for c in consumers:
        slug, name = slugify(c["name"]), c["name"]
        metrics += [
            Metric(f"{slug}_kwh", name, kwh, lambda t, s=slug: t.consumers_kwh.get(s, 0.0)),
            Metric(f"{slug}_solar_kwh", f"{name} from solar", kwh,
                   lambda t, s=slug: t.consumers_solar_kwh.get(s, 0.0)),
            Metric(f"{slug}_grid_kwh", f"{name} from grid", kwh,
                   lambda t, s=slug: t.consumers_grid_kwh.get(s, 0.0)),
            Metric(f"{slug}_eur", f"{name} cost", eur, lambda t, s=slug: t.consumers_eur.get(s, 0.0)),
        ]
    return metrics


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergiegrootboekConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    config = {**entry.data, **entry.options}
    device = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Energiegrootboek")
    calc = entry.runtime_data.calculator
    entities: list[SensorEntity] = [LastSampleSensor(entry, device)]
    for metric in _metrics(config.get(CONF_CONSUMERS, [])):
        for period in ("today", "month"):
            entities.append(PreviewSensor(entry, device, calc, metric, period))
    entities += [
        PriceSensor(entry, device, calc, "import_price", "Import price", lambda c: c.current_import_price),
        PriceSensor(entry, device, calc, "export_price", "Export price", lambda c: c.current_export_price),
    ]
    async_add_entities(entities)


class _Base(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry: EnergiegrootboekConfigEntry, device: DeviceInfo, key: str, name: str) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_name = name
        self._attr_device_info = device
        self.entity_id = f"sensor.{DOMAIN}_{key}"


class _CalcBase(_Base):
    def __init__(self, entry, device, calc: Calculator, key: str, name: str) -> None:
        super().__init__(entry, device, key, name)
        self._calc = calc

    async def async_added_to_hass(self) -> None:
        self._calc.listeners.append(self._updated)
        self.async_on_remove(lambda: self._calc.listeners.remove(self._updated))

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()


class PreviewSensor(_CalcBase):
    """One metric for one period. Preview: rules may still change in phase 2."""

    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, entry, device, calc: Calculator, metric: Metric, period: str) -> None:
        label = "today" if period == "today" else "this month"
        super().__init__(entry, device, calc, f"{metric.key}_{period}", f"{metric.name} {label}")
        self._metric = metric
        self._period = period
        self._attr_native_unit_of_measurement = metric.unit
        if metric.unit == EUR:
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_suggested_display_precision = 2
        else:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_suggested_display_precision = 3
        if metric.diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    def _totals(self) -> Totals:
        return self._calc.today if self._period == "today" else self._calc.month

    @property
    def native_value(self) -> float:
        return round(self._metric.value(self._totals()), 6)

    @property
    def last_reset(self) -> datetime | None:
        return self._calc.today_start if self._period == "today" else self._calc.month_start


class PriceSensor(_CalcBase):
    _attr_native_unit_of_measurement = EUR_KWH
    _attr_suggested_display_precision = 4

    def __init__(self, entry, device, calc, key, name, value: Callable[[Calculator], float | None]) -> None:
        super().__init__(entry, device, calc, key, name)
        self._value = value

    @property
    def native_value(self) -> float | None:
        v = self._value(self._calc)
        return None if v is None else round(v, 5)


class LastSampleSensor(_Base):
    """Timestamp of the last successful write, with ledger statistics."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: EnergiegrootboekConfigEntry, device: DeviceInfo) -> None:
        super().__init__(entry, device, "last_sample", "Last sample")
        self._stats: dict[str, Any] = {}

    async def async_added_to_hass(self) -> None:
        sampler = self._entry.runtime_data.sampler
        sampler.listeners.append(self._schedule_refresh)
        self.async_on_remove(lambda: sampler.listeners.remove(self._schedule_refresh))
        await self._async_refresh()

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
