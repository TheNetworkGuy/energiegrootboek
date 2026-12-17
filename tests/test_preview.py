from datetime import datetime, timedelta, timezone

import pytest

from core.ledger import Ledger, SampleRow
from core.prices import PriceSlot
from core.preview import CARRY_SLOTS, Interval, allocate, by_slot, intervals_from_rows, price_lookup, shape_solar, slot_start

T0 = datetime(2027, 6, 1, 12, 0, tzinfo=timezone.utc)


def const(p):
    return lambda ts: p


def iv(minute, imp=0.0, exp=0.0, solar=0.0, **consumers):
    return Interval(T0 + timedelta(minutes=minute), imp, exp, solar, consumers)


def test_no_solar_ev_pays_import_price():
    t = allocate([iv(1, imp=0.2, auto=0.15)], const(0.30), const(0.10))
    assert t.house_kwh == pytest.approx(0.05)
    assert t.consumers_grid_kwh["auto"] == pytest.approx(0.15)
    assert t.consumers_eur["auto"] == pytest.approx(0.045)
    assert t.house_eur == pytest.approx(0.015)


def test_solar_to_house_first_then_ev_at_export_price():
    # solar 0.2, house 0.05, ev 0.1, export 0.05
    t = allocate([iv(1, imp=0.0, exp=0.05, solar=0.2, auto=0.1)], const(0.30), const(0.08))
    assert t.house_kwh == pytest.approx(0.05)
    assert t.house_solar_kwh == pytest.approx(0.05)
    assert t.consumers_solar_kwh["auto"] == pytest.approx(0.1)
    assert t.consumers_eur["auto"] == pytest.approx(0.008)
    assert t.export_eur == pytest.approx(0.004)
    assert t.house_eur == pytest.approx(-0.004 - 0.008)


def test_solar_never_below_zero_but_grid_negative_counts():
    t = allocate([iv(1, imp=0.0, exp=0.0, solar=0.1, auto=0.1)], const(-0.05), const(-0.10))
    assert t.consumers_eur["auto"] == 0.0
    t2 = allocate([iv(1, imp=0.1, auto=0.1)], const(-0.05), const(-0.10))
    assert t2.consumers_eur["auto"] == pytest.approx(-0.005)


def test_partial_solar_split():
    # solar 0.1 all used locally; house 0.06, ev 0.1 → ev gets 0.04 solar, 0.06 grid
    t = allocate([iv(1, imp=0.06, solar=0.1, auto=0.1)], const(0.25), const(0.05))
    assert t.consumers_solar_kwh["auto"] == pytest.approx(0.04)
    assert t.consumers_grid_kwh["auto"] == pytest.approx(0.06)


def test_two_consumers_pro_rata():
    t = allocate([iv(1, imp=0.0, solar=0.4, a=0.3, b=0.1)], const(0.3), const(0.1))
    assert t.house_kwh == 0
    assert t.consumers_solar_kwh["a"] == pytest.approx(0.3)
    assert t.consumers_solar_kwh["b"] == pytest.approx(0.1)


def test_imbalance_counted_not_hidden():
    t = allocate([iv(1, imp=0.0, exp=0.1, solar=0.0), iv(2, imp=0.05, auto=0.2)], const(0.3), const(0.1))
    assert t.imbalance_kwh == pytest.approx(0.1 + 0.15)
    assert t.house_kwh == 0


def test_balance_over_a_day():
    """kWh in == kWh out when there is no imbalance."""
    ivs = [iv(m, imp=0.01 if m % 3 else 0.0, exp=0.005 if m % 3 == 0 else 0.0,
              solar=0.02 if m % 3 == 0 else 0.0, auto=0.004) for m in range(1, 1441)]
    t = allocate(ivs, const(0.3), const(0.1))
    assert t.imbalance_kwh == pytest.approx(0)
    consumed = t.house_kwh + sum(t.consumers_kwh.values())
    assert consumed == pytest.approx(t.import_kwh + t.solar_kwh - t.export_kwh)


def test_unpriced_counted():
    t = allocate([iv(1, imp=0.1)], lambda ts: None, const(0.1))
    assert t.unpriced_kwh == pytest.approx(0.1) and t.import_eur == 0


def test_intervals_from_rows_and_lookup():
    end = (T0 + timedelta(minutes=1)).isoformat()
    rows = [(end, "grid_import", 0.1, 0), (end, "grid", 0.02, 0.03), (end, "solar", 0.05, 0),
            (end, "consumer:auto", 0.04, 0)]
    [one] = intervals_from_rows(rows)
    assert one.import_kwh == pytest.approx(0.12) and one.export_kwh == pytest.approx(0.03)
    assert one.consumers == {"auto": 0.04}
    lookup = price_lookup({slot_start(T0): 0.10}, fee=-0.035, factor=1.21)
    assert lookup(T0 + timedelta(minutes=14)) == pytest.approx((0.10 - 0.035) * 1.21)
    assert lookup(T0 + timedelta(minutes=15)) is None


