#!/usr/bin/env python3
"""check_all.py - proves all four assignment items, over real HTTP on localhost.

Nothing is mocked: every request below is a real HTTP request to a real server
holding a real SQLite database, so the concurrency is real too.

    python3 check_all.py

Exit code 0 = every check passed.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.api import build_demo_db, make_server
from app.rush import _post, rush_book, rush_move

RESULTS = []


# ---------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def running(lock: bool = True, unique_index: bool = True, race_delay: float = 0.0):
    """A fresh database + a real HTTP server on a free port."""
    workdir = tempfile.mkdtemp(prefix="clinic-")
    db_path = os.path.join(workdir, "clinic.db")
    db = build_demo_db(db_path, lock=lock, unique_index=unique_index, race_delay=race_delay)
    server = make_server(db, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, db
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(workdir, ignore_errors=True)


def get(url: str):
    with urllib.request.urlopen(url, timeout=30) as resp:
        return resp.status, json.loads(resp.read() or b"{}")


def codes(results):
    return Counter(status for status, _ in results)


def assert_invariants(db):
    """The three promises that must hold after every scenario."""
    double = db.rows(
        "SELECT slot_id, count(*) AS c FROM bookings WHERE status = 'confirmed'"
        " GROUP BY slot_id HAVING c > 1"
    )
    assert not double, f"a slot has two live bookings: {double}"

    unmarked = db.rows(
        "SELECT b.id, b.slot_id FROM bookings b JOIN slots s ON s.id = b.slot_id"
        " WHERE b.status = 'confirmed' AND s.status <> 'booked'"
    )
    assert not unmarked, f"a live booking sits on a slot still marked open: {unmarked}"

    leaked = db.rows(
        "SELECT s.id FROM slots s LEFT JOIN bookings b"
        " ON b.slot_id = s.id AND b.status = 'confirmed'"
        " WHERE s.status = 'booked' AND b.id IS NULL"
    )
    assert not leaked, f"a slot is marked booked with no booking on it: {leaked}"


def check(number: int, title: str, fn):
    started = time.time()
    try:
        evidence = fn()
        ok = True
    except AssertionError as exc:
        evidence, ok = str(exc), False
    except Exception as exc:  # noqa: BLE001 - a crash is a failed check, not a crashed run
        evidence, ok = f"{type(exc).__name__}: {exc}", False
    took = (time.time() - started) * 1000
    RESULTS.append((number, title, ok, evidence, took))
    print(f"[{number:02d}] {'PASS' if ok else 'FAIL'}  {title}   ({took:.0f} ms)")
    if evidence:
        print(f"        {evidence}")
    return ok


# ---------------------------------------------------------------------------
# ITEM 1 - the three Checkpoint pieces
# ---------------------------------------------------------------------------
def c01_schema():
    with running() as (_, db):
        tables = {r["name"] for r in db.rows("SELECT name FROM sqlite_master WHERE type='table'")}
        indexes = {r["name"] for r in db.rows("SELECT name FROM sqlite_master WHERE type='index'")}
        for needed in ("slots", "bookings", "idempotency_keys", "booking_events"):
            assert needed in tables, f"missing table {needed}"
        assert "ux_bookings_active_slot" in indexes, "missing the UNIQUE index"
        sql = db.rows("SELECT sql FROM sqlite_master WHERE name='ux_bookings_active_slot'")[0]["sql"]
        assert "status = 'confirmed'" in sql, "the unique index is not partial"
        return "4 tables + partial UNIQUE index on bookings(slot_id) WHERE status='confirmed'"


def c02_happy_path():
    with running() as (base, db):
        status, body = _post(f"{base}/slots/1/book", {"patient": "Mona"})
        assert status == 201, f"expected 201, got {status} {body}"
        assert body["slot_id"] == 1 and body["status"] == "confirmed"
        assert db.scalar("SELECT status FROM slots WHERE id=1") == "booked"
        events = db.rows("SELECT kind, to_slot FROM booking_events")
        assert events == [{"kind": "booked", "to_slot": 1}], events
        return f"201 booking_id={body['booking_id']}, slot 1 -> booked, 1 audit row"


def c03_double_book_409():
    with running() as (base, db):
        first, _ = _post(f"{base}/slots/1/book", {"patient": "Mona"})
        status, body = _post(f"{base}/slots/1/book", {"patient": "Ali"})
        assert first == 201
        assert status == 409 and body["error"] == "SLOT_TAKEN", f"{status} {body}"
        assert db.scalar("SELECT count(*) FROM bookings") == 1
        return "second request: 409 SLOT_TAKEN (we held the lock and decided, no crash)"


def c04_unknown_slot():
    with running() as (base, _):
        status, body = _post(f"{base}/slots/99/book", {"patient": "Mona"})
        assert status == 404 and body["error"] == "SLOT_NOT_FOUND", f"{status} {body}"
        return "404 SLOT_NOT_FOUND"


def c05_rush_one_winner():
    with running() as (base, db):
        results = rush_book(base, 1, 20)
        tally = codes(results)
        assert tally.get(201) == 1, f"expected exactly one 201, got {dict(tally)}"
        return f"20 simultaneous requests -> {dict(tally)}"


def c06_rush_nineteen_losers():
    with running() as (base, _):
        tally = codes(rush_book(base, 1, 20))
        assert tally.get(409) == 19, f"expected 19 x 409, got {dict(tally)}"
        losers = [b["error"] for s, b in rush_book(base, 2, 20) if s == 409]
        assert set(losers) == {"SLOT_TAKEN"}, set(losers)
        return "19 x 409, all of them the polite SLOT_TAKEN, not one database error"


def c07_rush_one_row():
    with running() as (base, db):
        rush_book(base, 1, 20)
        live = db.scalar("SELECT count(*) FROM bookings WHERE slot_id=1 AND status='confirmed'")
        assert live == 1, f"{live} live bookings on slot 1"
        assert db.scalar("SELECT count(*) FROM booking_events") == 1
        return "exactly 1 booking row and 1 audit row after the rush"


def c08_invariants():
    with running() as (base, db):
        rush_book(base, 1, 20)
        rush_book(base, 2, 12)
        assert_invariants(db)
        booked = db.scalar("SELECT count(*) FROM slots WHERE status='booked'")
        assert booked == 2, booked
        return "no double booking, no slot left open with a booking, no booked slot without one"


def c09_idempotent_retry():
    with running() as (base, db):
        first_status, first = _post(f"{base}/slots/1/book",
                                    {"patient": "Mona"}, {"Idempotency-Key": "req-abc-1"})
        second_status, second = _post(f"{base}/slots/1/book",
                                      {"patient": "Mona"}, {"Idempotency-Key": "req-abc-1"})
        assert first_status == 201 and second_status == 201
        assert first["booking_id"] == second["booking_id"], (first, second)
        assert db.scalar("SELECT count(*) FROM bookings") == 1
        return f"retry with the same key -> same booking_id {first['booking_id']}, 1 row total"


def c10_idempotent_body_identical():
    with running() as (base, _):
        _, first = _post(f"{base}/slots/1/book", {"patient": "Mona"},
                         {"Idempotency-Key": "req-abc-2"})
        _, second = _post(f"{base}/slots/1/book", {"patient": "Mona"},
                          {"Idempotency-Key": "req-abc-2"})
        assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
        return "the replayed body is byte for byte the original 201"


def c11_key_is_not_a_master_key():
    with running() as (base, db):
        _post(f"{base}/slots/1/book", {"patient": "Mona"}, {"Idempotency-Key": "req-1"})
        status, body = _post(f"{base}/slots/1/book", {"patient": "Ali"},
                             {"Idempotency-Key": "req-2"})
        assert status == 409 and body["error"] == "SLOT_TAKEN", f"{status} {body}"
        assert db.scalar("SELECT count(*) FROM bookings") == 1
        return "a fresh key on a taken slot still gets 409: the key repeats a request, it does not reserve a slot"


def c12_one_key_row():
    with running() as (base, db):
        for _ in range(3):
            _post(f"{base}/slots/1/book", {"patient": "Mona"}, {"Idempotency-Key": "req-abc-3"})
        keys = db.scalar("SELECT count(*) FROM idempotency_keys")
        assert keys == 1, keys
        return "3 sends, 1 key row, 1 booking"


# ---------------------------------------------------------------------------
# ITEM 2 - reschedule twice   |   ITEM 3 - rush_move
# ---------------------------------------------------------------------------
def c13_move_once():
    with running() as (base, db):
        _, booking = _post(f"{base}/slots/1/book", {"patient": "Mona"})
        status, body = _post(f"{base}/bookings/{booking['booking_id']}/reschedule", {"slot_id": 2})
        assert status == 200 and body["moved"] is True, f"{status} {body}"
        assert db.scalar("SELECT status FROM slots WHERE id=1") == "open"
        assert db.scalar("SELECT status FROM slots WHERE id=2") == "booked"
        assert db.scalar("SELECT count(*) FROM booking_events WHERE kind='moved'") == 1
        return "moved 1 -> 2: old slot free again, new slot booked, 1 audit row"


def c14_move_twice_same_target():
    """The assignment's question: send the same move again, with no key."""
    with running() as (base, db):
        _, booking = _post(f"{base}/slots/1/book", {"patient": "Mona"})
        bid = booking["booking_id"]
        first = _post(f"{base}/bookings/{bid}/reschedule", {"slot_id": 2})
        second = _post(f"{base}/bookings/{bid}/reschedule", {"slot_id": 2})
        third = _post(f"{base}/bookings/{bid}/reschedule", {"slot_id": 2})
        assert first[0] == 200 and first[1]["moved"] is True
        assert second[0] == 200 and second[1]["moved"] is False, second
        assert third[1]["moved"] is False
        assert db.scalar("SELECT count(*) FROM bookings") == 1
        assert db.scalar("SELECT count(*) FROM booking_events WHERE kind='moved'") == 1, \
            "a repeated move wrote a second audit row"
        assert db.scalar("SELECT slot_id FROM bookings WHERE id=?", (bid,)) == 2
        assert_invariants(db)
        return "2nd and 3rd send: 200 moved=false, still 1 booking, still 1 audit row, no slot leaked"


