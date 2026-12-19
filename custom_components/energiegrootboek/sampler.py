"""Home Assistant glue: reads meters every tick and writes them to the ledger."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DEADBAND_W,
    CONF_GAP_SECONDS,
    CONF_PRICE_ATTRIBUTE,
    CONF_PRICE_EXPORT,
    CONF_PRICE_IMPORT,
    CONF_REFERENCE_TAX,
    CONF_SAMPLE_SECONDS,
    DEFAULT_DEADBAND_W,
    DEFAULT_GAP_SECONDS,
    DEFAULT_PRICE_ATTRIBUTE,
    DEFAULT_SAMPLE_SECONDS,
    PRICE_CAPTURE_MINUTES,
)
from .core.adapters import GAP, SUSPECT, UNAVAILABLE, Accumulator, PowerAdapter

BAD_QUALITIES = (GAP, SUSPECT, UNAVAILABLE)
from .core.channels import ChannelSpec, build_specs, make_adapter
from .core.ledger import Ledger, SampleRow
from .core.prices import PriceSlot, parse_slots

_LOGGER = logging.getLogger(__name__)


class Sampler:
    """Owns the adapters and writes one row per channel per tick."""

    def __init__(self, hass: HomeAssistant, config: dict[str, Any], ledger: Ledger) -> None:
        self.hass = hass
        self.config = config
        self.ledger = ledger
        self.specs: list[ChannelSpec] = []
        self.adapters: dict[str, Any] = {}
        self.accumulators: dict[str, Accumulator] = {}
        self._unsubs: list = []
        self.last_tick: datetime | None = None
        self.last_error: str | None = None
        # per channel: quality of the last sample and when a channel was last bad
        self.last_quality: dict[str, str] = {}
        self.last_bad: dict[str, datetime] = {}
        self.listeners: list = []

    def _unit_of(self, entity_id: str) -> str | None:
        state = self.hass.states.get(entity_id)
        return state.attributes.get("unit_of_measurement") if state else None

    def problems(self, now: datetime, stale_after: timedelta, bad_within: timedelta) -> list[str]:
        """Human-readable problems with the measurement, empty when all is well."""
        out: list[str] = []
        if self.last_error:
            out.append(f"writing to the ledger failed: {self.last_error}")
        if self.last_tick is None or now - self.last_tick > stale_after:
            out.append("no sample written recently")
        for spec in self.specs:
            ch = spec.channel
            if self.last_quality.get(ch) == UNAVAILABLE:
                out.append(f"{ch}: {spec.entity_id} is unavailable")
            elif ch in self.last_bad and now - self.last_bad[ch] <= bad_within:
                out.append(f"{ch}: {spec.entity_id} had a gap or implausible jump")
        return out

    async def async_start(self) -> None:
        self.specs = build_specs(self.config, self._unit_of)
        saved = await self.hass.async_add_executor_job(self.ledger.load_adapter_states)
        gap = float(self.config.get(CONF_GAP_SECONDS, DEFAULT_GAP_SECONDS))
        deadband = float(self.config.get(CONF_DEADBAND_W, DEFAULT_DEADBAND_W))
        for spec in self.specs:
            unit = self._unit_of(spec.entity_id) or ("kWh" if spec.kind != "power" else "W")
            adapter = make_adapter(spec, unit, gap_seconds=gap, deadband_w=deadband)
            # a different meter (or unit) on the same channel starts from a fresh baseline
            prev = saved.get(spec.channel)
            if (prev is not None and prev.get("unit", unit) == unit
                    and prev.get("entity_id", spec.entity_id) == spec.entity_id):
                adapter.restore(saved[spec.channel])
            self.adapters[spec.channel] = adapter
            self.accumulators[spec.channel] = Accumulator()

        power_entities = [s.entity_id for s in self.specs if s.kind == "power"]
        if power_entities:
            self._unsubs.append(
                async_track_state_change_event(self.hass, power_entities, self._on_power_change)
            )
        seconds = int(self.config.get(CONF_SAMPLE_SECONDS, DEFAULT_SAMPLE_SECONDS))
        self._unsubs.append(
            async_track_time_interval(self.hass, self._async_tick, timedelta(seconds=seconds))
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._async_capture_prices, timedelta(minutes=PRICE_CAPTURE_MINUTES)
            )
        )
        await self.hass.async_add_executor_job(
            self.ledger.log_event, "start",
            {"channels": [s.channel for s in self.specs]},
        )
        await self._async_capture_prices(dt_util.utcnow())
        # baseline (or bridge the restart gap) right away, so the first minute is not lost
        await self._async_tick(dt_util.utcnow())

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        # final tick so nothing measured since the last tick is lost
        await self._async_tick(dt_util.utcnow())
        await self.hass.async_add_executor_job(self.ledger.log_event, "stop", {})

    @callback
    def _on_power_change(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        new_state = event.data["new_state"]
        ts = new_state.last_updated if new_state else dt_util.utcnow()
        raw = new_state.state if new_state else None
        for spec in self.specs:
            if spec.entity_id == entity_id and spec.kind == "power":
                self.accumulators[spec.channel].add(self.adapters[spec.channel].update(raw, ts))

    async def _async_tick(self, now: datetime) -> None:
        now = dt_util.utcnow()
        rows: list[SampleRow] = []
        states: dict[str, dict[str, Any]] = {}
        for spec in self.specs:
            adapter = self.adapters[spec.channel]
            state = self.hass.states.get(spec.entity_id)
            raw = state.state if state else None
            acc = self.accumulators[spec.channel]
            acc.add(adapter.update(raw, now))
            delta = acc.flush(now)
            if delta is not None:
                self.last_quality[spec.channel] = delta.quality
                if delta.quality in BAD_QUALITIES:
                    self.last_bad[spec.channel] = now
                rows.append(SampleRow(
                    delta.start, delta.end, spec.channel,
                    delta.positive_kwh, delta.negative_kwh, delta.quality, spec.entity_id,
                ))
            saved = adapter.state()
            saved["unit"] = adapter.unit
            saved["entity_id"] = spec.entity_id
            states[spec.channel] = saved
        try:
            await self.hass.async_add_executor_job(self._write, rows, states)
            self.last_tick = now
            self.last_error = None
        except Exception as err:  # noqa: BLE001 - keep sampling, surface the error
            self.last_error = str(err)
            _LOGGER.exception("Writing to the ledger failed")
        for listener in self.listeners:
            listener()

    def _write(self, rows: list[SampleRow], states: dict[str, dict[str, Any]]) -> None:
        self.ledger.append_samples(rows)
        for channel, state in states.items():
            self.ledger.save_adapter_state(channel, state)

    async def _async_capture_prices(self, _now: datetime) -> None:
        attribute = self.config.get(CONF_PRICE_ATTRIBUTE, DEFAULT_PRICE_ATTRIBUTE)
        for kind, key in (("import", CONF_PRICE_IMPORT), ("export", CONF_PRICE_EXPORT),
                          ("tax", CONF_REFERENCE_TAX)):
            entity_id = self.config.get(key)
            if not entity_id:
                continue
            state = self.hass.states.get(entity_id)
            if state is None:
                continue
            # the tax sensor may carry the all-in forecast: only its own value counts
            slots = [] if kind == "tax" else parse_slots(state.attributes.get(attribute))
            if not slots:
                # no forecast attribute: store the current value for the current quarter
                try:
                    price = float(state.state)
                except (TypeError, ValueError):
                    continue
                now = dt_util.now()
                start = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
                slots = [PriceSlot(start, start + timedelta(minutes=15), price)]
            try:
                await self.hass.async_add_executor_job(
                    self.ledger.append_prices, kind, entity_id, slots
                )
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Storing prices failed")
