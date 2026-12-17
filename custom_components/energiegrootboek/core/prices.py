"""Price slot parsing (pure Python).

Dynamic-price integrations expose a list of upcoming slots as an attribute,
typically ``[{"from": dt, "till": dt, "price": 0.21}, ...]``. Key names differ
per integration, so several common spellings are accepted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

START_KEYS = ("from", "start", "start_time", "starts_at")
END_KEYS = ("till", "end", "end_time", "ends_at")
PRICE_KEYS = ("price", "value", "total", "price_ct_per_kwh")


@dataclass(frozen=True)
class PriceSlot:
    start: datetime
    end: datetime
    eur_per_kwh: float


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        return None  # refuse naive timestamps: ambiguous around DST
    return dt


def _pick(item: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in item:
            return item[key]
    return None


def parse_slots(raw: Any, default_length: timedelta = timedelta(minutes=15)) -> list[PriceSlot]:
    """Parse a prices attribute into sorted, validated slots.

    Slots without a usable start or price are skipped. A missing end is filled
    with ``default_length``. Overlapping duplicates keep the first occurrence.
    """
    if not isinstance(raw, (list, tuple)):
        return []
    slots: dict[datetime, PriceSlot] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        start = _as_datetime(_pick(item, START_KEYS))
        if start is None:
            continue
        end = _as_datetime(_pick(item, END_KEYS)) or start + default_length
        if end <= start:
            continue
        price_raw = _pick(item, PRICE_KEYS)
        try:
            price = float(price_raw)
        except (TypeError, ValueError):
            continue
        if price != price:
            continue
        key = start.astimezone(timezone.utc)
        slots.setdefault(key, PriceSlot(start, end, price))
    return sorted(slots.values(), key=lambda s: s.start)


def price_at(slots: list[PriceSlot], ts: datetime) -> float | None:
    """Return the price of the slot containing ``ts``, or None."""
    for slot in slots:
        if slot.start <= ts < slot.end:
            return slot.eur_per_kwh
    return None