def c15_move_into_taken_slot():
    with running() as (base, db):
        _, a = _post(f"{base}/slots/1/book", {"patient": "Mona"})
        _post(f"{base}/slots/2/book", {"patient": "Ali"})
        status, body = _post(f"{base}/bookings/{a['booking_id']}/reschedule", {"slot_id": 2})
        assert status == 409 and body["error"] == "SLOT_TAKEN", f"{status} {body}"
        assert db.scalar("SELECT slot_id FROM bookings WHERE id=?", (a["booking_id"],)) == 1
        assert db.scalar("SELECT status FROM slots WHERE id=1") == "booked"
        assert_invariants(db)
        return "409 and the booking stayed on slot 1: a refused move is not a half move"


def c16_rush_move():
    """ITEM 3 - rush_move: five bookings racing into the same free slot."""
    with running() as (base, db):
        bookings = []
        for slot in range(1, 6):
            _, body = _post(f"{base}/slots/{slot}/book", {"patient": f"p{slot}"})
            bookings.append(body["booking_id"])
        results = rush_move(base, bookings, 6)
        tally = codes(results)
        assert tally.get(200) == 1, f"expected exactly one move to win, got {dict(tally)}"
        assert tally.get(409) == len(bookings) - 1, dict(tally)
        assert db.scalar("SELECT count(*) FROM bookings WHERE slot_id=6") == 1
        stayed = db.scalar("SELECT count(*) FROM bookings WHERE slot_id BETWEEN 1 AND 5")
        assert stayed == len(bookings) - 1, f"{stayed} losers kept their slot"
        assert_invariants(db)
        return f"{len(bookings)} moves at once -> {dict(tally)}, losers kept their own slots"


