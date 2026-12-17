import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from core.ledger import Ledger, SampleRow
from core.prices import PriceSlot

T0 = datetime(2027, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def ledger(tmp_path):
    lg = Ledger(str(tmp_path / "test.db"))
    lg.open()
    yield lg
    lg.close()


def row(minute, channel="grid_import", pos=0.01, neg=0.0, quality="ok"):
    return SampleRow(T0 + timedelta(minutes=minute - 1), T0 + timedelta(minutes=minute),
                     channel, pos, neg, quality)


def test_append_and_totals(ledger):
    ledger.append_samples([row(1), row(2), row(3, quality="suspect", pos=99)])
    ledger.append_samples([row(2, channel="grid", pos=0.0, neg=0.02)])
    totals = ledger.totals(T0, T0 + timedelta(hours=1))
    assert totals["grid_import"][0] == pytest.approx(0.02)
    assert totals["grid"][1] == pytest.approx(0.02)
    all_rows = ledger.totals(T0, T0 + timedelta(hours=1), usable_only=False)
    assert all_rows["grid_import"][0] == pytest.approx(99.02)


@pytest.mark.parametrize("sql", [
    "UPDATE samples SET pos_kwh = 5",
    "DELETE FROM samples",
    "DELETE FROM prices",
    "UPDATE events SET kind='x'",
])
def test_append_only(ledger, sql):
    ledger.append_samples([row(1)])
    ledger.append_prices("import", "s", [PriceSlot(T0, T0 + timedelta(minutes=15), 0.2)])
    ledger.log_event("x")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        ledger.conn.execute(sql)


def test_naive_datetime_rejected(ledger):
    with pytest.raises(ValueError):
        ledger.append_samples([SampleRow(None, datetime(2027, 1, 1), "grid", 1, 0, "ok")])


def test_prices_first_write_wins_and_revisions_logged(ledger):
    slot = PriceSlot(T0, T0 + timedelta(minutes=15), 0.20)
    assert ledger.append_prices("import", "s", [slot]) == (1, 0)
    assert ledger.append_prices("import", "s", [slot]) == (0, 0)
    revised = PriceSlot(T0, T0 + timedelta(minutes=15), 0.25)
    assert ledger.append_prices("import", "s", [revised]) == (0, 1)
    stored = ledger.conn.execute("SELECT eur_per_kwh FROM prices").fetchone()[0]
    assert stored == 0.20
    kinds = [k for (k,) in ledger.conn.execute("SELECT kind FROM events")]
    assert "price_revision" in kinds


def test_adapter_state_roundtrip(ledger):
    ledger.save_adapter_state("grid", {"last_value": 1.0})
    ledger.save_adapter_state("grid", {"last_value": 2.0})
    assert ledger.load_adapter_states() == {"grid": {"last_value": 2.0}}


def test_reopen_keeps_data(tmp_path):
    path = str(tmp_path / "x.db")
    a = Ledger(path)
    a.open()
    a.append_samples([row(1)])
    a.close()
    b = Ledger(path)
    b.open()
    assert b.stats()["samples"] == 1
    b.close()


def test_failed_batch_is_rolled_back(ledger):
    good = row(1)
    bad = SampleRow(None, datetime(2027, 1, 1), "grid", 1, 0, "ok")
    with pytest.raises(ValueError):
        ledger.append_samples([good, bad])
    assert ledger.stats()["samples"] == 0
