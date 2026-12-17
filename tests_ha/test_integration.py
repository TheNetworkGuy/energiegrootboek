"""End-to-end in a real (test) Home Assistant: config flow, setup, sampling."""

import sqlite3
from pathlib import Path
from datetime import datetime, timedelta, timezone

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

DOMAIN = "energiegrootboek"


def _set_meters(hass, imp, exp, ev, price_attr=None):
    hass.states.async_set("sensor.grid_in", str(imp), {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.grid_out", str(exp), {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.ev", str(ev), {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.solar_w", "1200", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.price", "0.25", {"unit_of_measurement": "EUR/kWh",
                                                    "prices": price_attr or []})


async def test_flow_setup_and_sampling(hass, freezer):
    for suffix in ("", "-wal", "-shm"):
        path = Path(hass.config.path("energiegrootboek.db" + suffix))
        if path.exists():
            path.unlink()
    start = dt_util.now().replace(minute=0, second=0, microsecond=0)
    slots = [{"from": start + timedelta(minutes=15 * i), "till": start + timedelta(minutes=15 * (i + 1)),
              "price": 0.20 + i / 100} for i in range(8)]
    _set_meters(hass, 100.0, 50.0, 10.0, slots)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"grid_mode": "two_sensors"})
    assert result["step_id"] == "grid"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"grid_import": "sensor.grid_in", "grid_export": "sensor.grid_out"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"solar": "sensor.solar_w", "price_import": "sensor.price", "price_attribute": "prices"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Auto", "entity_id": "sensor.ev", "add_another": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.state is config_entries.ConfigEntryState.LOADED

    sampler = entry.runtime_data.sampler
    for i in range(1, 4):
        _set_meters(hass, 100.0 + 0.1 * i, 50.0, 10.0 + 0.05 * i, slots)
        freezer.tick(timedelta(seconds=60))
        await sampler._async_tick(dt_util.utcnow())
        await hass.async_block_till_done()

    # the minute timer is hooked up: firing time writes more samples
    ledger = entry.runtime_data.ledger
    before = (await hass.async_add_executor_job(ledger.stats))["samples"]
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2))
    await hass.async_block_till_done()
    after = (await hass.async_add_executor_job(ledger.stats))["samples"]
    assert after > before

    db = hass.config.path("energiegrootboek.db")
    with sqlite3.connect(db) as conn:
        totals = dict(conn.execute(
            "SELECT channel, SUM(pos_kwh) FROM samples WHERE quality='ok' GROUP BY channel").fetchall())
        n_prices = conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
        rows = conn.execute(
            "SELECT channel, pos_kwh, quality, ts_start, ts_end FROM samples WHERE channel='grid_import'"
        ).fetchall()
    assert abs(totals["grid_import"] - 0.3) < 1e-9, rows
    assert abs(totals["consumer:auto"] - 0.15) < 1e-9
    assert totals.get("solar", 0) > 0
    assert n_prices == 8

    state = hass.states.get("sensor.energiegrootboek_last_sample")
    assert state is not None and state.state not in ("unknown", "unavailable")
    assert "consumer:auto" in state.attributes["channels"]

    # preview sensors
    def val(key):
        return float(hass.states.get(f"sensor.energiegrootboek_{key}").state)

    assert abs(val("import_kwh_today") - 0.3) < 1e-6
    assert abs(val("auto_kwh_today") - 0.15) < 1e-6
    assert val("import_eur_today") > 0
    assert abs(val("auto_eur_today") + val("house_eur_today") - val("net_eur_today")) < 1e-4
    assert hass.states.get("sensor.energiegrootboek_import_price").state not in ("unknown", "unavailable")

    # options: export price formula
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "gap_seconds": 300, "deadband_w": 0, "export_fee": -0.035, "export_factor": 1.21})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.options["export_factor"] == 1.21
    assert entry.state is config_entries.ConfigEntryState.LOADED

    # options: switch solar from a power sensor to an energy counter
    hass.states.async_set("sensor.solar_kwh", "1234.5", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.solar_kwh2", "10.0", {"unit_of_measurement": "kWh"})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "solar"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "solar": "sensor.solar_kwh", "solar_power": "sensor.solar_w",
        "name": "Garage", "entity_id": "sensor.solar_kwh2"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.state is config_entries.ConfigEntryState.LOADED
    sampler = entry.runtime_data.sampler
    assert sampler.adapters["solar"].__class__.__name__ == "CounterAdapter"
    # fresh baseline on the new meter: no jump of 1234.5 kWh in the ledger
    assert sampler.adapters["solar"].last_value == 1234.5
    totals = await hass.async_add_executor_job(
        entry.runtime_data.ledger.totals, datetime(2000, 1, 1, tzinfo=timezone.utc), datetime(2100, 1, 1, tzinfo=timezone.utc))
    assert totals["solar"][0] < 1
    assert entry.options["export_factor"] == 1.21  # settings kept when the solar step is saved
    assert set(sampler.adapters) >= {"solar", "solar_power", "solar:garage"}

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_invalid_meter_rejected(hass):
    hass.states.async_set("sensor.temp", "20", {"unit_of_measurement": "°C"})
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"grid_mode": "two_sensors"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"grid_import": "sensor.temp"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_meter"}