# ---------------------------------------------------------------------------
# ITEM 4 - remove the lock, translate the database's refusal to 409
# ---------------------------------------------------------------------------
def c17_no_lock():
    with running(lock=False, race_delay=0.05) as (base, db):
        tally = codes(rush_book(base, 1, 20))
        assert tally.get(201) == 1, f"the index should still save us: {dict(tally)}"
        assert tally.get(409) == 19, dict(tally)
        codes_seen = Counter(b["error"] for s, b in rush_book(base, 2, 20) if s == 409)
        assert set(codes_seen) <= {"SLOT_TAKEN_BY_DB", "DB_BUSY"}, codes_seen
        assert sum(codes_seen.values()) == 19, codes_seen
        # The refusals must be the database's, not a polite pre-check: without the
        # lock, every request that read "open" before the winner committed can only
        # be stopped by the UNIQUE index. A request that arrived after the commit
        # still gets the normal SLOT_TAKEN - it was simply late, and that is fine.
        assert codes_seen.get("SLOT_TAKEN_BY_DB", 0) > 0, \
            "no request lost the race, so this proves nothing"
        db_refusals = codes_seen.get("SLOT_TAKEN_BY_DB", 0)
        assert_invariants(db)
        with running(lock=False, unique_index=False, race_delay=0.05) as (base2, db2):
            broken = codes(rush_book(base2, 1, 20))
            winners = broken.get(201, 0)
            assert winners > 1, f"expected a double booking with the index gone, got {dict(broken)}"
            dupes = db2.rows(
                "SELECT slot_id, count(*) AS c FROM bookings WHERE status='confirmed'"
                " GROUP BY slot_id HAVING c > 1"
            )
            assert dupes, "no duplicate found"
            return (f"lock removed: {dict(tally)}, {db_refusals} of the 19 refusals came from the "
                    f"database itself ({dict(codes_seen)}); lock AND index removed: "
                    f"{winners} bookings on one slot")
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
CHECKS = [
    ("schema: tables + partial UNIQUE index", c01_schema),
    ("book a free slot -> 201, slot booked, audit row", c02_happy_path),
    ("book it again -> 409 SLOT_TAKEN", c03_double_book_409),
    ("book a slot that does not exist -> 404", c04_unknown_slot),
    ("rush: 20 at once -> exactly one 201", c05_rush_one_winner),
    ("rush: the other 19 -> 409", c06_rush_nineteen_losers),
    ("rush: one booking row, one audit row", c07_rush_one_row),
    ("invariants hold after the rush", c08_invariants),
    ("idempotency: same key -> same booking", c09_idempotent_retry),
    ("idempotency: replayed body is identical", c10_idempotent_body_identical),
    ("idempotency: new key does not unlock a taken slot", c11_key_is_not_a_master_key),
    ("idempotency: one key row for three sends", c12_one_key_row),
    ("reschedule: move A -> B", c13_move_once),
    ("reschedule A -> B twice: second is a no-op (item 2)", c14_move_twice_same_target),
    ("reschedule into a taken slot -> 409, no half move", c15_move_into_taken_slot),
    ("rush_move: one winner, losers keep their slots (item 3)", c16_rush_move),
    ("lock removed -> the database answers 409 (item 4)", c17_no_lock),
]


def main() -> int:
    print("=" * 78)
    print("Nile Family Clinic - Session 6 - check_all.py")
    print(f"python {sys.version.split()[0]} | sqlite {__import__('sqlite3').sqlite_version}"
          " | real HTTP on 127.0.0.1")
    print("=" * 78)
    for number, (title, fn) in enumerate(CHECKS, start=1):
        check(number, title, fn)

    passed = sum(1 for _, _, ok, _, _ in RESULTS if ok)
    total = len(RESULTS)
    print("-" * 78)
    print(f"{passed}/{total} checks passed")
    if passed != total:
        print("FAILED:")
        for number, title, ok, evidence, _ in RESULTS:
            if not ok:
                print(f"  [{number:02d}] {title}\n       {evidence}")
    print("=" * 78)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
