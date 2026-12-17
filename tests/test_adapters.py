from datetime import datetime, timedelta, timezone

import pytest

from core.adapters import (
    BASELINE, GAP, OK, RESET, SUSPECT, UNAVAILABLE,
    Accumulator, CounterAdapter, NetCounterAdapter, PowerAdapter, parse_number, unit_kind,
)

T0 = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


def t(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


@pytest.mark.parametrize("raw,expected", [
    ("1.5", 1.5), (2, 2.0), ("unavailable", None), ("unknown", None), (None, None),
    ("", None), ("abc", None), ("nan", None), (float("inf"), None),
])
def test_parse_number(raw, expected):
    assert parse_number(raw) == expected


def test_unit_kind():
    assert unit_kind("kWh") == "energy"
    assert unit_kind("Wh") == "energy"
    assert unit_kind("W") == "power"
    assert unit_kind("kW") == "power"
    assert unit_kind("°C") is None
    assert unit_kind(None) is None


class TestCounter:
    def test_baseline_then_delta(self):
        a = CounterAdapter()
        assert a.update("100.0", t(0)).quality == BASELINE
        d = a.update("100.25", t(1))
        assert d.quality == OK and d.positive_kwh == pytest.approx(0.25) and d.start == t(0)

    def test_wh_unit(self):
        a = CounterAdapter(unit="Wh")
        a.update(1000, t(0))
        assert a.update(1500, t(1)).positive_kwh == pytest.approx(0.5)

    def test_noise_does_not_lower_reference(self):
        a = CounterAdapter()
        a.update(100.0, t(0))
        d = a.update(99.99, t(1))
        assert d.positive_kwh == 0
        assert a.update(100.01, t(2)).positive_kwh == pytest.approx(0.01)

    def test_reset_counts_new_value(self):
        a = CounterAdapter()
        a.update(500.0, t(0))
        d = a.update(0.3, t(1))
        assert d.quality == RESET and d.positive_kwh == pytest.approx(0.3)

    def test_gap_keeps_energy(self):
        a = CounterAdapter(gap_seconds=300)
        a.update(10.0, t(0))
        d = a.update(12.0, t(60))
        assert d.quality == GAP and d.positive_kwh == pytest.approx(2.0)

    def test_suspect_jump(self):
        a = CounterAdapter(max_kwh_per_hour=60)
        a.update(10.0, t(0))
        d = a.update(1010.0, t(1))
        assert d.quality == SUSPECT and not d.usable

    def test_unavailable_keeps_state(self):
        a = CounterAdapter()
        a.update(10.0, t(0))
        assert a.update("unavailable", t(1)).quality == UNAVAILABLE
        d = a.update(10.5, t(2))
        assert d.positive_kwh == pytest.approx(0.5) and d.start == t(0)

    def test_restore_bridges_restart(self):
        a = CounterAdapter()
        a.update(10.0, t(0))
        b = CounterAdapter()
        b.restore(a.state())
        d = b.update(11.0, t(30))
        assert d.positive_kwh == pytest.approx(1.0) and d.quality == GAP

    def test_same_timestamp_books_nothing_yet(self):
        """A second reading at the same moment (reload) is not a problem; its energy follows later."""
        a = CounterAdapter()
        a.update(1.0, t(0))
        d = a.update(2.0, t(0))
        assert d.quality == OK and d.positive_kwh == 0
        assert a.update(2.5, t(60)).positive_kwh == pytest.approx(1.5)


class TestNetCounter:
    def test_split_directions(self):
        a = NetCounterAdapter()
        a.update(100.0, t(0))
        d1 = a.update(100.4, t(1))
        d2 = a.update(100.1, t(2))
        assert d1.positive_kwh == pytest.approx(0.4) and d1.negative_kwh == 0
        assert d2.negative_kwh == pytest.approx(0.3) and d2.positive_kwh == 0

    def test_invert(self):
        a = NetCounterAdapter(invert=True)
        a.update(5.0, t(0))
        d = a.update(5.2, t(1))
        assert d.negative_kwh == pytest.approx(0.2)


class TestPower:
    def test_left_riemann(self):
        a = PowerAdapter(gap_seconds=3600)
        a.update(1200, t(0))           # 1.2 kW
        d = a.update(0, t(30))         # 1.2 kW held for 30 min
        assert d.positive_kwh == pytest.approx(0.6)

    def test_unsigned_clips_negative(self):
        a = PowerAdapter(signed=False)
        a.update(-500, t(0))
        assert a.update(0, t(60 / 60 * 4)).positive_kwh == 0

    def test_signed_and_invert(self):
        a = PowerAdapter(signed=True)
        a.update(-2000, t(0))
        assert a.update(0, t(3)).negative_kwh == pytest.approx(0.1)
        b = PowerAdapter(signed=True, invert=True)
        b.update(-2000, t(0))
        assert b.update(0, t(3)).positive_kwh == pytest.approx(0.1)

    def test_deadband(self):
        a = PowerAdapter(signed=True, deadband_w=20)
        a.update(15, t(0))
        assert a.update(15, t(4)).positive_kwh == 0

    def test_kw_unit(self):
        a = PowerAdapter(unit="kW")
        a.update(3, t(0))
        assert a.update(3, t(2)).positive_kwh == pytest.approx(0.1)

    def test_gap_not_guessed(self):
        a = PowerAdapter(gap_seconds=300)
        a.update(1000, t(0))
        d = a.update(1000, t(10))
        assert d.quality == GAP and d.positive_kwh == 0

    def test_unavailable_stops_integration(self):
        a = PowerAdapter()
        a.update(1000, t(0))
        a.update(1000, t(1))
        assert a.update("unavailable", t(2)).quality == UNAVAILABLE
        d = a.update(1000, t(3))
        assert d.quality == GAP and d.positive_kwh == 0
        assert a.update(1000, t(4)).positive_kwh == pytest.approx(1 / 60)

    def test_restore_marks_gap(self):
        a = PowerAdapter()
        a.update(500, t(0))
        b = PowerAdapter()
        b.restore(a.state())
        assert b.update(500, t(5)).quality == GAP


def test_accumulator_sums_and_worst_quality():
    acc = Accumulator()
    a = PowerAdapter(signed=True)
    acc.add(a.update(600, t(0)))           # baseline, ignored
    acc.add(a.update(-600, t(0.5)))        # +0.005
    acc.add(a.update(0, t(1)))             # -0.005
    d = acc.flush(t(1))
    assert d.positive_kwh == pytest.approx(0.005)
    assert d.negative_kwh == pytest.approx(0.005)
    assert d.quality == OK
    assert acc.flush(t(2)) is None


def test_counter_and_power_agree_over_a_day():
    """Same load profile through a counter and a power sensor gives the same energy."""
    counter, power = CounterAdapter(), PowerAdapter()
    total_counter = total_power = 0.0
    reading = 1000.0
    for minute in range(24 * 60 + 1):
        watts = 400 + (1500 if 600 <= minute < 720 else 0) + (11000 if 1380 <= minute else 0)
        ts = t(minute)
        total_counter += counter.update(reading, ts).positive_kwh
        total_power += power.update(watts, ts).positive_kwh
        reading += watts / 1000 / 60
    assert total_counter == pytest.approx(total_power, rel=1e-9)
