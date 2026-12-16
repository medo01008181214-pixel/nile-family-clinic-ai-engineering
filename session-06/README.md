# Nile Family Clinic - Session 6 assignment

Reliable pipelines & safe booking: a slot that survives a rush, a retry and a crash.

This is a self-contained answer to the four assignment items. The repo held only a
README, so nothing here extends earlier session code.

## Run it

No Postgres, no pip install, no network. Python 3.8+ only.

```bash
python3 check_all.py          # 17 checks, real HTTP on 127.0.0.1, ~9 seconds
python3 -m app.api --port 8000   # then curl it
python3 -m app.api --port 8000 --no-lock   # item 4: the same API with the lock removed
```

`check_all.py` exits 0 only if every check passes. Its real output is in
`check_all_output.txt`.

## What is where

| File | What it holds |
| --- | --- |
| `app/db.py` | schema, one connection per request, `transaction()` = the lock, and the PostgreSQL equivalent of every line |
| `app/service.py` | the rules: `book_slot()` (item 1), `reschedule()` (item 2), both also in lock-free mode (item 4) |
| `app/rush.py` | `rush_book()` and `rush_move()` - the concurrency bursts (item 3) |
| `app/api.py` | the HTTP routes and the error -> status-code mapping |
| `sql/postgres.sql` | the same schema in PostgreSQL, with `SELECT ... FOR UPDATE` written out |
| `check_all.py` | the 17 checks |
| `شرح-الاسايمنت-بالعربي.md` | the plain-Arabic explanation of all four items |

## The four items

1. **The three Checkpoint pieces** - `book_slot()` in `app/service.py`:
   - the lock: `BEGIN IMMEDIATE` in `transaction()` (SQLite) / `SELECT ... FOR UPDATE` (Postgres),
     taken *before* the slot is read
   - the Idempotency-Key: `idempotency_keys` table, one row per key holding the answer
     already given, so a retry replays the 201 instead of booking again
   - one transaction per request: the slot read, the booking insert, the slot update,
     the audit row and the key row all commit together or not at all

2. **Reschedule the same slot twice** - `reschedule()` returns `200 moved=false` on the
   second call. A move is not a create: the row already exists and its id is in the URL,
   so there is nothing to duplicate, and moving to the slot you are already on has
   nothing to release and nothing to insert. Checks 13-14.

3. **rush_move** - `app/rush.py`. Five bookings race into the same free slot at the same
   moment: exactly one wins, the losers keep the slot they already had, and no slot ends
   up with two live bookings. Check 16.

4. **Remove the lock** - `Database(lock=False)`. The pre-check can now read `open` and
   then write, so the database is the only thing left: the partial UNIQUE index refuses
   the loser with `SQLITE_CONSTRAINT` (Postgres `23505`), and the API translates it into
   `409 SLOT_TAKEN_BY_DB`. Check 17 also runs the same code with the index dropped, to
   show what actually breaks: 20 bookings on one slot.

## SQLite here, PostgreSQL in the lab

Same design, same statements where the engines agree. The two differences:

| | PostgreSQL (lab) | SQLite (this copy) |
| --- | --- | --- |
| the lock | `SELECT ... FOR UPDATE` locks one row | `BEGIN IMMEDIATE` locks the whole database |
| a lost race | `23505 duplicate key` | `IntegrityError: UNIQUE constraint failed` |
| the unique index | `CREATE UNIQUE INDEX ... WHERE status='confirmed'` | identical |

`BEGIN IMMEDIATE` is coarser than a row lock: it serialises every writer, not just the
ones touching the same slot. For this lab the guarantee is the same. On a real clinic
with many doctors you would want the row lock back.

`app/db.py` and `app/service.py` carry the PostgreSQL statement next to every place it
matters, and `sql/postgres.sql` is the whole schema in PostgreSQL.

## Note on rush_move

The lab file `labs/check_all.py` is not in this repo, so `rush_move` is rebuilt here from
what the session slide says it does: the move path under a rush. It is a burst of
reschedule requests aimed at one free slot.
