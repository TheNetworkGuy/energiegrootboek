"""Universal metering adapters.

Pure Python, no Home Assistant imports, so everything here is unit tested.

Every adapter turns raw readings (a cumulative counter or an instantaneous
power value) into energy deltas in kWh for the interval since the previous
reading, together with a quality flag:

- ``ok``       normal reading
- ``baseline`` first reading, no delta yet
- ``reset``    the counter went back to (near) zero; the new value is taken as
               the energy since the reset
- ``gap``      the interval is longer than ``gap_seconds``. For counters the
               energy is still exact (it is cumulative), only its timing is
               spread over the gap. For power sensors the energy over the gap is
               unknown and NOT counted.
- ``suspect``  implausibly large delta; recorded, but excluded by the core
- ``unavailable`` no usable value; nothing recorded
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

ENERGY_UNITS = {"wh": 0.001, "kwh": 1.0, "mwh": 1000.0}
POWER_UNITS = {"w": 0.001, "kw": 1.0, "mw": 1000.0}

OK = "ok"
BASELINE = "baseline"
RESET = "reset"
GAP = "gap"
SUSPECT = "suspect"
UNAVAILABLE = "unavailable"


def unit_kind(unit: str | None) -> str | None:
    """Return 'energy', 'power' or None for a unit of measurement."""
    if unit is None:
        return None
    u = unit.strip().lower()
    if u in ENERGY_UNITS:
        return "energy"
    if u in POWER_UNITS:
        return "power"
    return None


def parse_number(raw: Any) -> float | None:
    """Parse a Home Assistant state into a float, or None when unusable."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
    else:
        text = str(raw).strip().lower()
        if text in ("", "unknown", "unavailable", "none", "nan"):
            return None
        try:
            value = float(text)
        except ValueError:
            return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


@dataclass
class Delta:
    """Energy for one interval, split by direction."""

    start: datetime | None
    end: datetime
    positive_kwh: float = 0.0
    negative_kwh: float = 0.0
    quality: str = OK

    @property
    def usable(self) -> bool:
        return self.quality in (OK, RESET, GAP)


@dataclass
class CounterAdapter:
    """A cumulative counter that only goes up (meter reading in kWh/Wh/MWh).

    Small decreases (meter noise, rounding) are ignored without moving the
    reference down. A drop to below ``reset_ratio`` of the last value counts as
    a counter reset.
    """

    unit: str = "kWh"
    gap_seconds: float = 300.0
    max_kwh_per_hour: float = 60.0
    reset_ratio: float = 0.5
    last_value: float | None = None
    last_ts: datetime | None = None

    def _factor(self) -> float:
        return ENERGY_UNITS[self.unit.strip().lower()]

    def update(self, raw: Any, ts: datetime) -> Delta:
        value = parse_number(raw)
        if value is None:
            return Delta(self.last_ts, ts, quality=UNAVAILABLE)
        value_kwh = value * self._factor()
        if self.last_value is None or self.last_ts is None:
            self.last_value, self.last_ts = value_kwh, ts
            return Delta(None, ts, quality=BASELINE)

        start = self.last_ts
        seconds = (ts - start).total_seconds()
        if seconds < 0:
            return Delta(start, ts, quality=UNAVAILABLE)
        if seconds == 0:
            # same moment again (e.g. a reload right after the final tick): nothing to book
            return Delta(start, ts)

        diff = value_kwh - self.last_value
        quality = GAP if seconds > self.gap_seconds else OK
        if diff < 0:
            if value_kwh < self.last_value * self.reset_ratio:
                diff = value_kwh
                quality = RESET
            else:
                # noise: keep the higher reference, record nothing
                self.last_ts = ts
                return Delta(start, ts, quality=quality)

        hours = max(seconds / 3600.0, 1 / 60)
        if diff > self.max_kwh_per_hour * hours:
            quality = SUSPECT

        self.last_value, self.last_ts = value_kwh, ts
        return Delta(start, ts, positive_kwh=diff, quality=quality)

    def state(self) -> dict[str, Any]:
        return {"last_value": self.last_value, "last_ts": _iso(self.last_ts)}

    def restore(self, data: dict[str, Any]) -> None:
        self.last_value = data.get("last_value")
        self.last_ts = _from_iso(data.get("last_ts"))


