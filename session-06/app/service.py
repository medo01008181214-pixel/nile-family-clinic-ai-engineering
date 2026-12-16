"""The booking rules. Everything the assignment asks for lives in this file.

Read this file top to bottom and you have the three Checkpoint answers plus
items 2 and 4 of the assignment:

    book_slot()   row lock + Idempotency-Key + one transaction per request
    reschedule()  a move, not a creation -> the second identical call is a no-op
    rush_*        the same code under 20 requests at the same moment
"""

from __future__ import annotations

import json
import sqlite3
import time

from .db import transaction, utcnow


# ---------------------------------------------------------------------------
# errors -> HTTP
# ---------------------------------------------------------------------------
class ApiError(Exception):
    status = 500
    code = "ERROR"

    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.message = message
        self.extra = extra

    def body(self) -> dict:
        return {"error": self.code, "message": self.message, **self.extra}


class BadRequest(ApiError):
    status, code = 400, "BAD_REQUEST"


class SlotNotFound(ApiError):
    status, code = 404, "SLOT_NOT_FOUND"


class BookingNotFound(ApiError):
    status, code = 404, "BOOKING_NOT_FOUND"


class SlotTaken(ApiError):
    """We looked, we were holding the lock, and the answer is: taken. A decision."""

    status, code = 409, "SLOT_TAKEN"


class SlotTakenByDatabase(ApiError):
    """We did NOT hold a lock, so the database had to say no. A crash, not a decision.

    Postgres raises SQLSTATE 23505 (duplicate key) here; SQLite raises
    IntegrityError "UNIQUE constraint failed: index 'ux_bookings_active_slot'".
    """

    status, code = 409, "SLOT_TAKEN_BY_DB"


class DatabaseBusy(ApiError):
    """The engine refused to hand us the write lock in time (SQLITE_BUSY / 55P03)."""

    status, code = 409, "DB_BUSY"


class _Replay(Exception):
    """Internal: this request already happened; send back the answer we stored."""

    def __init__(self, status: int, body: dict):
        self.status, self.body = status, body


def _lookup_key(conn, key):
    row = conn.execute(
        "SELECT response_status, response_body FROM idempotency_keys WHERE key = ?",
        (key,),
    ).fetchone()
    if row is None:
        return None
    return row["response_status"], json.loads(row["response_body"])


# ---------------------------------------------------------------------------
# ITEM 1 - book a slot safely
# ---------------------------------------------------------------------------
def book_slot(db, slot_id: int, patient: str, idempotency_key: str | None = None):
    """POST /slots/<slot_id>/book  ->  (status, body)

    Three things at once, which is the whole Checkpoint:

      1. a lock on the slot, taken BEFORE we look at it
      2. an Idempotency-Key, so a retry of a lost 201 cannot book twice
      3. exactly one transaction per request, so a crash leaves nothing half done
    """
    if not patient:
        raise BadRequest("patient is required")

    conn = db.connect()
    try:
        if db.lock:
            # ONE transaction for the whole request.
            with transaction(conn):
                return _book(conn, slot_id, patient, idempotency_key)
        # Broken mode (assignment item 4): no lock, no transaction around the
        # decision. Each statement commits by itself, so two requests can both
        # read "open" before either one writes.
        return _book(conn, slot_id, patient, idempotency_key, delay=db.race_delay)
    except _Replay as replay:
        return replay.status, replay.body
    except sqlite3.IntegrityError as exc:
        # In locked mode we get here only for a race between two requests that
        # carry the SAME key: the second one lost the PRIMARY KEY insert.
        if idempotency_key:
            seen = _lookup_key(conn, idempotency_key)
            if seen is not None:
                return seen
        raise SlotTakenByDatabase(str(exc)) from exc
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc) or "busy" in str(exc):
            raise DatabaseBusy(str(exc)) from exc
        raise
    finally:
        conn.close()


