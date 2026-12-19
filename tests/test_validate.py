from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.ledger import Ledger
from core.validate import (
    INCOMPLETE, MEASUREMENT, OK, PENDING, PRICE, LedgerDay, Reference, accept_reading, compare, reading_date,
)

D = date(2026, 3, 10)
TZ = timezone(timedelta(hours=1))


def at(hour, minute=0):
    return datetime(2026, 3, 11, hour, minute, tzinfo=TZ)


@pytest.mark.parametrize("ref, led, status", [
    ((20.0, 4.00), dict(kwh=20.09, eur=6.01), OK),  # within 0.10 kWh, tax removed
    ((20.0, 4.00), dict(kwh=20.21, eur=6.02), MEASUREMENT),  # 1% = 0.20
    ((5.0, 1.00), dict(kwh=5.09, eur=1.51), OK),  # minimum margin on a small day
    ((5.0, 1.00), dict(kwh=5.11, eur=1.51), MEASUREMENT),
    ((20.0, 4.00), dict(kwh=20.0, eur=6.11), PRICE),
    ((20.0, 4.00), dict(kwh=20.0, eur=4.00), PRICE),  # tax forgotten in the price
    ((20.0, None), dict(kwh=20.0, eur=9.99), OK),  # no cost sensor: energy only
    ((20.0, 4.00), dict(kwh=20.0, eur=9.99, tax_per_kwh=None), OK),  # tax unknown: energy only
    ((20.0, 4.00), dict(kwh=1.0, eur=0, complete=False), INCOMPLETE),
    ((20.0, 4.00), dict(kwh=1.0, eur=0, complete=False, settled=False), PENDING),
    ((10.0, -0.50), dict(kwh=10.0, eur=0.55), OK),  # negative prices
])
def test_compare(ref, led, status):
    check = compare(Reference(D, *ref), LedgerDay(**{"tax_per_kwh": 0.10, **led}))
    assert check.status == status
    assert check.checked == (status in (OK, MEASUREMENT, PRICE))


def test_undated_reading_after_midnight():
    prev = Reference(D - timedelta(days=1), 18.0, 4.5)
    assert accept_reading(at(0, 5), 18.0, 4.5, None, prev) is None  # still the day before
    assert accept_reading(at(0, 45), 0.0, 1.0, None, prev) is None  # reset to 0
    assert accept_reading(at(6), 18.0, 4.5, None, prev) is None  # supplier is late
    assert accept_reading(at(6), 21.0, 5.0, None, prev) == Reference(D, 21.0, 5.0)
    assert accept_reading(at(0, 5), 18.0, 4.5, None, None) is None  # nothing known: too early to tell
    assert accept_reading(at(6), None, 5.0, None, prev) is None


def test_dated_reading_wins():
    assert accept_reading(at(0, 5), 18.0, 4.5, D - timedelta(days=1), None).day == D - timedelta(days=1)
    assert accept_reading(at(6), 0.0, 0.0, D, None) == Reference(D, 0.0, 0.0)  # a real 0
    assert accept_reading(at(6), 3.0, 1.0, D + timedelta(days=1), None) is None  # today is not finished


def test_reading_date():
    item = lambda d: SimpleNamespace(date=d)  # noqa: E731
    assert reading_date({"x": SimpleNamespace(items=[item("2026-03-10")] * 3)}) == D
    assert reading_date({"x": {"items": [{"date": "2026-03-10T00:00:00"}]}}) == D
    assert reading_date({"x": {"items": [{"date": "2026-03-10"}, {"date": "2026-03-11"}]}}) is None
    assert reading_date({"x": {"a": 1}, "y": "text", "z": [1, 2], "q": {"items": [{}]}}) is None


def test_references_keep_revisions(tmp_path):
    led = Ledger(str(tmp_path / "l.db"))
    led.open()
    assert led.add_reference(Reference(D, 20.0, 4.0))
    assert not led.add_reference(Reference(D, 20.0, 4.0))
    assert led.add_reference(Reference(D, 20.5, 4.1))
    led.add_reference(Reference(D - timedelta(days=1), 10.0, None))
    assert led.references() == [Reference(D - timedelta(days=1), 10.0, None), Reference(D, 20.5, 4.1)]
    assert led.conn.execute("SELECT COUNT(*) FROM reference_days").fetchone()[0] == 3
    with pytest.raises(Exception, match="append-only"):
        led.conn.execute("DELETE FROM reference_days")
    led.close()
