"""Storage layer for the Nile Family Clinic booking lab (Session 6).

Why SQLite in this copy
-----------------------
The lab is written for PostgreSQL. This copy has to run on a laptop with
nothing installed, so the same design is expressed on SQLite (which ships with
Python). The design is identical:

    * one connection per request
    * one transaction per request
    * take the lock BEFORE you decide
    * a UNIQUE constraint as the last line of defence

Every place the two engines differ is marked  [SQLITE vs POSTGRES]
with the PostgreSQL statement written next to it.

    PostgreSQL                                    This copy (SQLite)
    ------------------------------------------    --------------------------------
    SELECT ... FROM slots WHERE id=%s FOR UPDATE  BEGIN IMMEDIATE (database lock)
    BEGIN / COMMIT / ROLLBACK per request          identical
    UNIQUE INDEX ... WHERE status='confirmed'      identical, supported as written
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from datetime import datetime, timezone


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SCHEMA = [
    # 1. the thing being sold
    """
    CREATE TABLE IF NOT EXISTS slots (
        id        INTEGER PRIMARY KEY,
        doctor    TEXT    NOT NULL,
        starts_at TEXT    NOT NULL,
        status    TEXT    NOT NULL DEFAULT 'open'
                  CHECK (status IN ('open', 'booked'))
    )
    """,
    # 2. the booking. idempotency_key is nullable: a caller may book without one
    """
    CREATE TABLE IF NOT EXISTS bookings (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        slot_id         INTEGER NOT NULL REFERENCES slots(id),
        patient         TEXT    NOT NULL,
        status          TEXT    NOT NULL DEFAULT 'confirmed'
                        CHECK (status IN ('confirmed', 'cancelled')),
        idempotency_key TEXT,
        created_at      TEXT    NOT NULL,
        updated_at      TEXT    NOT NULL
    )
    """,
    # 3. THE GUARANTEE, in the database itself: a slot can have at most one
    #    live booking, even if every line of Python above is wrong.
    #    Postgres: same statement, verbatim.
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_bookings_active_slot
        ON bookings (slot_id)
        WHERE status = 'confirmed'
    """,
    # 4. the request log that makes a retry safe: one row per Idempotency-Key,
    #    holding the answer we already gave, so a retry gets the same answer.
    """
    CREATE TABLE IF NOT EXISTS idempotency_keys (
        key             TEXT    PRIMARY KEY,
        endpoint        TEXT    NOT NULL,
        response_status INTEGER NOT NULL,
        response_body   TEXT    NOT NULL,
        created_at      TEXT    NOT NULL
    )
    """,
    # 5. audit trail: one row per thing that really happened (not per request)
    """
    CREATE TABLE IF NOT EXISTS booking_events (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        booking_id INTEGER NOT NULL REFERENCES bookings(id),
        kind       TEXT    NOT NULL CHECK (kind IN ('booked', 'moved')),
        from_slot  INTEGER,
        to_slot    INTEGER NOT NULL,
        at         TEXT    NOT NULL
    )
    """,
]


class Database:
    """A database file plus the lock policy for the requests that use it.

    lock=True   the real design: write lock held for the whole request
    lock=False  the broken design used by assignment item 4: no lock at all,
                so the only thing left is the UNIQUE index

    race_delay is only used with lock=False. It pauses between reading the slot
    and writing the booking, which is the window a real server has anyway
    (network, template rendering, a second query). Without the pause the window
    is a few microseconds and a 20-request burst might miss it; with it, the
    race is always visible and the test is not a coin flip.
    """

    def __init__(self, path: str, lock: bool = True, race_delay: float = 0.0):
        self.path = os.path.abspath(path)
        self.lock = lock
        self.race_delay = race_delay
        os.makedirs(os.path.dirname(self.path), exist_ok=True)

    # -- connections -------------------------------------------------------
    def connect(self) -> sqlite3.Connection:
        """One connection per request, autocommit off by hand (we send BEGIN)."""
        conn = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        return conn

    # -- schema ------------------------------------------------------------
    def create_schema(self, drop: bool = False, unique_index: bool = True) -> None:
        conn = self.connect()
        try:
            if drop:
                for table in ("booking_events", "idempotency_keys", "bookings", "slots"):
                    conn.execute(f"DROP TABLE IF EXISTS {table}")
                conn.execute("DROP INDEX IF EXISTS ux_bookings_active_slot")
            for stmt in SCHEMA:
                if not unique_index and "ux_bookings_active_slot" in stmt:
                    continue  # counterfactual: drop the last line of defence too
                conn.execute(stmt)
        finally:
            conn.close()

    def seed(self, slots) -> None:
        """slots = [(id, doctor, starts_at), ...]"""
        conn = self.connect()
        try:
            with transaction(conn):
                for slot_id, doctor, starts_at in slots:
                    conn.execute(
                        "INSERT INTO slots (id, doctor, starts_at, status) VALUES (?, ?, ?, 'open')",
                        (slot_id, doctor, starts_at),
                    )
        finally:
            conn.close()

    # -- helpers used by check_all.py --------------------------------------
    def scalar(self, sql: str, params=()):
        conn = self.connect()
        try:
            row = conn.execute(sql, params).fetchone()
            return None if row is None else row[0]
        finally:
            conn.close()

    def rows(self, sql: str, params=()):
        conn = self.connect()
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()


@contextlib.contextmanager
def transaction(conn: sqlite3.Connection):
    """One transaction per request, write lock taken up front.

    [SQLITE vs POSTGRES]
        SQLite:   BEGIN IMMEDIATE takes the database write lock right now, so a
                  second request blocks here until this one COMMITs. Coarser than
                  Postgres, same effect for this lab: nobody else can be half way
                  through a booking while we decide.
        Postgres: you do not write BEGIN; the lock is taken by the
                  SELECT ... FROM slots WHERE id = %s FOR UPDATE in service.py.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