def test_end_to_end_with_ledger(tmp_path):
    lg = Ledger(str(tmp_path / "x.db"))
    lg.open()
    rows = []
    for m in range(1, 31):
        s, e = T0 + timedelta(minutes=m - 1), T0 + timedelta(minutes=m)
        rows += [SampleRow(s, e, "grid_import", 0.01, 0, "ok"),
                 SampleRow(s, e, "consumer:auto", 0.005, 0, "ok"),
                 SampleRow(s, e, "solar", 99, 0, "suspect")]
    lg.append_samples(rows)
    lg.append_prices("import", "p", [PriceSlot(T0, T0 + timedelta(minutes=15), 0.2),
                                      PriceSlot(T0 + timedelta(minutes=15), T0 + timedelta(minutes=30), 0.4)])
    t = allocate(intervals_from_rows(lg.rows_between(T0, T0 + timedelta(hours=1))),
                 price_lookup(lg.price_map("import", T0, T0 + timedelta(hours=1))), const(0.0))
    assert t.solar_kwh == 0  # suspect rows excluded
    assert t.import_kwh == pytest.approx(0.3)
    # minute 1..15 end in slot 1 (ts_end - 30 s), 16..30 in slot 2
    assert t.import_eur == pytest.approx(15 * 0.01 * 0.2 + 15 * 0.01 * 0.4)
    lg.close()


def test_coarse_solar_counter_is_matched_later():
    """A 0.1 kWh solar counter lags behind the export it caused."""
    ivs = [iv(15 * q, imp=0.0, exp=0.03, solar=0.1 if q == 3 else 0.0) for q in range(1, 4)]
    t = allocate(ivs, const(0.3), const(0.1))
    assert t.imbalance_kwh == pytest.approx(0)
    assert t.solar_self_kwh == pytest.approx(0.01)
    assert t.house_kwh == pytest.approx(t.import_kwh + t.solar_kwh - t.export_kwh)


def test_unmatched_export_expires_into_imbalance():
    ivs = [iv(15, exp=0.05)] + [iv(15 * (q + 2), imp=0.01) for q in range(CARRY_SLOTS + 1)]
    ivs.append(iv(15 * (CARRY_SLOTS + 4), solar=0.1))
    t = allocate(ivs, const(0.3), const(0.1))
    assert t.imbalance_kwh == pytest.approx(0.05)
    assert t.solar_self_kwh == pytest.approx(0.1)


def test_unmatched_export_at_period_end_is_imbalance():
    t = allocate([iv(15, exp=0.04)], const(0.3), const(0.1))
    assert t.imbalance_kwh == pytest.approx(0.04)


def test_by_slot_merges_minutes_into_quarters():
    minutes = [iv(m, imp=0.01, exp=0.002, solar=0.003, auto=0.004) for m in range(1, 31)]
    q = by_slot(minutes)
    assert [x.end for x in q] == [T0 + timedelta(minutes=15), T0 + timedelta(minutes=30)]
    assert q[0].import_kwh == pytest.approx(0.15)  # minutes 1..15 end in the first slot
    assert q[1].consumers["auto"] == pytest.approx(0.06)
    assert sum(x.solar_kwh for x in q) == pytest.approx(0.09)


def test_realistic_day_with_step_counter_balances():
    """Solar in 0.1 kWh steps, minute samples: per quarter with carry the day closes."""
    ivs, solar_true, counted = [], 0.0, 0.0
    for m in range(1, 1441):
        pv = 0.012 if 480 <= m < 960 else 0.0      # 0.72 kW for 8 hours
        load = 0.006
        solar_true += pv
        step = 0.0
        while solar_true - counted >= 0.1:
            counted += 0.1
            step += 0.1
        ivs.append(iv(m, imp=max(load - pv, 0), exp=max(pv - load, 0), solar=step))
    t = allocate(by_slot(ivs), const(0.3), const(0.1))
    assert t.imbalance_kwh < 0.1
    assert t.house_kwh == pytest.approx(1440 * 0.006, abs=0.1)


def shaped(minute, solar=0.0, power=0.0, **kw):
    x = iv(minute, solar=solar, **kw)
    x.solar_parts = {"": solar}
    x.solar_power_parts = {"": power}
    return x


