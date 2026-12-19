"""Hour cache, year sensors, CSV export and the problem sensor (v0.3)."""

import csv
from datetime import timedelta
from pathlib import Path

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

DOMAIN = "energiegrootboek"
HOURS = 6


def _meters(hass, minute, slots):
    hass.states.async_set("sensor.grid_in", str(100 + 0.01 * minute), {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.grid_out", "50", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.ev", str(10 + 0.004 * minute), {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.price", "0.25", {"unit_of_measurement": "EUR/kWh", "prices": slots})


def _val(hass, key):
    return float(hass.states.get(f"sensor.energiegrootboek_{key}").state)


async def test_cache_year_export_problem(hass, freezer):
    for suffix in ("", "-wal", "-shm"):
        p = Path(hass.config.path("energiegrootboek.db" + suffix))
        if p.exists():
            p.unlink()
    # start at 00:00 local, so today, this month and this year cover the same data
    freezer.move_to(dt_util.start_of_local_day(dt_util.now()).replace(month=3, day=2))
    start = dt_util.now()
    slots = [{"from": start + timedelta(minutes=15 * i), "till": start + timedelta(minutes=15 * (i + 1)),
              "price": 0.20 + (i % 4) / 100} for i in range(4 * (HOURS + 1))]
    _meters(hass, 0, slots)

    flow = hass.config_entries.flow
    r = await flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    r = await flow.async_configure(r["flow_id"], {"grid_mode": "two_sensors"})
    r = await flow.async_configure(r["flow_id"], {"grid_import": "sensor.grid_in", "grid_export": "sensor.grid_out"})
    r = await flow.async_configure(r["flow_id"], {"price_import": "sensor.price", "price_attribute": "prices"})
    r = await flow.async_configure(r["flow_id"], {"name": "Auto", "entity_id": "sensor.ev", "add_another": False})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    sampler, ledger, calc = entry.runtime_data.sampler, entry.runtime_data.ledger, entry.runtime_data.calculator

    for minute in range(1, HOURS * 60 + 1):
        # 59 s, 61 s, 59 s, ...: with a frozen clock, a timer due at exactly "now" never
        # fires and keeps the event loop spinning, which starves the ledger's threads
        freezer.tick(timedelta(seconds=59 if minute % 2 else 61))
        _meters(hass, minute, slots)
        await sampler._async_tick(dt_util.utcnow())
    await hass.async_block_till_done()
    await calc.async_refresh()
    await hass.async_block_till_done()

    # settled hours are cached, the rest is computed live; the sum is the same
    cached = await hass.async_add_executor_job(ledger.cached_until)
    assert cached is not None and cached > start
    imp = 0.01 * HOURS * 60
    for period in ("today", "month", "year"):
        assert abs(_val(hass, f"import_kwh_{period}") - imp) < 1e-6
        assert abs(_val(hass, f"auto_kwh_{period}") - 0.004 * HOURS * 60) < 1e-6
        net, house, auto = (_val(hass, f"{k}_{period}") for k in ("net_eur", "house_eur", "auto_eur"))
        assert abs(house + auto - net) < 1e-4
    assert _val(hass, "import_eur_year") > 0
    avg = _val(hass, "auto_avg_price_year")
    assert 0.20 <= avg <= 0.23  # slot prices are 0.20 .. 0.23
    assert abs(avg - _val(hass, "auto_eur_year") / _val(hass, "auto_kwh_year")) < 1e-4
    assert hass.states.get("sensor.energiegrootboek_self_consumption_year").state == "unknown"  # no solar
    assert hass.states.get("sensor.energiegrootboek_import_kwh_year").attributes["last_reset"]

    # export: one row per hour, settled hours marked final
    resp = await hass.services.async_call(DOMAIN, "export", {"period": "hour"}, blocking=True, return_response=True)
    assert resp["rows"] == HOURS
    with open(resp["path"], encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["final"] == "yes" and rows[-1]["final"] == "no"
    assert abs(sum(float(r["import_kwh"]) for r in rows) - imp) < 1e-6
    assert abs(sum(float(r["consumers_kwh:auto"]) for r in rows) - 0.004 * HOURS * 60) < 1e-6

    # a calculation setting changes: the cache is rebuilt, results stay consistent
    old_key = await hass.async_add_executor_job(ledger.cache_key)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "settings"})
    r = await hass.config_entries.options.async_configure(r["flow_id"], {
        "gap_seconds": 300, "deadband_w": 0, "export_fee": -0.0127, "export_factor": 1.21})
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    ledger = entry.runtime_data.ledger
    assert await hass.async_add_executor_job(ledger.cache_key) != old_key
    assert abs(_val(hass, "import_kwh_year") - imp) < 0.02  # restart may add a minute

    # the problem sensor: fine while sampling, on when sampling stops
    st = hass.states.get("binary_sensor.energiegrootboek_problem")
    assert st.state == "off", st.attributes
    for unsub in entry.runtime_data.sampler._unsubs:
        unsub()
    entry.runtime_data.sampler._unsubs.clear()
    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    state = hass.states.get("binary_sensor.energiegrootboek_problem")
    assert state.state == "on"
    assert "no sample written recently" in state.attributes["problems"]

    assert await hass.config_entries.async_unload(entry.entry_id)
