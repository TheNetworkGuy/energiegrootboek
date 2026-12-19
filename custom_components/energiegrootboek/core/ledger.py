"""Append-only SQLite ledger (pure Python, stdlib only).

Raw measurements and prices are written once and never changed: UPDATE and
DELETE on those tables are blocked by triggers. Every later calculation can be
redone from this data. Only ``adapter_state`` (where each meter left off) is
mutable, because it is bookkeeping, not evidence.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

from .validate import Reference

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS samples (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_start  TEXT,
    ts_end    TEXT NOT NULL,
    channel   TEXT NOT NULL,
    pos_kwh   REAL NOT NULL DEFAULT 0,
    neg_kwh   REAL NOT NULL DEFAULT 0,
    quality   TEXT NOT NULL,
    source    TEXT,
    written   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS samples_end ON samples (ts_end);
CREATE INDEX IF NOT EXISTS samples_channel_end ON samples (channel, ts_end);
CREATE TABLE IF NOT EXISTS prices (
    slot_start  TEXT NOT NULL,
    slot_end    TEXT NOT NULL,
    kind        TEXT NOT NULL,
    eur_per_kwh REAL NOT NULL,
    source      TEXT NOT NULL,
    captured    TEXT NOT NULL,
    PRIMARY KEY (slot_start, kind, source)
);
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    kind    TEXT NOT NULL,
    detail  TEXT
);
CREATE TABLE IF NOT EXISTS adapter_state (
    channel TEXT PRIMARY KEY,
    state   TEXT NOT NULL
);
-- what the supplier reported per day. Revisions are added, the last one counts.
-- Additive, and ignored by older versions: no new schema version needed.
CREATE TABLE IF NOT EXISTS reference_days (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    day      TEXT NOT NULL,
    kwh      REAL NOT NULL,
    eur      REAL,
    source   TEXT,
    captured TEXT NOT NULL
);
-- derived results per hour (UTC). A cache, not a source: it can always be
-- deleted and rebuilt from samples and prices (schema 2).
CREATE TABLE IF NOT EXISTS hour_totals (
    hour   TEXT NOT NULL,
    metric TEXT NOT NULL,
    value  REAL NOT NULL,
    PRIMARY KEY (hour, metric)
);
"""

_GUARDS = [
    ("samples", "UPDATE"), ("samples", "DELETE"),
    ("prices", "UPDATE"), ("prices", "DELETE"),
    ("events", "UPDATE"), ("events", "DELETE"),
    ("reference_days", "UPDATE"), ("reference_days", "DELETE"),
]


@dataclass(frozen=True)
class SampleRow:
    ts_start: datetime | None
    ts_end: datetime
    channel: str
    pos_kwh: float
    neg_kwh: float
    quality: str
    source: str | None = None