def _book(conn, slot_id: int, patient: str, key: str | None, delay: float = 0.0):
    # STEP 1 - the lock, then the read.
    # [SQLITE vs POSTGRES]  Postgres:
    #     SELECT id, status FROM slots WHERE id = %s FOR UPDATE;
    # SQLite has no row locks, so the write lock taken by BEGIN IMMEDIATE in
    # transaction() is what makes this line safe: nobody else is inside a
    # booking transaction while we are.
    slot = conn.execute(
        "SELECT id, status FROM slots WHERE id = ?", (slot_id,)
    ).fetchone()
    if slot is None:
        raise SlotNotFound(f"slot {slot_id} does not exist")

    # Only the broken, lock-free mode pauses here: it widens the window between
    # "I read open" and "I write" so the race is visible instead of a coin flip.
    if delay:
        time.sleep(delay)

    # STEP 2 - have we already answered this exact request?
    if key:
        seen = _lookup_key(conn, key)
        if seen is not None:
            raise _Replay(*seen)

    # STEP 3 - the decision, taken while we hold the lock.
    if slot["status"] != "open":
        raise SlotTaken(f"slot {slot_id} is already booked")

    now = utcnow()
    cur = conn.execute(
        "INSERT INTO bookings (slot_id, patient, status, idempotency_key, created_at, updated_at)"
        " VALUES (?, ?, 'confirmed', ?, ?, ?)",
        (slot_id, patient, key, now, now),
    )
    booking_id = cur.lastrowid
    conn.execute("UPDATE slots SET status = 'booked' WHERE id = ?", (slot_id,))
    conn.execute(
        "INSERT INTO booking_events (booking_id, kind, from_slot, to_slot, at)"
        " VALUES (?, 'booked', NULL, ?, ?)",
        (booking_id, slot_id, now),
    )

    body = {
        "booking_id": booking_id,
        "slot_id": slot_id,
        "patient": patient,
        "status": "confirmed",
        "idempotency_key": key,
        "created_at": now,
    }
    if key:
        conn.execute(
            "INSERT INTO idempotency_keys (key, endpoint, response_status, response_body, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (key, f"POST /slots/{slot_id}/book", 201, json.dumps(body, sort_keys=True), now),
        )
    return 201, body


# ---------------------------------------------------------------------------
# ITEM 2 - move a booking to another slot
# ---------------------------------------------------------------------------
def reschedule(db, booking_id: int, new_slot_id: int):
    """POST /bookings/<booking_id>/reschedule  ->  (status, body)

    A MOVE is not a CREATE. That is why this endpoint needs no Idempotency-Key:

      * the booking row already exists, and its id is in the URL, so a retry
        cannot create a second row - it can only move the same row again
      * moving to the slot you are already on is a no-op: nothing to release,
        nothing to insert, no audit row
      * the whole move is one transaction, so a crash either moved it or did not

    Send it twice, and the second one finds the work already done.
    """
    conn = db.connect()
    try:
        if db.lock:
            with transaction(conn):
                return _move(conn, booking_id, new_slot_id)
        try:
            return _move(conn, booking_id, new_slot_id)
        except sqlite3.IntegrityError as exc:
            raise SlotTakenByDatabase(str(exc)) from exc
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                raise DatabaseBusy(str(exc)) from exc
            raise
    finally:
        conn.close()


def _move(conn, booking_id: int, new_slot_id: int):
    # [SQLITE vs POSTGRES]  SELECT id, slot_id FROM bookings WHERE id = %s FOR UPDATE;
    booking = conn.execute(
        "SELECT id, slot_id, status FROM bookings WHERE id = ?", (booking_id,)
    ).fetchone()
    if booking is None or booking["status"] != "confirmed":
        raise BookingNotFound(f"booking {booking_id} does not exist")

    old_slot = booking["slot_id"]

    # THE NO-OP. This is the answer to "why is the second move safe without a key?"
    if old_slot == new_slot_id:
        return 200, {
            "booking_id": booking_id,
            "slot_id": new_slot_id,
            "moved": False,
            "reason": "booking is already on this slot, nothing changed",
        }

    target = conn.execute(
        "SELECT id, status FROM slots WHERE id = ?", (new_slot_id,)
    ).fetchone()
    if target is None:
        raise SlotNotFound(f"slot {new_slot_id} does not exist")
    if target["status"] != "open":
        raise SlotTaken(f"slot {new_slot_id} is already booked")

    now = utcnow()
    conn.execute(
        "UPDATE bookings SET slot_id = ?, updated_at = ? WHERE id = ?",
        (new_slot_id, now, booking_id),
    )
    conn.execute("UPDATE slots SET status = 'open' WHERE id = ?", (old_slot,))
    conn.execute("UPDATE slots SET status = 'booked' WHERE id = ?", (new_slot_id,))
    conn.execute(
        "INSERT INTO booking_events (booking_id, kind, from_slot, to_slot, at)"
        " VALUES (?, 'moved', ?, ?, ?)",
        (booking_id, old_slot, new_slot_id, now),
    )
    return 200, {
        "booking_id": booking_id,
        "slot_id": new_slot_id,
        "moved": True,
        "from_slot": old_slot,
    }
