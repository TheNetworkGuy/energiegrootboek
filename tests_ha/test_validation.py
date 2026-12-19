"""Validation against the supplier's figure for yesterday, in a (test) Home Assistant."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.components.recorder import Recorder, migration
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.helpers import issue_registry as ir, recorder as recorder_helper
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done
from sqlalchemy.orm.session import Session

from custom_components.energiegrootboek.core.ledger import Ledger, SampleRow
from custom_components.energiegrootboek.core.prices import PriceSlot

# some Python 3.14 releases evaluate annotations when the test plugin mocks this module
migration.Recorder = Recorder
recorder_helper.Session = migration.Session = Session

DOMAIN = "energiegrootboek"
PRICE, TAX = 0.30, 0.10
KWH, EUR = "sensor.supplier_kwh", "sensor.supplier_eur"
STATUS = "sensor.energiegrootboek_validation"


@pytest.fixture
async def setup(recorder_mock, hass, freezer):
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    for suffix in ("", "-wal", "-shm"):
        Path(hass.config.path("energiegrootboek.db" + suffix)).unlink(missing_ok=True)
    day0 = datetime(2026, 3, 9, tzinfo=dt_util.get_default_time_zone())
    # two days of history: 24 kWh per day, 1 kWh per hour
    ledger = Ledger(hass.config.path("energiegrootboek.db"))
    ledger.open()
    ledger.append_samples([
        SampleRow(day0 + timedelta(minutes=m - 1), day0 + timedelta(minutes=m), "grid_import", 1 / 60, 0, "ok")
        for m in range(1, 2 * 1440 + 1)])
    ledger.append_prices("import", "sensor.price", [
        PriceSlot(day0 + timedelta(minutes=15 * i), day0 + timedelta(minutes=15 * (i + 1)), PRICE)
        for i in range(3 * 96)])
    ledger.close()
    hass.states.async_set("sensor.grid_in", "100", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.price", str(PRICE), {"unit_of_measurement": "EUR/kWh"})
    hass.states.async_set("sensor.tax", str(TAX), {"unit_of_measurement": "EUR/kWh"})
    freezer.move_to(day0 + timedelta(days=1, hours=6))
    # the first day is already known
    hass.states.async_set(KWH, "24.0")
    hass.states.async_set(EUR, "4.80")
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data={
        "grid_mode": "two_sensors", "grid_import": "sensor.grid_in", "price_import": "sensor.price",
        "consumers": [], "reference_kwh": KWH, "reference_eur": EUR, "reference_tax": "sensor.tax"})
    entry.add_to_hass(hass)

    async def step(when, kwh=None, eur=None, attrs=None):
        freezer.move_to(when)
        if kwh is not None:
            hass.states.async_set(KWH, kwh, attrs)
            hass.states.async_set(EUR, eur)
        await entry.runtime_data.calculator.async_refresh()
        await hass.async_block_till_done()
        await entry.runtime_data.validator.async_check()
        await hass.async_block_till_done()
        return hass.states.get(STATUS)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield SimpleNamespace(day0=day0, entry=entry, step=step)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_daily_check(hass, setup):
    day1, day2 = setup.day0 + timedelta(days=1), setup.day0 + timedelta(days=2)
    state = hass.states.get(STATUS)
    assert state.state == "ok" and state.attributes["day"] == "2026-03-09", state.attributes

    # after midnight: first the old figure, then 0, and no false alarm
    for when, kwh, eur in ((day2 + timedelta(minutes=5), "24.0", "4.80"),
                           (day2 + timedelta(minutes=40), "0.0", "unavailable"),
                           (day2 + timedelta(hours=3), "0.0", "unavailable")):
        state = await setup.step(when, kwh, eur)
        assert state.state == "ok" and state.attributes["day"] == "2026-03-09"
        assert state.attributes["days_checked"] == 1
        assert (DOMAIN, "validation_failed") not in ir.async_get(hass).issues

    # the real figure: booked on the day itself; energy matches, cost does not
    state = await setup.step(day2 + timedelta(hours=7), "24.05", "5.50")
    assert state.state == "price" and state.attributes["day"] == "2026-03-10"
    assert abs(float(hass.states.get("sensor.energiegrootboek_validation_diff_eur").state) - (4.80 - 5.50)) < 0.001
    assert (DOMAIN, "validation_failed") in ir.async_get(hass).issues

    # the supplier corrects it: green again, issue gone
    state = await setup.step(day2 + timedelta(hours=9), "24.05", "4.81")
    assert state.state == "ok" and state.attributes["days_checked"] == 2
    assert (DOMAIN, "validation_failed") not in ir.async_get(hass).issues

    # statistics sit on the day itself, with a running total
    await async_wait_recording_done(hass)
    stats = await hass.async_add_executor_job(
        statistics_during_period, hass, setup.day0.astimezone(timezone.utc), None,
        {f"{DOMAIN}:validation_kwh", f"{DOMAIN}:validation_eur"}, "day", None, {"change", "sum"})
    rows = stats[f"{DOMAIN}:validation_kwh"]
    assert [r["start"] for r in rows] == [setup.day0.timestamp(), day1.timestamp()]
    assert abs(rows[1]["change"] + 0.05) < 1e-6 and abs(rows[1]["sum"] + 0.05) < 1e-6
    assert abs(stats[f"{DOMAIN}:validation_eur"][1]["change"] + 0.01) < 1e-6

    # no figures for days: not "ok" any more
    state = await setup.step(day2 + timedelta(days=4))
    assert state.state == "no_reference"


async def test_waits_until_day_is_settled(hass, setup):
    day2 = setup.day0 + timedelta(days=2)
    items = {"detail": SimpleNamespace(items=[SimpleNamespace(date="2026-03-10")])}
    state = await setup.step(day2 + timedelta(hours=1), "30.0", "6.00", items)  # dated, but early
    assert state.state == "ok" and state.attributes["day"] == "2026-03-09"
    state = await setup.step(day2 + timedelta(hours=5))
    assert state.state == "measurement" and state.attributes["day"] == "2026-03-10"


async def test_options(hass, setup):
    state = await setup.step(setup.day0 + timedelta(days=2, hours=7), "30.0", "6.00")
    assert state.state == "measurement" and (DOMAIN, "validation_failed") in ir.async_get(hass).issues
    flow = hass.config_entries.options
    r = await flow.async_init(setup.entry.entry_id)
    r = await flow.async_configure(r["flow_id"], {"next_step_id": "validation"})
    r = await flow.async_configure(r["flow_id"], {"reference_eur": EUR})
    assert r["errors"] == {"base": "validation_incomplete"}
    r = await flow.async_configure(r["flow_id"], {})  # everything empty: switched off
    await hass.async_block_till_done()
    assert not setup.entry.runtime_data.validator.enabled
    assert (DOMAIN, "validation_failed") not in ir.async_get(hass).issues
