-- The PostgreSQL version of the schema, for reference.
-- This is the SQL the lab uses. app/db.py runs the SQLite translation of it.
--
--   1. one live booking per slot, enforced by the database
--   2. the Idempotency-Key table: one row per key, holding the answer we gave
--   3. an audit table: one row per real event, not per request

CREATE TABLE IF NOT EXISTS slots (
    id        integer PRIMARY KEY,
    doctor    text    NOT NULL,
    starts_at timestamptz NOT NULL,
    status    text    NOT NULL DEFAULT 'open'
              CHECK (status IN ('open', 'booked'))
);

CREATE TABLE IF NOT EXISTS bookings (
    id              bigserial PRIMARY KEY,
    slot_id         integer NOT NULL REFERENCES slots(id),
    patient         text    NOT NULL,
    status          text    NOT NULL DEFAULT 'confirmed'
                    CHECK (status IN ('confirmed', 'cancelled')),
    idempotency_key text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- THE GUARANTEE. Even with no lock and no code, the database refuses a second
-- live booking on the same slot with SQLSTATE 23505 (duplicate key).
CREATE UNIQUE INDEX IF NOT EXISTS ux_bookings_active_slot
    ON bookings (slot_id)
    WHERE status = 'confirmed';

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key             text PRIMARY KEY,
    endpoint        text NOT NULL,
    response_status integer NOT NULL,
    response_body   text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS booking_events (
    id         bigserial PRIMARY KEY,
    booking_id bigint NOT NULL REFERENCES bookings(id),
    kind       text   NOT NULL CHECK (kind IN ('booked', 'moved')),
    from_slot  integer,
    to_slot    integer NOT NULL,
    at         timestamptz NOT NULL DEFAULT now()
);

-- ============================================================
-- The two statements that carry the whole lesson
-- ============================================================

-- (a) BOOKING, inside ONE transaction per request.
--     FOR UPDATE is the lock: a second request waits on this line instead of
--     reading a stale 'open' and then trying to book it too.
--
--   BEGIN;
--     SELECT id, status FROM slots WHERE id = $1 FOR UPDATE;   -- waits here
--     -- ... if status = 'booked' -> ROLLBACK, answer 409
--     INSERT INTO bookings (slot_id, patient, idempotency_key)
--          VALUES ($1, $2, $3)
--          RETURNING id;
--     UPDATE slots SET status = 'booked' WHERE id = $1;
--     INSERT INTO idempotency_keys (key, endpoint, response_status, response_body)
--          VALUES ($3, 'POST /slots/' || $1 || '/book', 201, $4);
--   COMMIT;

-- (b) MOVE (reschedule), also one transaction. Note there is NO idempotency key:
--     the second identical call is a no-op because the booking is already on the
--     target slot, so there is nothing to move and no second row to create.
--
--   BEGIN;
--     SELECT id, slot_id FROM bookings WHERE id = $1 FOR UPDATE;
--     -- if slot_id = $2 -> COMMIT (nothing to do), answer 200 "already there"
--     SELECT id, status FROM slots WHERE id = $2 FOR UPDATE;
--     UPDATE bookings SET slot_id = $2, updated_at = now() WHERE id = $1;
--     UPDATE slots SET status = 'open'   WHERE id = $old;
--     UPDATE slots SET status = 'booked' WHERE id = $2;
--   COMMIT;
