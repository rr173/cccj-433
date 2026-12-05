-- School finance workstation ledger.  One physical file per (project, school);
-- the project_* rows are therefore a single imported project registry.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS project_meta (
    project_id    TEXT PRIMARY KEY,
    total_cents   INTEGER NOT NULL,
    package_hash  TEXT NOT NULL,
    imported_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eligible_slips (
    slip_id       TEXT PRIMARY KEY,
    payer_school  TEXT NOT NULL,
    cap_cents     INTEGER NOT NULL,
    used_cents    INTEGER NOT NULL DEFAULT 0
);

-- Every voucher this ledger has ever booked, inbound or outbound.
-- kind: appropriation | transfer | return | reimbursement
-- direction: in | out
CREATE TABLE IF NOT EXISTS vouchers (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    direction     TEXT NOT NULL,
    project_id    TEXT NOT NULL,
    amount_cents  INTEGER NOT NULL,
    payer         TEXT,
    payee         TEXT,
    predecessor   TEXT,
    slip_id       TEXT,
    hash          TEXT NOT NULL,
    payload       TEXT NOT NULL,
    issued_at     TEXT NOT NULL,
    booked_at     TEXT NOT NULL
);

-- Fund lots: one per appropriation (at the payee school) and one per
-- accepted inbound transfer, named after the inbound voucher that created it.
CREATE TABLE IF NOT EXISTS lots (
    lot_id        TEXT PRIMARY KEY,
    source_voucher TEXT NOT NULL,
    amount_cents  INTEGER NOT NULL,
    used_cents    INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL
);

-- Which outbound lot each spent/transferred/returned voucher draws on.
CREATE TABLE IF NOT EXISTS voucher_uses (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id    TEXT NOT NULL,
    lot_id        TEXT NOT NULL,
    amount_cents  INTEGER NOT NULL,
    UNIQUE (voucher_id, lot_id)
);

-- Caller idempotency keys for operations initiated on this node.
CREATE TABLE IF NOT EXISTS op_log (
    op_id         TEXT PRIMARY KEY,
    request_hash  TEXT NOT NULL,
    result        TEXT NOT NULL,
    voucher_id    TEXT,
    created_at    TEXT NOT NULL
);