@dataclass
class NetCounterAdapter:
    """A counter that goes up with import and down with export (import − export).

    An increase is booked as positive (import), a decrease as negative
    (export). Resets cannot be told apart from export, so a jump larger than
    ``max_kwh_per_hour`` in either direction is flagged ``suspect``.
    """

    unit: str = "kWh"
    gap_seconds: float = 300.0
    max_kwh_per_hour: float = 60.0
    invert: bool = False
    last_value: float | None = None
    last_ts: datetime | None = None

    def update(self, raw: Any, ts: datetime) -> Delta:
        value = parse_number(raw)
        if value is None:
            return Delta(self.last_ts, ts, quality=UNAVAILABLE)
        value_kwh = value * ENERGY_UNITS[self.unit.strip().lower()]
        if self.invert:
            value_kwh = -value_kwh
        if self.last_value is None or self.last_ts is None:
            self.last_value, self.last_ts = value_kwh, ts
            return Delta(None, ts, quality=BASELINE)
        start = self.last_ts
        seconds = (ts - start).total_seconds()
        if seconds < 0:
            return Delta(start, ts, quality=UNAVAILABLE)
        if seconds == 0:
            # same moment again (e.g. a reload right after the final tick): nothing to book
            return Delta(start, ts)
        diff = value_kwh - self.last_value
        quality = GAP if seconds > self.gap_seconds else OK
        hours = max(seconds / 3600.0, 1 / 60)
        if abs(diff) > self.max_kwh_per_hour * hours:
            quality = SUSPECT
        self.last_value, self.last_ts = value_kwh, ts
        if diff >= 0:
            return Delta(start, ts, positive_kwh=diff, quality=quality)
        return Delta(start, ts, negative_kwh=-diff, quality=quality)

    def state(self) -> dict[str, Any]:
        return {"last_value": self.last_value, "last_ts": _iso(self.last_ts)}

    def restore(self, data: dict[str, Any]) -> None:
        self.last_value = data.get("last_value")
        self.last_ts = _from_iso(data.get("last_ts"))


@dataclass
class PowerAdapter:
    """Integrates an instantaneous power sensor (W/kW) to energy.

    Uses the left Riemann sum: the power reported at the start of an interval
    holds until the next reading. That is exact for sensors that only report
    on change. The sampler calls ``update`` on every state change AND on every
    tick, so a constant value still gets integrated.

    ``signed`` sensors split into positive and negative energy. With
    ``invert`` the sign convention is flipped (e.g. a battery that reports
    discharge as positive while you configured positive = charge).
    Readings within ``deadband_w`` of zero count as zero.
    """

    unit: str = "W"
    signed: bool = False
    invert: bool = False
    deadband_w: float = 0.0
    gap_seconds: float = 300.0
    last_kw: float | None = None
    last_ts: datetime | None = None
    _pending_gap: bool = field(default=False, repr=False)

    def _to_kw(self, value: float) -> float:
        kw = value * POWER_UNITS[self.unit.strip().lower()]
        if self.invert:
            kw = -kw
        if abs(kw) * 1000.0 < self.deadband_w:
            kw = 0.0
        if not self.signed and kw < 0:
            kw = 0.0
        return kw

    def update(self, raw: Any, ts: datetime) -> Delta:
        value = parse_number(raw)
        if value is None:
            # stop integrating: we no longer know the power
            start = self.last_ts
            self.last_kw = None
            self._pending_gap = True
            return Delta(start, ts, quality=UNAVAILABLE)
        kw = self._to_kw(value)
        if self.last_kw is None or self.last_ts is None:
            quality = GAP if self._pending_gap else BASELINE
            start = self.last_ts
            self.last_kw, self.last_ts = kw, ts
            self._pending_gap = False
            return Delta(start, ts, quality=quality)

        start = self.last_ts
        seconds = (ts - start).total_seconds()
        if seconds < 0:
            return Delta(start, ts, quality=UNAVAILABLE)
        if seconds > self.gap_seconds:
            # energy over the gap is unknown: do not guess
            self.last_kw, self.last_ts = kw, ts
            return Delta(start, ts, quality=GAP)

        energy = self.last_kw * seconds / 3600.0
        self.last_kw, self.last_ts = kw, ts
        if energy >= 0:
            return Delta(start, ts, positive_kwh=energy)
        return Delta(start, ts, negative_kwh=-energy)

    def state(self) -> dict[str, Any]:
        # power cannot be carried over a restart; only keep the timestamp
        return {"last_ts": _iso(self.last_ts)}

    def restore(self, data: dict[str, Any]) -> None:
        self.last_ts = _from_iso(data.get("last_ts"))
        self.last_kw = None
        self._pending_gap = self.last_ts is not None


class Accumulator:
    """Sums several deltas (e.g. all power updates within one minute)."""

    def __init__(self) -> None:
        self.start: datetime | None = None
        self.positive_kwh = 0.0
        self.negative_kwh = 0.0
        self.qualities: set[str] = set()

    def add(self, delta: Delta) -> None:
        if delta.quality in (BASELINE, UNAVAILABLE) and not (
            delta.positive_kwh or delta.negative_kwh
        ):
            if delta.quality == UNAVAILABLE:
                self.qualities.add(UNAVAILABLE)
            return
        if self.start is None and delta.start is not None:
            self.start = delta.start
        self.positive_kwh += delta.positive_kwh
        self.negative_kwh += delta.negative_kwh
        self.qualities.add(delta.quality)

    def flush(self, end: datetime) -> Delta | None:
        if not self.qualities:
            return None
        for q in (SUSPECT, GAP, RESET, UNAVAILABLE):
            if q in self.qualities:
                quality = q
                break
        else:
            quality = OK
        out = Delta(self.start, end, self.positive_kwh, self.negative_kwh, quality)
        self.__init__()
        return out


def _iso(ts: datetime | None) -> str | None:
    return ts.isoformat() if ts else None


def _from_iso(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None
