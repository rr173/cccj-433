"""Test fixture helpers: build a database through the Service and HTTP-free API."""

from __future__ import annotations

import os
import tempfile

from coursepay.db import Database
from coursepay.service import Service


def fresh(path=None):
    path = path or os.path.join(tempfile.mkdtemp(), "coursepay.db")
    return Service(Database(path))


def add_school(svc, sid, name=None):
    with svc.db.write() as c:
        c.execute("INSERT INTO schools (id,name) VALUES (?,?)", (sid, name or sid))


def add_teacher(svc, tid, home, name=None):
    with svc.db.write() as c:
        c.execute("INSERT INTO teachers (id,name,home_school) VALUES (?,?,?)",
                  (tid, name or tid, home))


def add_lesson(svc, lid, school, teacher, start, end):
    with svc.db.write() as c:
        c.execute("INSERT INTO lessons (id,school,teacher,start_ts,end_ts) VALUES (?,?,?,?,?)",
                  (lid, school, teacher, start, end))


def add_loan(svc, lid, teacher, frm, to, start, end, created="2026-11-01T00:00:00Z"):
    with svc.db.write() as c:
        c.execute("INSERT INTO loans (id,teacher,from_school,to_school,period_start,"
                  "period_end,created_at) VALUES (?,?,?,?,?,?,?)",
                  (lid, teacher, frm, to, start, end, created))


def add_re_loan(svc, rid, loan_id, to, start, end, created="2026-11-01T00:00:00Z"):
    with svc.db.write() as c:
        c.execute("INSERT INTO re_loans (id,loan_id,to_school,granted_from,granted_to,"
                  "created_at) VALUES (?,?,?,?,?,?)",
                  (rid, loan_id, to, start, end, created))


def approve(svc, subject, subject_id, school):
    with svc.db.write() as c:
        c.execute("INSERT OR IGNORE INTO approvals (subject,subject_id,school,created_at) "
                  "VALUES (?,?,?,?)", (subject, subject_id, school, "2026-11-02T00:00:00Z"))


def add_recall(svc, rid, target_type, target_id, start, end, requested_by,
               created="2026-11-03T00:00:00Z"):
    with svc.db.write() as c:
        c.execute("INSERT INTO recalls (id,target_type,target_id,start_ts,end_ts,"
                  "requested_by,created_at) VALUES (?,?,?,?,?,?,?)",
                  (rid, target_type, target_id, start, end, requested_by, created))


def add_session(svc, sid, school, teacher, start, end, recorded_by,
                created="2026-12-01T03:00:00Z"):
    with svc.db.write() as c:
        c.execute("INSERT INTO sessions (id,school,teacher,start_ts,end_ts,recorded_by,"
                  "created_at) VALUES (?,?,?,?,?,?,?)",
                  (sid, school, teacher, start, end, recorded_by, created))


def add_handoff(svc, hid, session_id, boundary, teacher,
                created="2026-12-01T03:10:00Z"):
    with svc.db.write() as c:
        c.execute("INSERT INTO handoffs (id,session_id,boundary_ts,teacher,created_at) "
                  "VALUES (?,?,?,?,?)", (hid, session_id, boundary, teacher, created))


def add_substitution(svc, sid, session_id, start, end, teacher,
                     created="2026-12-01T03:20:00Z"):
    with svc.db.write() as c:
        c.execute("INSERT INTO substitutions (id,session_id,start_ts,end_ts,teacher,reason,"
                  "created_at) VALUES (?,?,?,?,?,?,?)",
                  (sid, session_id, start, end, teacher, "", created))


def add_price(svc, school, start, end, rate):
    with svc.db.write() as c:
        c.execute("INSERT INTO price_tables (school,valid_from,valid_to,cents_per_minute) "
                  "VALUES (?,?,?,?)", (school, start, end, rate))


def setup_three_schools(svc):
    for sid in ("A", "B", "C"):
        add_school(svc, sid)
    add_teacher(svc, "T1", "A", "Teacher One")
    add_teacher(svc, "T2", "A", "Teacher Two")
    add_teacher(svc, "T3", "C", "Teacher Three")
    add_lesson(svc, "L1", "A", "T1", "2026-12-01T01:00", "2026-12-01T02:00")


def add_basic_prices(svc):
    add_price(svc, "A", "2026-01-01T00:00", "2027-01-01T00:00", 100)
    add_price(svc, "B", "2026-01-01T00:00", "2027-01-01T00:00", 120)
    add_price(svc, "C", "2026-01-01T00:00", "2027-01-01T00:00", 90)
