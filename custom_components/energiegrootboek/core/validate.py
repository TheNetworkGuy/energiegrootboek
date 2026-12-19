"""Compare the ledger per day with what the supplier reports (pure Python).

The supplier's figure for "yesterday" arrives some hours after midnight. Until
then the sensor may still show the day before, or 0. ``accept_reading``
decides which day a reading belongs to, or that it must be ignored.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

MARGIN = 0.01  # 1% per day ...
MIN_KWH = 0.10  # ... but never stricter than this
MIN_EUR = 0.10
MAX_UNPRICED_KWH = 0.01
UNDATED_FROM_HOUR = 2  # undated readings before this hour may still be the day before

OK = "ok"
MEASUREMENT = "measurement"  # the energy differs: a meter
PRICE = "price"  # the energy matches, the amount does not: a price or setting
PENDING = "pending"  # the ledger has not settled this day yet
INCOMPLETE = "incomplete"  # the ledger did not measure or price the whole day


@dataclass(frozen=True)
class Reference:
    day: date
    kwh: float
    eur: float | None = None


@dataclass(frozen=True)
class LedgerDay:
    kwh: float
    eur: float  # all-in import cost
    complete: bool = True
    settled: bool = True
    tax_per_kwh: float | None = 0.0  # in the ledger's price, not in the reference; None = unknown


@dataclass(frozen=True)
class DayCheck:
    day: date
    status: str
    ledger_kwh: float
    reference_kwh: float
    ledger_eur: float | None  # without the tax
    reference_eur: float | None

    @property
    def diff_kwh(self) -> float:
        return self.ledger_kwh - self.reference_kwh

    @property
    def diff_eur(self) -> float | None:
        if self.ledger_eur is None or self.reference_eur is None:
            return None
        return self.ledger_eur - self.reference_eur

    @property
    def checked(self) -> bool:
        return self.status in (OK, MEASUREMENT, PRICE)


def margin(reference: float, minimum: float) -> float:
    return max(abs(reference) * MARGIN, minimum)


def compare(ref: Reference, led: LedgerDay) -> DayCheck:
    eur = None if led.tax_per_kwh is None else led.eur - led.kwh * led.tax_per_kwh
    if not led.settled:
        status = PENDING
    elif not led.complete:
        status = INCOMPLETE
    elif abs(led.kwh - ref.kwh) > margin(ref.kwh, MIN_KWH):
        status = MEASUREMENT
    elif eur is not None and ref.eur is not None and abs(eur - ref.eur) > margin(ref.eur, MIN_EUR):
        status = PRICE
    else:
        status = OK
    return DayCheck(ref.day, status, led.kwh, ref.kwh, eur, ref.eur)


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name)
    value = getattr(obj, name, None)
    return None if callable(value) else value


def reading_date(attributes: Mapping[str, Any]) -> date | None:
    """The day a reading is about, if an attribute holds dated items.

    Some integrations attach the underlying intervals: an object or mapping
    with ``items``, each with a ``date``. Only used if all dates agree.
    """
    for value in attributes.values():
        items = _field(value, "items")
        if not isinstance(items, (list, tuple)) or not items:
            continue
        dates = {str(_field(i, "date"))[:10] for i in items}
        if len(dates) == 1:
            try:
                return date.fromisoformat(dates.pop())
            except ValueError:
                continue
    return None


def accept_reading(
    now: datetime,
    kwh: float | None,
    eur: float | None,
    dated: date | None,
    previous: Reference | None,
) -> Reference | None:
    """Turn a "yesterday" reading into a Reference, or None to ignore it.

    ``now`` is local time; ``previous`` is the last stored reference of a day
    before yesterday.
    """
    yesterday = now.date() - timedelta(days=1)
    if kwh is None or kwh < 0:
        return None
    if dated is not None:
        return Reference(dated, kwh, eur) if dated <= yesterday else None
    if kwh == 0 or now.hour < UNDATED_FROM_HOUR:
        return None
    if previous is not None and (previous.kwh, previous.eur) == (kwh, eur):
        return None  # still the figure of an earlier day
    return Reference(yesterday, kwh, eur)
