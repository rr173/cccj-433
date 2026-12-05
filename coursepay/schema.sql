PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schools (
    id   TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS teachers (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    home_school TEXT NOT NULL REFERENCES schools(id)
);

-- A teacher's agreed timetable slot at a school.  Teaching one's own school
-- slot never creates cross-school pay.
CREATE TABLE IF NOT EXISTS lessons (
    id       TEXT PRIMARY KEY,
    school   TEXT NOT NULL REFERENCES schools(id),
    teacher  TEXT NOT NULL REFERENCES teachers(id),
    start_ts TEXT NOT NULL,
    end_ts   TEXT NOT NULL
);

-- School A gives teacher T's agreed slot to school B.
CREATE TABLE IF NOT EXISTS loans (
    id           TEXT PRIMARY KEY,
    teacher      TEXT NOT NULL REFERENCES teachers(id),
    from_school  TEXT NOT NULL REFERENCES schools(id),
    to_school    TEXT NOT NULL REFERENCES schools(id),
    period_start TEXT NOT NULL,
    period_end   TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

-- Part of A's slot that B did not use, granted onward to C with A's consent.
CREATE TABLE IF NOT EXISTS re_loans (
    id           TEXT PRIMARY KEY,
    loan_id      TEXT NOT NULL REFERENCES loans(id),
    to_school    TEXT NOT NULL REFERENCES schools(id),
    granted_from TEXT NOT NULL,
    granted_to   TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

-- Consent records.  subject: re_loan | recall
CREATE TABLE IF NOT EXISTS approvals (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    subject    TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    school     TEXT NOT NULL REFERENCES schools(id),
    created_at TEXT NOT NULL,
    UNIQUE (subject, subject_id, school)
);

CREATE TABLE IF NOT EXISTS recalls (
    id           TEXT PRIMARY KEY,
    target_type  TEXT NOT NULL,          -- loan | re_loan
    target_id    TEXT NOT NULL,
    start_ts     TEXT NOT NULL,
    end_ts       TEXT NOT NULL,
    requested_by TEXT NOT NULL REFERENCES schools(id),
    created_at   TEXT NOT NULL
);

-- A recorded classroom event (supplementary entry / confirmation).
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    school      TEXT NOT NULL REFERENCES schools(id),
    teacher     TEXT NOT NULL REFERENCES teachers(id),
    start_ts    TEXT NOT NULL,
    end_ts      TEXT NOT NULL,
    recorded_by TEXT NOT NULL REFERENCES schools(id),
    created_at  TEXT NOT NULL
);

-- Relay points: the teacher who takes over at boundary_ts of a session.
CREATE TABLE IF NOT EXISTS handoffs (
    id          TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL REFERENCES sessions(id),
    boundary_ts TEXT NOT NULL,
    teacher     TEXT NOT NULL REFERENCES teachers(id),
    created_at  TEXT NOT NULL
);

-- A substitute taking over mid-class.
CREATE TABLE IF NOT EXISTS substitutions (
    id         TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    start_ts   TEXT NOT NULL,
    end_ts     TEXT NOT NULL,
    teacher    TEXT NOT NULL REFERENCES teachers(id),
    reason     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS corrections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    target_type TEXT NOT NULL,           -- session | handoff | substitution
    target_id   TEXT NOT NULL,
    field       TEXT NOT NULL,
    old_value   TEXT NOT NULL,
    new_value   TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS price_tables (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    school           TEXT NOT NULL REFERENCES schools(id),
    valid_from       TEXT NOT NULL,
    valid_to         TEXT NOT NULL,
    cents_per_minute INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS slips (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,          -- statement | adjustment
    parent_id    TEXT REFERENCES slips(id),
    payee_school TEXT NOT NULL REFERENCES schools(id),
    payer_school TEXT NOT NULL REFERENCES schools(id),
    window_start TEXT NOT NULL,
    window_end   TEXT NOT NULL,
    status       TEXT NOT NULL,          -- pending | confirmed | closed
    created_at   TEXT NOT NULL,
    confirmed_at TEXT,
    closed_at    TEXT,
    total_cents  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS slip_confirmations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    slip_id    TEXT NOT NULL REFERENCES slips(id),
    school     TEXT NOT NULL REFERENCES schools(id),
    created_at TEXT NOT NULL,
    UNIQUE (slip_id, school)
);

CREATE TABLE IF NOT EXISTS slip_lines (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    slip_id         TEXT NOT NULL REFERENCES slips(id),
    fact_key        TEXT NOT NULL,
    teacher         TEXT NOT NULL,
    session_id      TEXT NOT NULL,
    origin_school   TEXT NOT NULL,
    payer_school    TEXT NOT NULL,
    start_ts        TEXT NOT NULL,
    end_ts          TEXT NOT NULL,
    minutes         INTEGER NOT NULL,
    cents_per_minute INTEGER NOT NULL,
    amount_cents    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS disputes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    school       TEXT NOT NULL REFERENCES schools(id),
    subject_type TEXT NOT NULL,
    subject_id   TEXT NOT NULL,
    code         TEXT NOT NULL,
    detail       TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

-- ===================================================================
-- Clearing: simulated remittances and multi-school offset (netting)
-- ===================================================================

-- A partial or full remittance registered by the finance office against one
-- closed debt slip.  The amount is held (in_flight) until a bank receipt gives
-- the single final result: success reduces the slip balance, failure releases
-- the hold.  Amounts are positive integer cents.
CREATE TABLE IF NOT EXISTS remittances (
    id           TEXT PRIMARY KEY,
    slip_id      TEXT NOT NULL REFERENCES slips(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    status       TEXT NOT NULL,          -- in_flight | succeeded | failed
    created_at   TEXT NOT NULL
);

-- Bank receipts keyed by remittance id: the PRIMARY KEY enforces that one
-- remittance can ever carry a single final result.
CREATE TABLE IF NOT EXISTS remittance_receipts (
    remittance_id TEXT PRIMARY KEY REFERENCES remittances(id),
    result        TEXT NOT NULL CHECK (result IN ('succeeded','failed')),
    detail        TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);

-- A multilateral offset proposal.  It stays a draft while schools confirm;
-- posting books offset_entries atomically.  A rejected post leaves the plan
-- in draft so the finance office can open a fresh plan.
CREATE TABLE IF NOT EXISTS offset_plans (
    id          TEXT PRIMARY KEY,
    status      TEXT NOT NULL,           -- draft | posted
    total_cents INTEGER NOT NULL,
    detail_hash TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    posted_at   TEXT
);

-- One proposed per-slip offset.  Zero-amount lines are kept so the stored
-- detail matches the submitted, prioritised slip list exactly.
CREATE TABLE IF NOT EXISTS offset_lines (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id      TEXT NOT NULL REFERENCES offset_plans(id),
    slip_id      TEXT NOT NULL REFERENCES slips(id),
    position     INTEGER NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
    UNIQUE (plan_id, slip_id)
);

-- School consents against one fixed plan detail.
CREATE TABLE IF NOT EXISTS offset_confirmations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id    TEXT NOT NULL REFERENCES offset_plans(id),
    school     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (plan_id, school)
);

-- Booked offsets, immutable once posted.  Every cent offset lands here once.
CREATE TABLE IF NOT EXISTS offset_entries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id      TEXT NOT NULL REFERENCES offset_plans(id),
    slip_id      TEXT NOT NULL REFERENCES slips(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0)
);

CREATE INDEX IF NOT EXISTS idx_offset_entries_slip ON offset_entries(slip_id);

-- Caller idempotency log for every clearing write.  Repeating an op_id with
-- the same request returns the original result; a changed body is rejected.
CREATE TABLE IF NOT EXISTS op_log (
    op_id        TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    result       TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
