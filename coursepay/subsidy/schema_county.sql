-- County reconciler ledger (single database for the county finance office).
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS projects (
    project_id    TEXT PRIMARY KEY,
    total_cents   INTEGER NOT NULL,
    package_hash  TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- Reimbursement registry frozen at project opening.  A slip may appear in at
-- most one project (enforced by CountyService.open_project).
CREATE TABLE IF NOT EXISTS project_slips (
    project_id    TEXT NOT NULL,
    slip_id       TEXT NOT NULL,
    payer_school  TEXT NOT NULL,
    cap_cents     INTEGER NOT NULL,
    used_cents    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project_id, slip_id)
);

-- All vouchers the county knows about.
-- status: pending | verified | rejected
-- appropriation vouchers are born verified when issued; school vouchers are
-- pending until their predecessors and balances can be proven.
CREATE TABLE IF NOT EXISTS vouchers (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    project_id    TEXT NOT NULL,
    amount_cents  INTEGER NOT NULL,
    payer         TEXT,
    payee         TEXT,
    predecessor   TEXT,
    slip_id       TEXT,
    hash          TEXT NOT NULL,
    payload       TEXT NOT NULL,
    issued_at     TEXT NOT NULL,
    received_at   TEXT NOT NULL,
    status        TEXT NOT NULL,
    reject_reason TEXT NOT NULL DEFAULT ''
);

-- Rejected reuse attempts: same voucher identity, conflicting content.  The
-- original accepted row stays untouched and is never replaced.
CREATE TABLE IF NOT EXISTS voucher_conflicts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id     TEXT NOT NULL,
    received_hash  TEXT NOT NULL,
    accepted_hash  TEXT NOT NULL,
    detail         TEXT NOT NULL,
    received_at    TEXT NOT NULL
);

-- Verified fund lots per school.  Appropriations create a confirmed lot at
-- the payee.  A verified transfer creates an *unconfirmed* lot at the
-- receiving school: the money is already deducted from the sender but is
-- still in transit until the receiver books the inbound voucher and hands
-- that receipt to the county.  Pending vouchers never touch this table.
CREATE TABLE IF NOT EXISTS lots (
    lot_id        TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL,
    school        TEXT NOT NULL,
    source_voucher TEXT NOT NULL,
    amount_cents  INTEGER NOT NULL,
    used_cents    INTEGER NOT NULL DEFAULT 0,
    confirmed     INTEGER NOT NULL DEFAULT 1
);

-- Receiver-side booking receipts for transfer vouchers.  The transfer itself
-- is one handover event (sender -> receiver); this row records that the
-- designated payee actually booked it on its own ledger.
CREATE TABLE IF NOT EXISTS voucher_receipts (
    voucher_id    TEXT PRIMARY KEY,
    receiver      TEXT NOT NULL,
    received_at   TEXT NOT NULL
);

-- How each verified outbound voucher split its amount across lots.
CREATE TABLE IF NOT EXISTS voucher_uses (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id    TEXT NOT NULL,
    lot_id        TEXT NOT NULL,
    amount_cents  INTEGER NOT NULL,
    UNIQUE (voucher_id, lot_id)
);

-- Idempotency for county-initiated operations (project opening, appropriations).
CREATE TABLE IF NOT EXISTS op_log (
    op_id         TEXT PRIMARY KEY,
    request_hash  TEXT NOT NULL,
    result        TEXT NOT NULL,
    voucher_id    TEXT,
    created_at    TEXT NOT NULL
);
