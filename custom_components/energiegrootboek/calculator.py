"""Allocation results for today, this month and this year, from the ledger.

Completed hours are computed once and cached per hour in the ledger
(``hour_totals``). Only the recent, not yet settled part is recomputed on
every tick. When a setting that affects the calculation changes (or the
rules change, see ``RULES_VERSION``), the cache is dropped and rebuilt from
the samples and prices, so the results always follow the current rules.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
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
from .core.preview import (
    Totals,
    add_metrics,
    allocate,
    by_slot,
    from_metrics,
    hour_start,
    intervals_from_rows,
    price_lookup,
    shape_solar,
    to_metrics,
)

_LOGGER = logging.getLogger(__name__)

RULES_VERSION = "1"  # bump when the allocation rules change: the cache is rebuilt
LEAD_IN = timedelta(hours=2)  # solar steps and carry-over reach back this far
SETTLE = timedelta(hours=3)  # hours older than this no longer change: cache them
CHUNK = timedelta(days=7)
HOUR = timedelta(hours=1)
PERIODS = ("today", "month", "year")

# settings that change the outcome of the calculation
_CALC_KEYS = (
    "grid_mode", "grid_import", "grid_export", "grid_net", "grid_power", "grid_invert",
    "solar", "solar_power", "extra_solar", "consumers",
    CONF_PRICE_IMPORT, CONF_PRICE_EXPORT, CONF_EXPORT_FEE, CONF_EXPORT_FACTOR,
)

SCALARS = ["import_kwh", "export_kwh", "solar_kwh", "solar_self_kwh", "house_kwh",
           "house_solar_kwh", "imbalance_kwh", "unpriced_kwh", "import_eur", "export_eur"]


def cache_key(config: dict[str, Any]) -> str:
    relevant = {k: config.get(k) for k in _CALC_KEYS}
    raw = json.dumps({"rules": RULES_VERSION, **relevant}, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def period_starts(now: datetime) -> dict[str, datetime]:
    day0 = dt_util.start_of_local_day(now)
    return {
        "today": day0,
        "month": day0.replace(day=1),
        "year": day0.replace(month=1, day=1),
    }


class Calculator:
    def __init__(self, hass: HomeAssistant, config: dict[str, Any], ledger: Ledger) -> None:
        self.hass = hass
        self.config = config
        self.ledger = ledger
        self.periods: dict[str, Totals] = {p: Totals() for p in PERIODS}
        self.starts: dict[str, datetime | None] = {p: None for p in PERIODS}
        self.settled_until: datetime | None = None
        self.current_import_price: float | None = None
        self.current_export_price: float | None = None
        self.listeners: list[Callable[[], None]] = []
        self._busy = False
        self._again = False

    @property
    def today(self) -> Totals:
        return self.periods["today"]

    @property
    def month(self) -> Totals:
        return self.periods["month"]

    # -- calculation (executor) -----------------------------------------
    def _lookups(self, start: datetime, end: datetime):
        fee = float(self.config.get(CONF_EXPORT_FEE, DEFAULT_EXPORT_FEE))
        factor = float(self.config.get(CONF_EXPORT_FACTOR, DEFAULT_EXPORT_FACTOR))
        imp = price_lookup(self.ledger.price_map("import", start, end, self.config.get(CONF_PRICE_IMPORT)))
        exp_src = self.config.get(CONF_PRICE_EXPORT)
        if exp_src:
            exp = price_lookup(self.ledger.price_map("export", start, end, exp_src), fee, factor)
        else:
            exp = lambda ts: 0.0  # noqa: E731 - no export price configured
        return imp, exp

    def _hours(self, start: datetime, end: datetime) -> dict[datetime, Totals]:
        """Totals per UTC hour for [start, end); a lead-in feeds shaping and carry-over."""
        lead = start - LEAD_IN
        imp, exp = self._lookups(lead, end)
        rows = self.ledger.rows_between(lead, end)
        quarters = by_slot(shape_solar(intervals_from_rows(rows)))
        hours = allocate(quarters, imp, exp, bucket=hour_start)
        return {h: t for h, t in hours.items() if start <= h < end}

    def _update_cache(self, now: datetime) -> datetime:
        """Compute and store all settled hours that are not cached yet."""
        key = cache_key(self.config)
        if self.ledger.cache_key() != key:
            _LOGGER.info("Settings or rules changed: rebuilding the hour cache")
            self.ledger.reset_cache(key)
        settled = hour_start(now - SETTLE)
        start = self.ledger.cached_until()
        if start is None:
            first = self.ledger.first_sample_end()
            if first is None:
                return settled
            start = hour_start(first - timedelta(seconds=1))
        while start < settled:
            end = min(start + CHUNK, settled)
            # look ahead, so export carried over the chunk end is still matched
            hours = self._hours(start, min(end + LEAD_IN, now))
            store: dict[datetime, dict[str, float]] = {}
            h = start
            while h < end:
                store[h] = to_metrics(hours[h]) if h in hours else {}
                h += HOUR
            self.ledger.store_hours(store)
            start = end
        return settled

    def _live(self, start: datetime, now: datetime) -> dict[str, float]:
        return add_metrics(*(to_metrics(t) for t in self._hours(start, now).values()))

    def compute(self, now: datetime) -> tuple[dict[str, Totals], dict[str, datetime], datetime]:
        settled = self._update_cache(now)
        starts = {p: s.astimezone(timezone.utc) for p, s in period_starts(now).items()}
        live: dict[datetime, dict[str, float]] = {}
        out: dict[str, Totals] = {}
        for period, s in starts.items():
            if s >= settled:
                if s not in live:
                    live[s] = self._live(s, now)
                metrics = live[s]
            else:
                if settled not in live:
                    live[settled] = self._live(settled, now)
                metrics = add_metrics(self.ledger.sum_hours(s, settled), live[settled])
            out[period] = from_metrics(metrics)
        imp, exp = self._lookups(now - HOUR, now + HOUR)
        utc_now = dt_util.utcnow()
        self.current_import_price = imp(utc_now)
        self.current_export_price = exp(utc_now)
        return out, starts, settled

    async def async_refresh(self, force_month: bool = False) -> None:
        """Recalculate; requests during a running calculation are coalesced into one more run."""
        if self._busy:
            self._again = True
            return
        self._busy = True
        try:
            while True:
                self._again = False
                # ledger timestamps are truncated to whole seconds: look 1 s ahead
                now = dt_util.utcnow() + timedelta(seconds=1)
                try:
                    periods, starts, settled = await self.hass.async_add_executor_job(self.compute, now)
                    self.periods = periods
                    self.starts = {p: dt_util.as_local(s) for p, s in starts.items()}
                    self.settled_until = settled
                except Exception:  # noqa: BLE001 - keep the sampler running
                    _LOGGER.exception("Calculation failed")
                if not self._again:
                    break
        finally:
            self._busy = False
        for listener in self.listeners:
            listener()

    # -- export ----------------------------------------------------------
    def export_csv(self, path: str, start: datetime, end: datetime, period: str) -> int:
        """Write totals per hour/day/month (local time) to CSV; returns the number of rows."""
        now = dt_util.utcnow() + timedelta(seconds=1)
        settled = self._update_cache(now)
        end = min(end, now)
        rows: list[tuple[datetime, dict[str, float], bool]] = [
            (h, m, True) for h, m in self.ledger.hours(start, min(end, settled))
        ]
        if end > settled:
            live = self._hours(max(start, settled), end)
            rows += [(h, to_metrics(t), False) for h, t in sorted(live.items())]

        def label(h: datetime) -> str:
            local = dt_util.as_local(h)
            if period == "hour":
                return local.strftime("%Y-%m-%d %H:00")
            if period == "month":
                return local.strftime("%Y-%m")
            return local.strftime("%Y-%m-%d")

        groups: dict[str, list[Any]] = {}
        for h, m, final in rows:
            g = groups.setdefault(label(h), [{}, True])
            g[0] = add_metrics(g[0], m)
            g[1] = g[1] and final
        consumer_keys = sorted({k for g in groups.values() for k in g[0] if ":" in k})
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow([period, "final", *SCALARS, "net_eur", "house_eur", *consumer_keys])
            for name in sorted(groups):
                m, final = groups[name]
                t = from_metrics(m)
                w.writerow([
                    name, "yes" if final else "no",
                    *(round(m.get(k, 0.0), 6) for k in SCALARS),
                    round(t.net_eur, 6), round(t.house_eur, 6),
                    *(round(m.get(k, 0.0), 6) for k in consumer_keys),
                ])
        return len(groups)
