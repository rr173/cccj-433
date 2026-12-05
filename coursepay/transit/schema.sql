PRAGMA foreign_keys = ON;

-- One bus run on one service day: an ordered list of school stops with
-- arrival/departure times and a fixed number of seats.
CREATE TABLE IF NOT EXISTS routes (
    id         TEXT PRIMARY KEY,
    date       TEXT NOT NULL,          -- service day YYYY-MM-DD
    seats      INTEGER NOT NULL CHECK (seats > 0),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS route_stops (
    route_id  TEXT NOT NULL REFERENCES routes(id),
    seq       INTEGER NOT NULL,
    school    TEXT NOT NULL,
    arrive_ts TEXT NOT NULL,
    depart_ts TEXT NOT NULL,
    PRIMARY KEY (route_id, seq)
);

-- One ride booking: occupies `seats` seats on every segment between the
-- boarding stop (from_seq) and the alighting stop (to_seq).  A booking belongs
-- either to a passenger (grp IS NULL, ordinary booking) or to an atomic group
-- created by the county education office (grp = group id).
CREATE TABLE IF NOT EXISTS bookings (
    id           TEXT PRIMARY KEY,     -- BK-0001
    grp          TEXT,                 -- group id; NULL = ordinary booking
    route_id     TEXT NOT NULL REFERENCES routes(id),
    from_seq     INTEGER NOT NULL,
    to_seq       INTEGER NOT NULL,
    seats        INTEGER NOT NULL CHECK (seats > 0),
    passenger    TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL,        -- booked | cancelled
    created_at   TEXT NOT NULL,
    cancelled_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_bookings_route ON bookings(route_id, status);
CREATE INDEX IF NOT EXISTS idx_bookings_grp ON bookings(grp, status);

-- Caller idempotency log for every mutation.  Repeating an op_id with the same
-- request returns the stored result; a changed body is rejected.  Only
-- successful operations are logged: a refused operation rolls its row back so
-- the same op_id may be retried when capacity allows.
CREATE TABLE IF NOT EXISTS op_log (
    op_id        TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    status       INTEGER NOT NULL,
    result       TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
