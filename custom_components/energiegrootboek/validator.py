"""Validation: compare each day with the supplier's own figures for "yesterday".

Optional and supplier independent: it needs a sensor with yesterday's grid
import (kWh), and preferably one with yesterday's cost. If that cost excludes
the energy tax while the import price includes it, a third sensor gives the
tax per kWh.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import CONF_REFERENCE_EUR, CONF_REFERENCE_KWH, CONF_REFERENCE_TAX, DOMAIN
from .core.adapters import parse_number
from .core.ledger import Ledger
from .core.validate import (
    MAX_UNPRICED_KWH,
    MEASUREMENT,
    PENDING,
    PRICE,
    DayCheck,
    LedgerDay,
    Reference,
    accept_reading,
    compare,
    reading_date,
)

_LOGGER = logging.getLogger(__name__)

NO_REFERENCE = "no_reference"
MAX_AGE = timedelta(days=3)  # no supplier figure for this long: say so
START_SLACK = timedelta(minutes=5)  # first sample this late still counts as a whole day
ISSUE_ID = "validation_failed"


class Validator:
    def __init__(self, hass: HomeAssistant, config: dict[str, Any], ledger: Ledger) -> None:
        self.hass = hass
        self.config = config
        self.ledger = ledger
        self.checks: list[DayCheck] = []
        self.listeners: list[Callable[[], None]] = []
        self._seen: Reference | None = None
        self._busy = False
        self._started = False

    @property
    def enabled(self) -> bool:
        return bool(self.config.get(CONF_REFERENCE_KWH))

    @property
    def last_checked(self) -> DayCheck | None:
        return next((c for c in reversed(self.checks) if c.checked), None)

    @property
    def status(self) -> str:
        last = self.last_checked
        if last is None or dt_util.now().date() - last.day > MAX_AGE:
            return NO_REFERENCE
        return last.status

    # -- reading the supplier's sensors -----------------------------------
    def _read(self) -> tuple[float | None, float | None, Any] | None:
        state = self.hass.states.get(self.config[CONF_REFERENCE_KWH])
        kwh = parse_number(state.state) if state else None
        if kwh is None:
            return None
        eur = None
        if eur_id := self.config.get(CONF_REFERENCE_EUR):
            eur_state = self.hass.states.get(eur_id)
            eur = parse_number(eur_state.state) if eur_state else None
            if eur is None:
                return None  # wait until both are there
        return kwh, eur, reading_date(state.attributes)

    # -- comparison (executor) --------------------------------------------
    def _tax(self, start: datetime, end: datetime) -> float | None:
        """Average tax on that day; the nearest later value if it was not recorded yet."""
        source = self.config.get(CONF_REFERENCE_TAX)
        if not source:
            return 0.0
        slots = self.ledger.price_map("tax", start, end, source)
        if slots:
            return sum(slots.values()) / len(slots)
        # only within the same calendar year: rates change on 1 January
        year_end = dt_util.start_of_local_day(dt_util.as_local(start).replace(year=dt_util.as_local(start).year + 1, month=1, day=1))
        later = self.ledger.price_map("tax", end, year_end, source)
        return later[min(later)] if later else None

    def _compare_all(self) -> list[DayCheck]:
        first = self.ledger.first_sample_end()
        settled = self.ledger.cached_until()
        out: list[DayCheck] = []
        for ref in self.ledger.references():
            start = dt_util.start_of_local_day(ref.day).astimezone(timezone.utc)
            end = dt_util.start_of_local_day(ref.day + timedelta(days=1)).astimezone(timezone.utc)
            if first is None or first >= end:
                continue  # from before the ledger existed
            m = self.ledger.sum_hours(start, end)
            out.append(compare(ref, LedgerDay(
                kwh=m.get("import_kwh", 0.0),
                eur=m.get("import_eur", 0.0),
                complete=first <= start + START_SLACK and m.get("unpriced_kwh", 0.0) <= MAX_UNPRICED_KWH,
                settled=settled is not None and settled >= end,
                tax_per_kwh=self._tax(start, end),
            )))
        return out

    def _store(self, now: datetime, reading: tuple[float | None, float | None, Any]) -> bool:
        kwh, eur, dated = reading
        yesterday = now.date() - timedelta(days=1)
        older = [r for r in self.ledger.references() if r.day < yesterday]
        ref = accept_reading(now, kwh, eur, dated, older[-1] if older else None)
        return ref is not None and self.ledger.add_reference(ref, self.config[CONF_REFERENCE_KWH])

    # -- running -----------------------------------------------------------
    @callback
    def schedule(self) -> None:
        self.hass.async_create_task(self.async_check())

    async def async_check(self) -> None:
        """Pick up a new supplier figure and redo the comparison when needed."""
        if self._busy:
            return
        self._busy = True
        try:
            new = False
            if (reading := self._read()) is not None:
                new = await self.hass.async_add_executor_job(self._store, dt_util.now(), reading)
            if new or not self._started or any(c.status == PENDING for c in self.checks):
                checks = await self.hass.async_add_executor_job(self._compare_all)
                changed = checks != self.checks or not self._started
                self.checks = checks
                self._started = True
                if changed:
                    self._publish()
            self._update_issue()
        except Exception:  # noqa: BLE001 - validation must never disturb the measurement
            _LOGGER.exception("Validation failed")
        finally:
            self._busy = False
        for listener in self.listeners:
            listener()

    @callback
    def stop(self) -> None:
        """On unload: no listeners, and no issue left behind when validation is switched off."""
        self.listeners.clear()
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_ID)

    @callback
    def _update_issue(self) -> None:
        last = self.last_checked
        if last is None or self.status not in (MEASUREMENT, PRICE):
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_ID)
            return
        ir.async_create_issue(
            self.hass, DOMAIN, ISSUE_ID,
            is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key=f"{ISSUE_ID}_{last.status}",
            translation_placeholders={
                "day": last.day.isoformat(),
                "ledger_kwh": f"{last.ledger_kwh:.3f}",
                "supplier_kwh": f"{last.reference_kwh:.3f}",
                "ledger_eur": "-" if last.ledger_eur is None else f"{last.ledger_eur:.2f}",
                "supplier_eur": "-" if last.reference_eur is None else f"{last.reference_eur:.2f}",
            },
        )

    @callback
    def _publish(self) -> None:
        """Long-term statistics on the day itself: ``change`` = that day, ``sum`` = running total."""
        if "recorder" not in self.hass.config.components:
            return
        from homeassistant.components.recorder.models import (  # noqa: PLC0415
            StatisticData, StatisticMeanType, StatisticMetaData,
        )
        from homeassistant.components.recorder.statistics import async_add_external_statistics  # noqa: PLC0415

        for key, name, unit, unit_class in (
            ("kwh", "Validation difference energy", "kWh", "energy"),
            ("eur", "Validation difference cost", "EUR", None),
        ):
            rows: list[StatisticData] = []
            total = 0.0
            for c in self.checks:
                value = c.diff_kwh if key == "kwh" else c.diff_eur
                start = dt_util.start_of_local_day(c.day)
                if not c.checked or value is None or start.minute:
                    continue  # statistics must start on a whole hour (UTC)
                total += value
                rows.append(StatisticData(start=start, state=value, sum=total))
            if rows:
                async_add_external_statistics(self.hass, StatisticMetaData(
                    mean_type=StatisticMeanType.NONE, has_sum=True, name=name, source=DOMAIN,
                    statistic_id=f"{DOMAIN}:validation_{key}", unit_class=unit_class,
                    unit_of_measurement=unit,
                ), rows)
