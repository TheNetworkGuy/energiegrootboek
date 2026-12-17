"""Preview allocation (pure Python).

A first, simple version of the calculation core, meant for validation
dashboards while the full core (phase 2) is built:

- per sample interval, solar goes to the house first, the rest to the
  consumers (pro rata), whatever remains was exported
- consumer energy from the grid costs the import price of that slot
  (negative prices count), consumer energy from solar costs the export
  price of that slot, never below 0
- no battery yet

The allocation runs per quarter hour (the price slot), not per sample:
meters do not update at the same moment, and some count in coarse steps
(0.1 kWh). Export that is not yet explained by solar is carried over to the
next quarters, so solar that shows up later on a coarse counter is matched
with the export it caused. Whatever cannot be matched within ``CARRY_SLOTS``
quarters, and consumers larger than the measured load, is counted as
``imbalance``; over a day it should be close to zero.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

SLOT = timedelta(minutes=15)
CARRY_SLOTS = 8  # carry unexplained export for at most two hours


def slot_start(ts: datetime) -> datetime:
    ts = ts.astimezone(timezone.utc)
    return ts.replace(minute=ts.minute - ts.minute % 15, second=0, microsecond=0)


@dataclass
class Interval:
    end: datetime
    import_kwh: float = 0.0
    export_kwh: float = 0.0
    solar_kwh: float = 0.0
    consumers: dict[str, float] = field(default_factory=dict)
    # per solar installation ('' = main): counter energy and timing-sensor energy (see shape_solar)
    solar_parts: dict[str, float] = field(default_factory=dict)
    solar_power_parts: dict[str, float] = field(default_factory=dict)


@dataclass
class Totals:
    import_kwh: float = 0.0
    export_kwh: float = 0.0
    solar_kwh: float = 0.0
    solar_self_kwh: float = 0.0
    house_kwh: float = 0.0
    house_solar_kwh: float = 0.0
    imbalance_kwh: float = 0.0
    unpriced_kwh: float = 0.0
    import_eur: float = 0.0
    export_eur: float = 0.0
    consumers_kwh: dict[str, float] = field(default_factory=dict)
    consumers_solar_kwh: dict[str, float] = field(default_factory=dict)
    consumers_grid_kwh: dict[str, float] = field(default_factory=dict)
    consumers_eur: dict[str, float] = field(default_factory=dict)

    @property
    def net_eur(self) -> float:
        """What the supplier charges for energy (without fixed costs)."""
        return self.import_eur - self.export_eur

    @property
    def house_eur(self) -> float:
        """House = supplier bill minus everything allocated to consumers."""
        return self.net_eur - sum(self.consumers_eur.values())


def allocate(
    intervals: Iterable[Interval],
    import_price: Callable[[datetime], float | None],
    export_price: Callable[[datetime], float | None],
    bucket: Callable[[datetime], Any] | None = None,
) -> Any:
    """Allocate energy and cost. Returns one Totals, or with ``bucket`` a dict
    of Totals keyed by ``bucket(interval end − 1 s)`` (e.g. per hour). The
    carry-over runs across buckets, exactly as without them."""
    single = Totals()
    buckets: dict[Any, Totals] = {}
    t = single
    carry: list[float] = []  # unexplained export per earlier quarter, oldest first
    for iv in intervals:
        if bucket is not None:
            t = buckets.setdefault(bucket(iv.end - timedelta(seconds=1)), Totals())
        imp, exp, solar = iv.import_kwh, iv.export_kwh, iv.solar_kwh
        consumers = {k: max(v, 0.0) for k, v in iv.consumers.items()}
        cons_total = sum(consumers.values())

        # this quarter's export first, then older unexplained export (oldest first)
        solar_self = max(solar - exp, 0.0)
        carry.append(max(exp - solar, 0.0))
        for i in range(len(carry) - 1):
            take = min(carry[i], solar_self)
            carry[i] -= take
            solar_self -= take
        imbalance = 0.0
        while len(carry) > CARRY_SLOTS:
            imbalance += carry.pop(0)
        load = imp + solar_self
        house = load - cons_total
        if house < 0:
            imbalance += -house
            house = 0.0
        house_solar = min(house, solar_self)
        rest_solar = solar_self - house_solar

        when = iv.end - timedelta(seconds=30)
        p_imp = import_price(when)
        p_exp = export_price(when)
        if p_imp is None and (imp or cons_total):
            t.unpriced_kwh += imp
        if p_exp is None and exp:
            t.unpriced_kwh += exp

        t.import_kwh += imp
        t.export_kwh += exp
        t.solar_kwh += solar
        t.solar_self_kwh += solar_self
        t.house_kwh += house
        t.house_solar_kwh += house_solar
        t.imbalance_kwh += imbalance
        t.import_eur += imp * (p_imp or 0.0)
        t.export_eur += exp * (p_exp or 0.0)

        for name, kwh in consumers.items():
            share = kwh / cons_total if cons_total else 0.0
            from_solar = min(kwh, rest_solar * share)
            from_grid = kwh - from_solar
            eur = from_grid * (p_imp or 0.0) + from_solar * max(p_exp or 0.0, 0.0)
            t.consumers_kwh[name] = t.consumers_kwh.get(name, 0.0) + kwh
            t.consumers_solar_kwh[name] = t.consumers_solar_kwh.get(name, 0.0) + from_solar
            t.consumers_grid_kwh[name] = t.consumers_grid_kwh.get(name, 0.0) + from_grid
            t.consumers_eur[name] = t.consumers_eur.get(name, 0.0) + eur
    t.imbalance_kwh += sum(carry)  # still unexplained at the end of the period
    return buckets if bucket is not None else single




def intervals_from_rows(rows: Iterable[tuple[str, str, float, float]]) -> list[Interval]:
    """Group ledger rows (ts_end, channel, pos, neg) by tick into intervals."""
    by_end: dict[str, Interval] = {}
    for ts_end, channel, pos, neg in rows:
        iv = by_end.get(ts_end)
        if iv is None:
            iv = by_end[ts_end] = Interval(datetime.fromisoformat(ts_end))
        if channel in ("grid_import",):
            iv.import_kwh += pos
        elif channel == "grid_export":
            iv.export_kwh += pos
        elif channel == "grid":
            iv.import_kwh += pos
            iv.export_kwh += neg
        elif channel == "solar" or channel.startswith("solar:"):
            key = channel.split(":", 1)[1] if ":" in channel else ""
            iv.solar_kwh += pos
            iv.solar_parts[key] = iv.solar_parts.get(key, 0.0) + pos
        elif channel == "solar_power" or channel.startswith("solar_power:"):
            key = channel.split(":", 1)[1] if ":" in channel else ""
            iv.solar_power_parts[key] = iv.solar_power_parts.get(key, 0.0) + pos
        elif channel.startswith("consumer:"):
            name = channel.split(":", 1)[1]
            iv.consumers[name] = iv.consumers.get(name, 0.0) + pos
    return [by_end[k] for k in sorted(by_end)]


def shape_solar(intervals: list[Interval]) -> list[Interval]:
    """Spread coarse solar counters over time using power sensors' profiles.

    Per installation, the counter gives the exact energy and its power
    sensor (integrated per sample) only the timing. Each counter step is
    spread over the samples since the previous step, in proportion to the
    integrated power. After the last step the power sensor's energy is used
    provisionally; it is replaced as soon as the next step arrives (the
    preview is always recomputed from the ledger). Installations without a
    power sensor keep their counter values.
    """
    keys = {k for iv in intervals for k, v in iv.solar_power_parts.items() if v}
    if not keys:
        return intervals
    shaped = [dict(iv.solar_parts) for iv in intervals]
    for key in keys:
        window: list[int] = []
        for i, iv in enumerate(intervals):
            shaped[i][key] = 0.0
            window.append(i)
            step = iv.solar_parts.get(key, 0.0)
            if step <= 0:
                continue
            weight = sum(intervals[j].solar_power_parts.get(key, 0.0) for j in window)
            if weight > 0:
                for j in window:
                    shaped[j][key] += step * intervals[j].solar_power_parts.get(key, 0.0) / weight
            else:
                shaped[i][key] += step
            window = []
        for j in window:  # after the last step: provisional, from the power sensor
            shaped[j][key] += intervals[j].solar_power_parts.get(key, 0.0)
    return [
        Interval(iv.end, iv.import_kwh, iv.export_kwh, sum(parts.values()), dict(iv.consumers),
                 parts, dict(iv.solar_power_parts))
        for iv, parts in zip(intervals, shaped)
    ]


def by_slot(intervals: Iterable[Interval]) -> list[Interval]:
    """Merge sample intervals into one interval per quarter hour (price slot)."""
    slots: dict[datetime, Interval] = {}
    for iv in intervals:
        start = slot_start(iv.end - timedelta(seconds=1))
        q = slots.get(start)
        if q is None:
            q = slots[start] = Interval(start + SLOT)
        q.import_kwh += iv.import_kwh
        q.export_kwh += iv.export_kwh
        q.solar_kwh += iv.solar_kwh
        for name, kwh in iv.consumers.items():
            q.consumers[name] = q.consumers.get(name, 0.0) + kwh
    return [slots[k] for k in sorted(slots)]


def price_lookup(
    slots: dict[datetime, float], fee: float = 0.0, factor: float = 1.0
) -> Callable[[datetime], float | None]:
    """Lookup by slot start (UTC); price = (stored + fee) × factor."""
    def lookup(ts: datetime) -> float | None:
        raw = slots.get(slot_start(ts))
        return None if raw is None else (raw + fee) * factor
    return lookup


def hour_start(ts: datetime) -> datetime:
    return ts.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


_SCALARS = ("import_kwh", "export_kwh", "solar_kwh", "solar_self_kwh", "house_kwh", "house_solar_kwh",
            "imbalance_kwh", "unpriced_kwh", "import_eur", "export_eur")
_PER_CONSUMER = ("consumers_kwh", "consumers_solar_kwh", "consumers_grid_kwh", "consumers_eur")


def to_metrics(t: Totals) -> dict[str, float]:
    """Flatten Totals into metric → value (consumers as 'consumers_kwh:<slug>')."""
    out = {k: getattr(t, k) for k in _SCALARS}
    for field_name in _PER_CONSUMER:
        for name, v in getattr(t, field_name).items():
            out[f"{field_name}:{name}"] = v
    return out


def from_metrics(m: dict[str, float]) -> Totals:
    t = Totals(**{k: m.get(k, 0.0) for k in _SCALARS})
    for key, v in m.items():
        if ":" in key:
            field_name, name = key.split(":", 1)
            if field_name in _PER_CONSUMER:
                getattr(t, field_name)[name] = v
    return t


def add_metrics(*parts: dict[str, float]) -> dict[str, float]:
    out: dict[str, float] = {}
    for p in parts:
        for k, v in p.items():
            out[k] = out.get(k, 0.0) + v
    return out
