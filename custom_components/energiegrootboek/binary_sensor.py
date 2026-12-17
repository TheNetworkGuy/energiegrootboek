"""Problem sensor: is the measurement complete? Raises a repair issue when it is not for a while."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import EnergiegrootboekConfigEntry
from .const import DOMAIN

STALE_AFTER = timedelta(minutes=3)  # no sample written for this long
BAD_WITHIN = timedelta(minutes=10)  # a gap or jump this recently
ISSUE_AFTER = timedelta(minutes=15)  # a problem this long becomes a repair issue
ISSUE_ID = "measurement_problem"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergiegrootboekConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    device = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Energiegrootboek")
    async_add_entities([ProblemSensor(entry, device)])


class ProblemSensor(BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: EnergiegrootboekConfigEntry, device: DeviceInfo) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_problem"
        self._attr_name = "Measurement problem"
        self._attr_device_info = device
        self.entity_id = f"binary_sensor.{DOMAIN}_problem"
        self._problems: list[str] = []
        self._since: datetime | None = None
        self._issue_open = False

    async def async_added_to_hass(self) -> None:
        sampler = self._entry.runtime_data.sampler
        sampler.listeners.append(self._check)
        self.async_on_remove(lambda: sampler.listeners.remove(self._check))
        # also check without new samples: that is exactly when sampling stopped
        self.async_on_remove(async_track_time_interval(self.hass, self._check, timedelta(minutes=1)))
        self.async_on_remove(self._close_issue)
        # an issue from before a restart is re-raised only if the problem persists
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_ID)
        self._check()

    @callback
    def _check(self, _now: datetime | None = None) -> None:
        now = dt_util.utcnow()
        self._problems = self._entry.runtime_data.sampler.problems(now, STALE_AFTER, BAD_WITHIN)
        if self._problems:
            self._since = self._since or now
            if not self._issue_open and now - self._since >= ISSUE_AFTER:
                ir.async_create_issue(
                    self.hass, DOMAIN, ISSUE_ID,
                    is_fixable=False, severity=ir.IssueSeverity.WARNING,
                    translation_key=ISSUE_ID,
                    translation_placeholders={"problems": "; ".join(self._problems)},
                )
                self._issue_open = True
        else:
            self._since = None
            self._close_issue()
        self.async_write_ha_state()

    @callback
    def _close_issue(self) -> None:
        if self._issue_open:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_ID)
            self._issue_open = False

    @property
    def is_on(self) -> bool:
        return bool(self._problems)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"problems": self._problems, "since": self._since}