def _utc(ts: datetime | None) -> str | None:
    if ts is None:
        return None
    if ts.tzinfo is None:
        raise ValueError("naive datetime not allowed in the ledger")
    return ts.astimezone(timezone.utc).isoformat(timespec="seconds")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Ledger:
    """Thread-safe wrapper; call from an executor in Home Assistant."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    # -- lifecycle -------------------------------------------------------
    def open(self) -> None:
        conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.executescript(_SCHEMA)
        for table, op in _GUARDS:
            conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS no_{op.lower()}_{table} "
                f"BEFORE {op} ON {table} BEGIN "
                f"SELECT RAISE(ABORT, '{table} is append-only'); END"
            )
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None:
            conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            conn.execute("INSERT INTO meta VALUES ('created', ?)", (_now(),))
        elif int(row[0]) > SCHEMA_VERSION:
            conn.close()
            raise RuntimeError(f"ledger schema {row[0]} is newer than this version supports")
        elif int(row[0]) < SCHEMA_VERSION:
            # additive migrations only: new tables are created above
            conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(SCHEMA_VERSION),))
        self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def begin_backup(self) -> None:
        """Keep the database file unchanged while it is being copied.

        Everything is first moved from the WAL into the database file. After that,
        new rows only go to the end of the WAL, so a copy of both files made at
        different moments is still consistent. Writing simply continues.
        The setting belongs to the connection: after a restart it is normal again.
        """
        with self._lock:
            self.conn.execute("PRAGMA wal_autocheckpoint=0")
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

    def end_backup(self) -> None:
        with self._lock:
            self.conn.execute("PRAGMA wal_autocheckpoint=1000")
            self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("ledger is not open")
        return self._conn

    # -- writes ----------------------------------------------------------
    def append_samples(
        self, rows: Iterable[SampleRow], states: dict[str, dict[str, Any]] | None = None
    ) -> int:
        """Store samples and where each meter left off, in one transaction.

        Together or not at all: if power failed in between, the same energy would
        be booked again after the restart. It is also one disk write per tick.
        """
        written = _now()
        data = [
            (_utc(r.ts_start), _utc(r.ts_end), r.channel, float(r.pos_kwh),
             float(r.neg_kwh), r.quality, r.source, written)
            for r in rows
        ]
        if not data and not states:
            return 0
        with self._lock:
            c = self.conn
            c.execute("BEGIN")
            try:
                c.executemany(
                    "INSERT INTO samples (ts_start, ts_end, channel, pos_kwh, neg_kwh,"
                    " quality, source, written) VALUES (?,?,?,?,?,?,?,?)",
                    data,
                )
                for channel, state in (states or {}).items():
                    self._put_state(channel, state)
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise
        return len(data)

    def append_prices(self, kind: str, source: str, slots: Iterable[Any]) -> tuple[int, int]:
        """Store price slots. Returns (new, conflicting).

        A slot already stored is never overwritten. If the new price differs,
        an event is logged so revisions stay visible.
        """
        captured = _now()
        new = conflicts = 0
        with self._lock:
            c = self.conn
            c.execute("BEGIN")
            try:
                for slot in slots:
                    start = _utc(slot.start)
                    existing = c.execute(
                        "SELECT eur_per_kwh FROM prices WHERE slot_start=? AND kind=? AND source=?",
                        (start, kind, source),
                    ).fetchone()
                    if existing is None:
                        c.execute(
                            "INSERT INTO prices VALUES (?,?,?,?,?,?)",
                            (start, _utc(slot.end), kind, float(slot.eur_per_kwh), source, captured),
                        )
                        new += 1
                    elif abs(existing[0] - slot.eur_per_kwh) > 1e-9:
                        conflicts += 1
                        c.execute(
                            "INSERT INTO events (ts, kind, detail) VALUES (?,?,?)",
                            (captured, "price_revision", json.dumps({
                                "slot_start": start, "kind": kind, "source": source,
                                "stored": existing[0], "seen": slot.eur_per_kwh,
                            })),
                        )
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise
        return new, conflicts

    def log_event(self, kind: str, detail: dict[str, Any] | None = None) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO events (ts, kind, detail) VALUES (?,?,?)",
                (_now(), kind, json.dumps(detail or {})),
            )

    def save_adapter_state(self, channel: str, state: dict[str, Any]) -> None:
        with self._lock:
            self._put_state(channel, state)

    def _put_state(self, channel: str, state: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO adapter_state VALUES (?, ?) "
            "ON CONFLICT(channel) DO UPDATE SET state=excluded.state",
            (channel, json.dumps(state)),
        )

    # -- reads -----------------------------------------------------------
    def load_adapter_states(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT channel, state FROM adapter_state").fetchall()
        return {ch: json.loads(st) for ch, st in rows}

    def totals(self, start: datetime, end: datetime, usable_only: bool = True) -> dict[str, tuple[float, float]]:
        """Sum pos/neg kWh per channel for samples ending in [start, end)."""
        sql = (
            "SELECT channel, SUM(pos_kwh), SUM(neg_kwh) FROM samples "
            "WHERE ts_end >= ? AND ts_end < ?"
        )
        if usable_only:
            sql += " AND quality IN ('ok','reset','gap')"
        sql += " GROUP BY channel"
        with self._lock:
            rows = self.conn.execute(sql, (_utc(start), _utc(end))).fetchall()
        return {ch: (p or 0.0, n or 0.0) for ch, p, n in rows}

    def rows_between(self, start: datetime, end: datetime) -> list[tuple[str, str, float, float]]:
        """Usable samples (ts_end, channel, pos, neg) ending in [start, end)."""
        with self._lock:
            return self.conn.execute(
                "SELECT ts_end, channel, pos_kwh, neg_kwh FROM samples "
                "WHERE ts_end >= ? AND ts_end < ? AND quality IN ('ok','reset','gap') "
                "ORDER BY ts_end",
                (_utc(start), _utc(end)),
            ).fetchall()

    def price_map(self, kind: str, start: datetime, end: datetime, source: str | None = None) -> dict[datetime, float]:
        """Slot start (UTC datetime) → price for slots overlapping [start, end)."""
        sql = "SELECT slot_start, eur_per_kwh FROM prices WHERE kind=? AND slot_end > ? AND slot_start < ?"
        args: list[Any] = [kind, _utc(start), _utc(end)]
        if source:
            sql += " AND source=?"
            args.append(source)
        sql += " ORDER BY captured"
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        out: dict[datetime, float] = {}
        for slot, price in rows:
            out.setdefault(datetime.fromisoformat(slot), price)
        return out

    # -- supplier figures -------------------------------------------------
    def add_reference(self, ref: Reference, source: str | None = None) -> bool:
        """Store a supplier figure; False if it equals the last one for that day."""
        with self._lock:
            row = self.conn.execute(
                "SELECT kwh, eur FROM reference_days WHERE day=? ORDER BY id DESC LIMIT 1",
                (ref.day.isoformat(),),
            ).fetchone()
            if row is not None and (row[0], row[1]) == (ref.kwh, ref.eur):
                return False
            self.conn.execute(
                "INSERT INTO reference_days (day, kwh, eur, source, captured) VALUES (?,?,?,?,?)",
                (ref.day.isoformat(), ref.kwh, ref.eur, source, _now()),
            )
        return True

    def references(self) -> list[Reference]:
        """The last figure per day, oldest day first."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT day, kwh, eur FROM reference_days WHERE id IN "
                "(SELECT MAX(id) FROM reference_days GROUP BY day) ORDER BY day"
            ).fetchall()
        return [Reference(date.fromisoformat(d), kwh, eur) for d, kwh, eur in rows]

    # -- hour cache ------------------------------------------------------
    def first_sample_end(self) -> datetime | None:
        with self._lock:
            row = self.conn.execute("SELECT MIN(ts_end) FROM samples").fetchone()
        return datetime.fromisoformat(row[0]) if row and row[0] else None

    def cache_key(self) -> str | None:
        with self._lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key='cache_key'").fetchone()
        return row[0] if row else None

    def reset_cache(self, key: str) -> None:
        """Drop all cached hours (rules or settings changed) and remember the new key."""
        with self._lock:
            c = self.conn
            c.execute("BEGIN")
            c.execute("DELETE FROM hour_totals")
            c.execute("INSERT OR REPLACE INTO meta VALUES ('cache_key', ?)", (key,))
            c.execute("COMMIT")

    def cached_until(self) -> datetime | None:
        """End of the last cached hour."""
        with self._lock:
            row = self.conn.execute("SELECT MAX(hour) FROM hour_totals").fetchone()
        if not row or not row[0]:
            return None
        return datetime.fromisoformat(row[0]) + timedelta(hours=1)

    def store_hours(self, hours: dict[datetime, dict[str, float]]) -> None:
        """Store computed hours; hours without data get a marker so they count as done."""
        with self._lock:
            c = self.conn
            c.execute("BEGIN")
            for hour, metrics in hours.items():
                c.execute("DELETE FROM hour_totals WHERE hour=?", (_utc(hour),))
                items = list(metrics.items()) or [("_done", 1.0)]
                c.executemany(
                    "INSERT INTO hour_totals VALUES (?, ?, ?)",
                    [(_utc(hour), k, v) for k, v in items],
                )
            c.execute("COMMIT")

    def sum_hours(self, start: datetime, end: datetime) -> dict[str, float]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT metric, SUM(value) FROM hour_totals WHERE hour >= ? AND hour < ? "
                "AND metric != '_done' GROUP BY metric",
                (_utc(start), _utc(end)),
            ).fetchall()
        return {k: v for k, v in rows}

    def hours(self, start: datetime, end: datetime) -> list[tuple[datetime, dict[str, float]]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT hour, metric, value FROM hour_totals WHERE hour >= ? AND hour < ? "
                "AND metric != '_done' ORDER BY hour",
                (_utc(start), _utc(end)),
            ).fetchall()
        out: dict[str, dict[str, float]] = {}
        for hour, metric, value in rows:
            out.setdefault(hour, {})[metric] = value
        return [(datetime.fromisoformat(h), m) for h, m in out.items()]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            c = self.conn
            n_samples = c.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
            last = c.execute("SELECT MAX(ts_end) FROM samples").fetchone()[0]
            n_prices = c.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
            last_price = c.execute("SELECT MAX(slot_end) FROM prices").fetchone()[0]
            bad = c.execute(
                "SELECT quality, COUNT(*) FROM samples WHERE quality NOT IN ('ok') GROUP BY quality"
            ).fetchall()
        return {
            "samples": n_samples,
            "last_sample": last,
            "price_slots": n_prices,
            "prices_until": last_price,
            "flagged": dict(bad),
        }
