from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from core.prices import parse_slots, price_at

AMS = ZoneInfo("Europe/Amsterdam")


def test_parse_datetime_objects_and_strings():
    start = datetime(2027, 3, 1, 0, 0, tzinfo=AMS)
    raw = [
        {"from": start, "till": start + timedelta(minutes=15), "price": 0.21},
        {"from": (start + timedelta(minutes=15)).isoformat(), "till": None, "price": "0.19"},
    ]
    slots = parse_slots(raw)
    assert [s.eur_per_kwh for s in slots] == [0.21, 0.19]
    assert slots[1].end - slots[1].start == timedelta(minutes=15)


def test_skips_bad_items_and_naive_times():
    raw = [
        {"from": datetime(2027, 1, 1), "price": 0.1},
        {"from": "2027-01-01T00:00:00+01:00", "price": "x"},
        "garbage",
        {"start": "2027-01-01T00:15:00+01:00", "end": "2027-01-01T00:00:00+01:00", "price": 1},
    ]
    assert parse_slots(raw) == []
    assert parse_slots(None) == []


def test_negative_price_and_duplicates():
    raw = [
        {"from": "2027-05-01T13:00:00+02:00", "price": -0.05},
        {"from": "2027-05-01T11:00:00+00:00", "price": 0.30},  # same instant, later duplicate
    ]
    slots = parse_slots(raw)
    assert len(slots) == 1 and slots[0].eur_per_kwh == -0.05


def test_dst_change_slots():
    # last Sunday of October: 02:00-03:00 local happens twice
    raw = [
        {"from": "2027-10-31T02:45:00+02:00", "price": 0.1},
        {"from": "2027-10-31T02:00:00+01:00", "price": 0.2},
    ]
    slots = parse_slots(raw)
    assert len(slots) == 2 and slots[0].eur_per_kwh == 0.1


def test_price_at():
    slots = parse_slots([{"from": "2027-01-01T00:00:00+00:00", "till": "2027-01-01T00:15:00+00:00", "price": 0.2}])
    assert price_at(slots, datetime(2027, 1, 1, 0, 14, tzinfo=timezone.utc)) == 0.2
    assert price_at(slots, datetime(2027, 1, 1, 0, 15, tzinfo=timezone.utc)) is None
