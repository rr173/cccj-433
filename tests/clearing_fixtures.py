"""Fixtures for the clearing (remittance + multi-school offset) tests."""

from __future__ import annotations


def add_schools(svc, ids):
    with svc.db.write() as c:
        for sid in ids:
            c.execute("INSERT OR IGNORE INTO schools (id,name) VALUES (?,?)", (sid, sid))


def closed_slip(svc, slip_id, payee, payer, amount, kind="statement", parent=None):
    """Insert a closed, frozen debt slip directly into the ledger.

    Positive amount: payer school owes payee school.  Negative amount (only
    valid on an adjustment): the payee school repays the payer the absolute
    value, i.e. the cash direction is reversed.
    """
    add_schools(svc, (payee, payer))
    with svc.db.write() as c:
        c.execute(
            "INSERT INTO slips (id,kind,parent_id,payee_school,payer_school,window_start,"
            "window_end,status,created_at,confirmed_at,closed_at,total_cents) "
            "VALUES (?,?,?,?,?,?,?,'closed','t','t','t',?)",
            (slip_id, kind, parent, payee, payer,
             "2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z", amount),
        )
    return slip_id


def cycle_world(svc, amounts=(1000, 1000, 1000)):
    """Three closed debts forming a payable cycle A<-B<-C<-A.

    ST-1 B->A (payee A), ST-2 C->B (payee B), ST-3 A->C (payee C).  The whole
    cycle can be offset without any remittance.
    """
    a, b, c = amounts
    closed_slip(svc, "ST-0001", "A", "B", a)
    closed_slip(svc, "ST-0002", "B", "C", b)
    closed_slip(svc, "ST-0003", "C", "A", c)
    return ["ST-0001", "ST-0002", "ST-0003"]