def test_shape_solar_spreads_step_over_power_profile():
    # power profile 1:3 over two minutes, counter steps 0.1 in the second minute
    out = shape_solar([shaped(1, power=0.01), shaped(2, solar=0.1, power=0.03)])
    assert out[0].solar_kwh == pytest.approx(0.025)
    assert out[1].solar_kwh == pytest.approx(0.075)
    assert sum(x.solar_kwh for x in out) == pytest.approx(0.1)


def test_shape_solar_provisional_after_last_step():
    out = shape_solar([shaped(1, solar=0.1, power=0.02), shaped(2, power=0.02)])
    assert out[0].solar_kwh == pytest.approx(0.1)
    assert out[1].solar_kwh == pytest.approx(0.02)  # provisional, from the power sensor


def test_shape_solar_without_power_is_unchanged():
    ivs = [iv(1, solar=0.1), iv(2)]
    assert shape_solar(ivs) is ivs


def test_shape_solar_gives_ev_its_solar_in_the_right_quarter():
    """Solar 0.8 kW, house 0.4 kW, car 3.5 kW; the counter steps only in the next quarter."""
    ivs = []
    for m in range(1, 31):
        pv, house, car = 0.8 / 60, 0.4 / 60, 3.5 / 60
        step = 0.2 if m == 20 else 0.0     # first counter steps arrive late
        ivs.append(shaped(m, solar=step, power=pv, imp=house + car - pv, auto=car))
    t = allocate(by_slot(shape_solar(ivs)), const(0.3), const(0.1))
    # 0.2 kWh counted, spread over minutes 1..20 -> 0.15 in quarter 1, 0.05 in quarter 2
    assert t.imbalance_kwh == pytest.approx(0)
    assert t.consumers_solar_kwh["auto"] > 0
    assert t.house_kwh + t.consumers_kwh["auto"] == pytest.approx(t.import_kwh + t.solar_kwh - t.export_kwh)


def test_two_installations_shaped_separately():
    """Installation A has a coarse counter + timing sensor, B a fine counter without one."""
    ivs = []
    for m in (1, 2):
        x = iv(m, solar=(0.1 if m == 2 else 0.0) + 0.01)
        x.solar_parts = {"": 0.1 if m == 2 else 0.0, "garage": 0.01}
        x.solar_power_parts = {"": 0.05}
        ivs.append(x)
    out = shape_solar(ivs)
    assert [round(x.solar_kwh, 6) for x in out] == [0.06, 0.06]
    assert out[0].solar_parts == pytest.approx({"": 0.05, "garage": 0.01})


def test_intervals_from_rows_extra_solar():
    rows = [("2027-06-01T12:01:00+00:00", "solar", 0.1, 0.0),
            ("2027-06-01T12:01:00+00:00", "solar:garage", 0.02, 0.0),
            ("2027-06-01T12:01:00+00:00", "solar_power:garage", 0.03, 0.0)]
    [x] = intervals_from_rows(rows)
    assert x.solar_kwh == pytest.approx(0.12)
    assert x.solar_parts == {"": 0.1, "garage": 0.02}
    assert x.solar_power_parts == {"garage": 0.03}


def test_bucketed_allocation_sums_to_single():
    from core.preview import add_metrics, from_metrics, hour_start, to_metrics
    ivs = []
    for m in range(1, 241):  # 4 hours, coarse solar, a consumer
        ivs.append(iv(m, imp=0.01, exp=0.02 if m % 7 else 0.0, solar=0.1 if m % 7 == 0 else 0.0, auto=0.005))
    q = by_slot(ivs)
    single = allocate(q, const(0.3), const(0.1))
    hours = allocate(q, const(0.3), const(0.1), bucket=hour_start)
    assert len(hours) == 4
    total = from_metrics(add_metrics(*(to_metrics(t) for t in hours.values())))
    for k in ("import_kwh", "export_kwh", "solar_kwh", "house_kwh", "imbalance_kwh", "import_eur"):
        assert getattr(total, k) == pytest.approx(getattr(single, k))
    assert total.consumers_eur["auto"] == pytest.approx(single.consumers_eur["auto"])
    assert total.house_eur == pytest.approx(single.house_eur)


def test_metrics_roundtrip():
    from core.preview import Totals, from_metrics, to_metrics
    t = Totals(import_kwh=1.5, import_eur=0.4, consumers_kwh={"auto": 2.0}, consumers_eur={"auto": 0.6})
    back = from_metrics(to_metrics(t))
    assert back.import_kwh == 1.5 and back.consumers_eur == {"auto": 0.6}
    assert back.house_eur == pytest.approx(t.house_eur)
