"""Turn the user's configuration into measurement channels (pure Python).

Channel names in the ledger:

- ``grid_import`` / ``grid_export``  two separate counters (or power sensors)
- ``grid``                           one sensor for both directions:
                                     positive = import, negative = export
- ``solar``                          production
- ``consumer:<slug>``                a load with its own meter (e.g. an EV charger)

``normalize`` maps whatever was configured back to import/export/solar/consumers,
so the calculation core never needs to know which hardware was used.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

from .adapters import CounterAdapter, NetCounterAdapter, PowerAdapter, unit_kind

GRID_TWO = "two_sensors"
GRID_NET = "net_counter"
GRID_SIGNED = "signed_power"


@dataclass
class ChannelSpec:
    channel: str
    entity_id: str
    kind: str  # "counter", "net", "power"
    signed: bool = False
    invert: bool = False


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug or "consumer"


def build_specs(config: dict[str, Any], unit_of: Callable[[str], str | None]) -> list[ChannelSpec]:
    """Build channel specs. ``unit_of(entity_id)`` returns the unit or None.

    Raises ValueError for a configuration that cannot be measured.
    """
    specs: list[ChannelSpec] = []

    def kind_for(entity_id: str, allow_net: bool = False) -> str:
        kind = unit_kind(unit_of(entity_id))
        if kind == "energy":
            return "net" if allow_net else "counter"
        if kind == "power":
            return "power"
        raise ValueError(f"{entity_id}: unit must be an energy (kWh) or power (W) unit")

    mode = config.get("grid_mode", GRID_TWO)
    invert = bool(config.get("grid_invert", False))
    if mode == GRID_TWO:
        imp = config.get("grid_import")
        if not imp:
            raise ValueError("grid_import is required")
        specs.append(ChannelSpec("grid_import", imp, kind_for(imp)))
        exp = config.get("grid_export")
        if exp:
            specs.append(ChannelSpec("grid_export", exp, kind_for(exp)))
    elif mode == GRID_NET:
        ent = config.get("grid_net")
        if not ent:
            raise ValueError("grid_net is required")
        if unit_kind(unit_of(ent)) != "energy":
            raise ValueError(f"{ent}: a net counter must be an energy sensor")
        specs.append(ChannelSpec("grid", ent, "net", signed=True, invert=invert))
    elif mode == GRID_SIGNED:
        ent = config.get("grid_power")
        if not ent:
            raise ValueError("grid_power is required")
        if unit_kind(unit_of(ent)) != "power":
            raise ValueError(f"{ent}: a signed sensor must be a power sensor")
        specs.append(ChannelSpec("grid", ent, "power", signed=True, invert=invert))
    else:
        raise ValueError(f"unknown grid mode {mode}")

    def add_solar(suffix: str, counter: str | None, power: str | None) -> None:
        if counter:
            specs.append(ChannelSpec("solar" + suffix, counter, kind_for(counter)))
        if power:
            # optional: a power sensor that only provides the timing of a coarse solar counter
            if not counter or kind_for(counter) != "counter":
                raise ValueError("a solar timing sensor needs a solar energy counter")
            if unit_kind(unit_of(power)) != "power":
                raise ValueError(f"{power}: the solar timing sensor must be a power sensor")
            specs.append(ChannelSpec("solar_power" + suffix, power, "power"))

    add_solar("", config.get("solar"), config.get("solar_power"))
    seen_solar: set[str] = set()
    for inst in config.get("extra_solar", []):
        slug = slugify(inst["name"])
        if slug in seen_solar:
            raise ValueError(f"duplicate solar installation name {inst['name']}")
        seen_solar.add(slug)
        add_solar(f":{slug}", inst["entity_id"], inst.get("power_entity_id"))

    seen: set[str] = set()
    for consumer in config.get("consumers", []):
        slug = slugify(consumer["name"])
        if slug in seen:
            raise ValueError(f"duplicate consumer name {consumer['name']}")
        seen.add(slug)
        ent = consumer["entity_id"]
        specs.append(ChannelSpec(f"consumer:{slug}", ent, kind_for(ent)))
    return specs


def make_adapter(spec: ChannelSpec, unit: str, gap_seconds: float = 300.0, deadband_w: float = 0.0):
    if spec.kind == "counter":
        return CounterAdapter(unit=unit, gap_seconds=gap_seconds)
    if spec.kind == "net":
        return NetCounterAdapter(unit=unit, gap_seconds=gap_seconds, invert=spec.invert)
    return PowerAdapter(
        unit=unit, signed=spec.signed, invert=spec.invert,
        deadband_w=deadband_w, gap_seconds=gap_seconds,
    )


def is_solar_channel(channel: str) -> bool:
    """Energy channels of solar installations (not their timing sensors)."""
    return channel == "solar" or channel.startswith("solar:")


def solar_key(channel: str) -> str:
    """Installation key of a solar or solar timing channel ('' = the main one)."""
    return channel.split(":", 1)[1] if ":" in channel else ""


def normalize(totals: dict[str, tuple[float, float]]) -> dict[str, Any]:
    """Map channel totals (pos, neg) to physical flows in kWh."""
    def pos(ch: str) -> float:
        return totals.get(ch, (0.0, 0.0))[0]

    def neg(ch: str) -> float:
        return totals.get(ch, (0.0, 0.0))[1]

    consumers = {
        ch.split(":", 1)[1]: pos(ch) for ch in totals if ch.startswith("consumer:")
    }
    return {
        "import": pos("grid_import") + pos("grid"),
        "export": pos("grid_export") + neg("grid"),
        "solar": sum(pos(ch) for ch in totals if is_solar_channel(ch)),
        "consumers": consumers,
    }
