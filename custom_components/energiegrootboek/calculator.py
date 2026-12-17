"""Recalculates the preview allocation for today and this month from the ledger."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Callable

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import (
    CONF_EXPORT_FACTOR,
    CONF_EXPORT_FEE,
    CONF_PRICE_EXPORT,
    CONF_PRICE_IMPORT,
    DEFAULT_EXPORT_FACTOR,
    DEFAULT_EXPORT_FEE,
)
from .core.ledger import Ledger
from .core.preview import Totals, allocate, by_slot, intervals_from_rows, price_lookup, shape_solar

_LOGGER = logging.getLogger(__name__)
LEAD_IN = timedelta(hours=2)

MONTH_EVERY_TICKS = 5


def month_start(now: datetime) -> datetime:
    return dt_util.start_of_local_day(now).replace(day=1)


class Calculator:
    def __init__(self, hass: HomeAssistant, config: dict[str, Any], ledger: Ledger) -> None:
        self.hass = hass
        self.config = config
        self.ledger = ledger
        self.today: Totals = Totals()
        self.month: Totals = Totals()
        self.today_start: datetime | None = None
        self.month_start: datetime | None = None
        self.current_import_price: float | None = None
        self.current_export_price: float | None = None
        self.listeners: list[Callable[[], None]] = []
        self._ticks = 0

    def _compute(self, start: datetime, end: datetime) -> Totals:
        fee = float(self.config.get(CONF_EXPORT_FEE, DEFAULT_EXPORT_FEE))
        factor = float(self.config.get(CONF_EXPORT_FACTOR, DEFAULT_EXPORT_FACTOR))
        imp = price_lookup(self.ledger.price_map("import", start, end, self.config.get(CONF_PRICE_IMPORT)))
        exp_src = self.config.get(CONF_PRICE_EXPORT)
        if exp_src:
            exp = price_lookup(self.ledger.price_map("export", start, end, exp_src), fee, factor)
        else:
            exp = lambda ts: 0.0  # noqa: E731 - no export price configured
        # read a lead-in, so a solar counter step at the start of the period is
        # spread over the minutes it belongs to (also before the period), then trim
        lead = start - LEAD_IN
        shaped = shape_solar(intervals_from_rows(self.ledger.rows_between(lead, end)))
        totals = allocate(by_slot([iv for iv in shaped if iv.end >= start]), imp, exp)
        now = dt_util.utcnow()
        self.current_import_price = imp(now)
        self.current_export_price = exp(now)
        return totals

    async def async_refresh(self, force_month: bool = False) -> None:
        # ledger timestamps are truncated to whole seconds: look 1 s ahead
        now = dt_util.now() + timedelta(seconds=1)
        day0 = dt_util.start_of_local_day(now)
        month0 = month_start(now)
        try:
            self.today = await self.hass.async_add_executor_job(self._compute, day0, now)
            self.today_start = day0
            if force_month or self._ticks % MONTH_EVERY_TICKS == 0 or self.month_start != month0:
                self.month = await self.hass.async_add_executor_job(self._compute, month0, now)
                self.month_start = month0
        except Exception:  # noqa: BLE001 - keep the sampler running
            _LOGGER.exception("Preview calculation failed")
        self._ticks += 1
        for listener in self.listeners:
            listener()
