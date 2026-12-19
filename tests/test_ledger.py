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


def test_hour_cache(tmp_path):
    from datetime import datetime, timedelta, timezone
    from core.ledger import Ledger
    led = Ledger(str(tmp_path / "c.db"))
    led.open()
    h0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert led.cache_key() is None and led.cached_until() is None
    led.reset_cache("k1")
    led.store_hours({h0: {"import_kwh": 1.0}, h0 + timedelta(hours=1): {}})
    assert led.cached_until() == h0 + timedelta(hours=2)
    assert led.sum_hours(h0, h0 + timedelta(hours=2)) == {"import_kwh": 1.0}
    assert led.hours(h0, h0 + timedelta(hours=2)) == [(h0, {"import_kwh": 1.0})]
    led.reset_cache("k2")  # settings changed: cache is gone, key remembered
    assert led.cache_key() == "k2" and led.cached_until() is None
    led.close()


def test_schema_upgrade_from_1(tmp_path):
    import sqlite3
    from core.ledger import Ledger
    path = str(tmp_path / "old.db")
    led = Ledger(path)
    led.open()
    led.conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    led.close()
    led = Ledger(path)
    led.open()
    assert led.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "2"
    led.close()


@pytest.mark.parametrize("order", [("", "-wal"), ("-wal", "")])
@pytest.mark.parametrize("minutes", [0, 5, 1500])
def test_copy_during_writes_is_restorable(tmp_path, order, minutes):
    """A backup copies the two files at different moments while sampling continues."""
    import shutil
    src, dst = tmp_path / "led.db", tmp_path / "restored"
    dst.mkdir()
    led = Ledger(str(src))
    led.open()

    def write(start, stop):
        for i in range(start, stop):
            led.append_samples([row(i, channel=c) for c in ("grid_import", "grid_export", "solar")])

    write(0, 1000)
    led.begin_backup()
    shutil.copy(f"{src}{order[0]}", dst)
    write(1000, 1000 + minutes)
    shutil.copy(f"{src}{order[1]}", dst)
    led.end_backup()
    write(3000, 3010)
    led.close()

    back = Ledger(str(dst / "led.db"))
    back.open()
    assert back.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    ids = [r[0] for r in back.conn.execute("SELECT ts_end FROM samples WHERE channel='solar' ORDER BY ts_end")]
    assert len(ids) == len(set(ids)) and len(ids) >= 1000  # everything up to the start of the backup
    back.append_samples([row(5000)])  # and the restored ledger can be used again
    back.close()


def test_samples_and_meter_state_are_stored_together(tmp_path):
    led = Ledger(str(tmp_path / "l.db"))
    led.open()
    t = datetime(2026, 3, 1, tzinfo=timezone.utc)
    row = SampleRow(t, t + timedelta(minutes=1), "grid_import", 0.1, 0, "ok")
    led.append_samples([row], {"grid_import": {"last_value": 1.0}})
    assert led.load_adapter_states() == {"grid_import": {"last_value": 1.0}}
    with pytest.raises(TypeError):  # storing a state fails: the samples are rolled back too
        led.append_samples([row], {"grid_import": {"last_value": 2.0}, "solar": {"last_value": object()}})
    assert led.stats()["samples"] == 1
    assert led.load_adapter_states() == {"grid_import": {"last_value": 1.0}}
    led.close()
