"""End-to-end tests for the cross-school supply-pay settlement service."""

from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fixtures as F
from coursepay.engine import Engine
from coursepay.service import Conflict, NotFound, SettlementError


class Base(unittest.TestCase):
    def setUp(self):
        self.svc = F.fresh()
        F.setup_three_schools(self.svc)
        F.add_basic_prices(self.svc)

    def facts(self):
        return self.svc.facts()

    def codes(self, report=None):
        report = report or self.facts()
        return {d["code"] for d in report["disputes"]}


class TestSources(Base):
    def test_direct_loan_pays_origin_school(self):
        F.add_loan(self.svc, "LN1", "T1", "A", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        F.add_session(self.svc, "S1", "B", "T1",
                      "2026-12-01T01:00", "2026-12-01T01:40", "B")
        rep = self.facts()
        self.assertEqual(len(rep["facts"]), 1)
        f = rep["facts"][0]
        self.assertEqual((f["payee_school"], f["event_school"]), ("A", "B"))
        self.assertEqual(f["minutes"], 40)
        self.assertEqual(f["cents_per_minute"], 120)  # event school B's table
        self.assertEqual(f["amount_cents"], 4800)
        self.assertEqual(rep["disputes"], [])

    def test_own_school_teaching_has_no_cross_school_pay(self):
        # T2 is home at A, teaching A's lesson: no loan, no pay.
        F.add_lesson(self.svc, "L2", "A", "T2",
                     "2026-12-01T05:00", "2026-12-01T06:00")
        F.add_session(self.svc, "S2", "A", "T2",
                      "2026-12-01T05:00", "2026-12-01T06:00", "A")
        rep = self.facts()
        own = [f for f in rep["facts"] if f["source_kind"] == "home"]
        self.assertEqual(len(own), 1)
        self.assertEqual(own[0]["amount_cents"], 0)
        self.assertEqual(rep["disputes"], [])
        self.assertEqual(self.svc.school_view("A")["settled"],
                         {"receivable_cents": 0, "payable_cents": 0})

    def test_session_with_no_source_is_blocked(self):
        F.add_session(self.svc, "X1", "B", "T1",
                      "2026-12-01T03:00", "2026-12-01T03:20", "B")
        rep = self.facts()
        self.assertEqual(rep["facts"], [])
        self.assertIn("NO_TIME_SOURCE", self.codes(rep))
        d = rep["disputes"][0]
        self.assertEqual(d["minutes"], 20)
        self.assertEqual(d["intervals"], ["2026-12-01T03:00/2026-12-01T03:20"])
        self.assertEqual(d["refs"], ["X1"])

    def test_loan_does_not_cover_outside_period(self):
        F.add_loan(self.svc, "LN1", "T1", "A", "B",
                   "2026-12-01T01:00", "2026-12-01T01:30")
        F.add_session(self.svc, "S1", "B", "T1",
                      "2026-12-01T01:00", "2026-12-01T02:00", "B")
        rep = self.facts()
        self.assertEqual([f["minutes"] for f in rep["facts"]], [30])
        self.assertIn("NO_TIME_SOURCE", self.codes(rep))
        blocked = [d for d in rep["disputes"] if d["code"] == "NO_TIME_SOURCE"][0]
        self.assertEqual(blocked["intervals"], ["2026-12-01T01:30/2026-12-01T02:00"])

    def test_competing_origins_are_ambiguous(self):
        F.add_loan(self.svc, "LNA", "T1", "A", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        F.add_loan(self.svc, "LNC", "T1", "C", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        F.add_session(self.svc, "S1", "B", "T1",
                      "2026-12-01T01:00", "2026-12-01T01:30", "B")
        rep = self.facts()
        self.assertEqual(rep["facts"], [])
        self.assertIn("AMBIGUOUS_SOURCE", self.codes(rep))


class TestReLoan(Base):
    def _re_loan_setup(self):
        F.add_loan(self.svc, "LN1", "T1", "A", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        F.add_re_loan(self.svc, "RL1", "LN1", "C",
                      "2026-12-01T01:30", "2026-12-01T02:00")
        F.add_session(self.svc, "S1", "B", "T1",
                      "2026-12-01T01:00", "2026-12-01T01:30", "B")
        F.add_session(self.svc, "S2", "C", "T1",
                      "2026-12-01T01:40", "2026-12-01T02:00", "C")

    def test_re_loan_requires_granting_consent(self):
        self._re_loan_setup()
        rep = self.facts()
        self.assertEqual([f["session_id"] for f in rep["facts"]], ["S1"])
        self.assertIn("RE_LOAN_NOT_APPROVED", self.codes(rep))
        F.approve(self.svc, "re_loan", "RL1", "A")
        rep = self.facts()
        self.assertEqual([f["session_id"] for f in rep["facts"]], ["S1", "S2"])
        c = [f for f in rep["facts"] if f["session_id"] == "S2"][0]
        self.assertEqual((c["payee_school"], c["event_school"]), ("A", "C"))
        self.assertEqual(c["amount_cents"], 20 * 90)  # C's price table

    def test_re_loan_cannot_use_minutes_b_used(self):
        self._re_loan_setup()
        F.approve(self.svc, "re_loan", "RL1", "A")
        # B stretches into 1:40-1:50, colliding with C's reserved tail
        F.add_session(self.svc, "S1b", "B", "T1",
                      "2026-12-01T01:30", "2026-12-01T01:50", "B")
        rep = self.facts()
        self.assertIn("RE_LOAN_OVERLAP", self.codes(rep))
        c_paid = [f for f in rep["facts"] if f["session_id"] == "S2"]
        self.assertEqual(sum(f["minutes"] for f in c_paid), 10)  # only 1:50-2:00

    def test_re_loan_outside_parent_period_is_blocked(self):
        F.add_loan(self.svc, "LN1", "T1", "A", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        # re-loan legally only inside the loan; grant outside via DB to simulate data
        with self.svc.db.write() as c:
            c.execute("INSERT INTO re_loans (id,loan_id,to_school,granted_from,granted_to,"
                      "created_at) VALUES ('RLX','LN1','C','2026-12-01T02:00',"
                      "'2026-12-01T03:00','2026-11-01T00:00:00Z')")
            c.execute("INSERT INTO approvals (subject,subject_id,school,created_at) VALUES "
                      "('re_loan','RLX','A','2026-11-02T00:00:00Z')")
        F.add_session(self.svc, "S3", "C", "T1",
                      "2026-12-01T02:00", "2026-12-01T02:20", "C")
        rep = self.facts()
        self.assertEqual(rep["facts"], [])
        self.assertIn("NO_TIME_SOURCE", self.codes(rep))


class TestRecalls(Base):
    def test_loan_recall_needs_giver_consent(self):
        F.add_loan(self.svc, "LN1", "T1", "A", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        F.add_session(self.svc, "S1", "B", "T1",
                      "2026-12-01T01:00", "2026-12-01T02:00", "B",
                      created="2026-12-01T03:00:00Z")
        F.add_recall(self.svc, "RC1", "loan", "LN1",
                     "2026-12-01T01:00", "2026-12-01T02:00", "B",
                     created="2026-11-01T00:00:00Z")
        # no approval yet: recall has no effect
        rep = self.facts()
        self.assertEqual([f["minutes"] for f in rep["facts"]], [60])
        self.assertNotIn("RECALLED", self.codes(rep))
        F.approve(self.svc, "recall", "RC1", "A")
        rep = self.facts()
        self.assertEqual(rep["facts"], [])
        self.assertIn("RECALLED", self.codes(rep))

    def test_recall_keeps_class_already_under_way(self):
        F.add_loan(self.svc, "LN1", "T1", "A", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        F.add_session(self.svc, "S1", "B", "T1",
                      "2026-12-01T01:00", "2026-12-01T02:00", "B",
                      created="2026-12-01T03:00:00Z")
        F.add_recall(self.svc, "RC1", "loan", "LN1",
                     "2026-12-01T01:00", "2026-12-01T02:00", "A",
                     created="2026-12-01T01:20:00Z")  # 01:20 UTC while class runs
        F.approve(self.svc, "recall", "RC1", "A")
        rep = self.facts()
        self.assertEqual([f["minutes"] for f in rep["facts"]], [20])  # 1:00-1:20
        d = [x for x in rep["disputes"] if x["code"] == "RECALLED"][0]
        self.assertEqual(d["intervals"], ["2026-12-01T01:20/2026-12-01T02:00"])

    def test_re_loan_tail_recall_needs_both_and_reports_tail(self):
        F.add_loan(self.svc, "LN1", "T1", "A", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        F.add_re_loan(self.svc, "RL1", "LN1", "C",
                      "2026-12-01T01:20", "2026-12-01T02:00")
        F.approve(self.svc, "re_loan", "RL1", "A")
        F.add_session(self.svc, "SC", "C", "T1",
                      "2026-12-01T01:30", "2026-12-01T02:00", "C",
                      created="2026-12-01T03:10:00Z")
        F.add_recall(self.svc, "RC1", "re_loan", "RL1",
                     "2026-12-01T01:40", "2026-12-01T02:00", "C",
                     created="2026-11-30T00:00:00Z")
        F.approve(self.svc, "recall", "RC1", "A")
        # only A consents: not effective
        rep = self.facts()
        self.assertEqual([(f["minutes"]) for f in rep["facts"]], [30])
        F.approve(self.svc, "recall", "RC1", "C")
        rep = self.facts()
        self.assertEqual([(f["minutes"]) for f in rep["facts"]], [10])  # 1:30-1:40
        d = [x for x in rep["disputes"] if x["code"] == "RECALLED"][0]
        self.assertEqual(d["intervals"], ["2026-12-01T01:40/2026-12-01T02:00"])

    def test_recalled_tail_can_be_claimed_back_by_root(self):
        """A tail C reserved, recalled with A+C consent, is taught by A itself."""
        F.add_loan(self.svc, "LN1", "T1", "A", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        F.add_re_loan(self.svc, "RL1", "LN1", "C",
                      "2026-12-01T01:30", "2026-12-01T02:00")
        F.approve(self.svc, "re_loan", "RL1", "A")
        F.add_session(self.svc, "SC", "C", "T1",
                      "2026-12-01T01:30", "2026-12-01T02:00", "C",
                      created="2026-12-01T03:00:00Z")
        F.add_recall(self.svc, "RC1", "re_loan", "RL1",
                     "2026-12-01T01:50", "2026-12-01T02:00", "C",
                     created="2026-11-30T00:00:00Z")
        F.approve(self.svc, "recall", "RC1", "A")
        F.approve(self.svc, "recall", "RC1", "C")
        F.add_session(self.svc, "SA", "A", "T1",
                      "2026-12-01T01:50", "2026-12-01T02:00", "A",
                      created="2026-12-01T04:00:00Z")
        rep = self.facts()
        # A's own reclamation is home teaching: no cross-school pay for it,
        # and C is only paid for 1:30-1:50.
        paid = [(f["event_school"], f["minutes"], f["amount_cents"])
                for f in rep["facts"] if f["amount_cents"] > 0]
        own = [(f["event_school"], f["minutes"]) for f in rep["facts"]
               if f["source_kind"] == "home"]
        self.assertEqual(paid, [("C", 20, 1800)])
        self.assertEqual(own, [("A", 10)])
        self.assertIn("RECALLED", self.codes(rep))


class TestOccupancyAndSubstitution(Base):
    def test_double_booking_keeps_earliest(self):
        F.add_loan(self.svc, "LB", "T1", "A", "B",
                   "2026-12-01T07:00", "2026-12-01T08:00")
        F.add_loan(self.svc, "LC", "T1", "A", "C",
                   "2026-12-01T07:00", "2026-12-01T08:00")
        F.add_session(self.svc, "D1", "B", "T1",
                      "2026-12-01T07:00", "2026-12-01T07:30", "B",
                      created="2026-12-01T03:00:00Z")
        F.add_session(self.svc, "D2", "C", "T1",
                      "2026-12-01T07:20", "2026-12-01T07:50", "C",
                      created="2026-12-01T03:05:00Z")
        rep = self.facts()
        got = [(f["session_id"], f["start"][11:], f["end"][11:]) for f in rep["facts"]]
        self.assertIn(("D1", "07:00", "07:30"), [(a, b, c) for a, b, c in got])
        self.assertIn(("D2", "07:30", "07:50"), [(a, b, c) for a, b, c in got])
        self.assertIn("DOUBLE_BOOKING", self.codes(rep))
        d = [x for x in rep["disputes"] if x["code"] == "DOUBLE_BOOKING"][0]
        self.assertEqual(d["intervals"], ["2026-12-01T07:20/2026-12-01T07:30"])
        self.assertEqual(d["minutes"], 10)

    def test_handoff_relay_pays_each_source(self):
        F.add_loan(self.svc, "L1", "T1", "A", "B",
                   "2026-12-01T05:00", "2026-12-01T06:00")
        F.add_loan(self.svc, "L2", "T2", "A", "B",
                   "2026-12-01T05:00", "2026-12-01T06:00")
        F.add_session(self.svc, "SH", "B", "T1",
                      "2026-12-01T05:00", "2026-12-01T06:00", "B")
        F.add_handoff(self.svc, "H1", "SH", "2026-12-01T05:30", "T2")
        rep = self.facts()
        self.assertEqual([(f["teacher"], f["start"][11:], f["minutes"])
                          for f in rep["facts"]],
                         [("T1", "05:00", 30), ("T2", "05:30", 30)])

    def test_substitute_uses_own_chain(self):
        F.add_loan(self.svc, "LN1", "T1", "A", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        F.add_loan(self.svc, "LN3", "T3", "C", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        F.add_session(self.svc, "S1", "B", "T1",
                      "2026-12-01T01:00", "2026-12-01T02:00", "B")
        F.add_substitution(self.svc, "SB", "S1",
                           "2026-12-01T01:30", "2026-12-01T02:00", "T3")
        rep = self.facts()
        self.assertEqual([(f["teacher"], f["payee_school"], f["minutes"])
                          for f in rep["facts"]],
                         [("T1", "A", 30), ("T3", "C", 30)])

    def test_substitute_without_own_source_is_blocked(self):
        F.add_loan(self.svc, "LN1", "T1", "A", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        F.add_session(self.svc, "S1", "B", "T1",
                      "2026-12-01T01:00", "2026-12-01T02:00", "B")
        F.add_substitution(self.svc, "SB", "S1",
                           "2026-12-01T01:30", "2026-12-01T02:00", "T3")
        rep = self.facts()
        self.assertEqual([(f["teacher"], f["minutes"]) for f in rep["facts"]],
                         [("T1", 30)])
        self.assertIn("NO_TIME_SOURCE", self.codes(rep))


class TestPricing(Base):
    def test_price_split_at_table_change(self):
        F.add_school(self.svc, "D")
        F.add_teacher(self.svc, "T9", "A")
        F.add_loan(self.svc, "P1", "T9", "A", "D",
                   "2026-12-01T04:00", "2026-12-01T05:00")
        F.add_session(self.svc, "PD", "D", "T9",
                      "2026-12-01T04:00", "2026-12-01T04:30", "D")
        F.add_price(self.svc, "D", "2026-01-01T00:00", "2026-12-01T04:15", 100)
        F.add_price(self.svc, "D", "2026-12-01T04:15", "2027-01-01T00:00", 200)
        rep = self.facts()
        segs = [(f["start"][11:], f["end"][11:], f["cents_per_minute"],
                 f["amount_cents"]) for f in rep["facts"]]
        self.assertEqual(segs, [("04:00", "04:15", 100, 1500),
                                ("04:15", "04:30", 200, 3000)])

    def test_missing_price_is_a_dispute(self):
        F.add_school(self.svc, "D")
        F.add_teacher(self.svc, "T9", "A")
        F.add_loan(self.svc, "P1", "T9", "A", "D",
                   "2026-12-01T04:00", "2026-12-01T05:00")
        F.add_session(self.svc, "PD", "D", "T9",
                      "2026-12-01T04:00", "2026-12-01T04:30", "D")
        rep = self.facts()
        self.assertEqual(rep["facts"], [])
        self.assertIn("NO_PRICE_TABLE", self.codes(rep))


class TestCorrections(Base):
    def test_boundary_correction_moves_split(self):
        F.add_loan(self.svc, "L1", "T1", "A", "B",
                   "2026-12-01T05:00", "2026-12-01T06:00")
        F.add_session(self.svc, "SH", "B", "T1",
                      "2026-12-01T05:00", "2026-12-01T05:40", "B")
        F.add_handoff(self.svc, "H1", "SH", "2026-12-01T05:30", "T1")
        # same teacher on both sides of the relay: one continuous payable line
        before = [(f["start"][11:], f["end"][11:]) for f in self.facts()["facts"]]
        self.assertEqual(before, [("05:00", "05:40")])
        with self.svc.db.write() as c:
            c.execute("INSERT INTO corrections (target_type,target_id,field,old_value,"
                      "new_value,created_at) VALUES ('handoff','H1','boundary_ts',"
                      "'2026-12-01T05:30','2026-12-01T05:10','2026-12-01T06:00:00Z')")
        # same teacher either side, so merge into one pay line
        rep = self.facts()
        self.assertEqual([(f["start"][11:], f["end"][11:]) for f in rep["facts"]],
                         [("05:00", "05:40")])

    def test_session_location_correction(self):
        F.add_loan(self.svc, "L1", "T1", "A", "B",
                   "2026-12-01T05:00", "2026-12-01T06:00")
        F.add_loan(self.svc, "L2", "T1", "A", "C",
                   "2026-12-01T05:00", "2026-12-01T06:00")
        F.add_session(self.svc, "S1", "B", "T1",
                      "2026-12-01T05:00", "2026-12-01T05:30", "B")
        before = self.facts()["facts"][0]
        self.assertEqual(before["event_school"], "B")
        with self.svc.db.write() as c:
            c.execute("INSERT INTO corrections (target_type,target_id,field,old_value,"
                      "new_value,created_at) VALUES ('session','S1','school','B','C',"
                      "'2026-12-01T06:00:00Z')")
        after = self.facts()["facts"][0]
        self.assertEqual(after["event_school"], "C")
        self.assertEqual(after["cents_per_minute"], 90)


class TestSettlement(Base):
    def _statement(self):
        return self.svc.create_statement({
            "payee_school": "A", "payer_school": "B",
            "start": "2026-12-01T00:00", "end": "2026-12-02T00:00",
        })

    def _close(self, sid):
        self.svc.confirm(sid, {"school": "A"})
        self.svc.confirm(sid, {"school": "B"})
        return self.svc.close(sid)

    def _setup_loan(self):
        F.add_loan(self.svc, "LN1", "T1", "A", "B",
                   "2026-12-01T01:00", "2026-12-01T02:00")
        F.add_session(self.svc, "S1", "B", "T1",
                      "2026-12-01T01:00", "2026-12-01T01:40", "B",
                      created="2026-12-01T03:00:00Z")

    def test_two_school_confirmation_then_close(self):
        self._setup_loan()
        st = self._statement()
        self.assertEqual(st["status"], "pending")
        self.assertEqual(st["total_cents"], 4800)
        st = self.svc.confirm(st["slip_id"], {"school": "A"})
        self.assertEqual(st["confirmed_by"], ["A"])
        self.assertEqual(st["status"], "pending")
        st = self.svc.confirm(st["slip_id"], {"school": "B"})
        self.assertEqual(st["status"], "confirmed")
        st = self.svc.close(st["slip_id"])
        self.assertEqual(st["status"], "closed")
        with self.assertRaises(Conflict):
            self.svc.close(st["slip_id"])

    def test_only_pair_may_confirm(self):
        self._setup_loan()
        st = self._statement()
        with self.assertRaises(Conflict):
            self.svc.confirm(st["slip_id"], {"school": "C"})

    def test_open_statement_tracks_supplementary_entry(self):
        self._setup_loan()
        st = self._statement()
        F.add_session(self.svc, "S2", "B", "T1",
                      "2026-12-01T01:40", "2026-12-01T02:00", "B",
                      created="2026-12-01T04:00:00Z")
        st = self.svc.refresh(st["slip_id"])
        self.assertEqual(st["total_cents"], 7200)
        self.assertEqual(len(st["lines"]), 2)

    def test_closed_slip_immutable_and_adjustment_carries_delta(self):
        self._setup_loan()
        st = self._statement()
        closed = self._close(st["slip_id"])
        self.assertEqual(closed["total_cents"], 4800)
        with self.assertRaises(Conflict):
            self.svc.refresh(st["slip_id"])
        with self.assertRaises(Conflict):
            self.svc.confirm(st["slip_id"], {"school": "A"})
        # supplementary entry after close: only the new 20 minutes are billed
        F.add_session(self.svc, "S2", "B", "T1",
                      "2026-12-01T01:40", "2026-12-01T02:00", "B",
                      created="2026-12-01T04:00:00Z")
        adj = self.svc.create_adjustment(st["slip_id"])
        self.assertEqual(adj["parent_id"], st["slip_id"])
        self.assertEqual(adj["total_cents"], 2400)
        self.assertEqual([l["minutes"] for l in adj["lines"]], [20])

    def test_adjustment_confirm_and_close(self):
        self._setup_loan()
        st = self._statement()
        self._close(st["slip_id"])
        F.add_session(self.svc, "S2", "B", "T1",
                      "2026-12-01T01:40", "2026-12-01T02:00", "B",
                      created="2026-12-01T04:00:00Z")
        adj = self.svc.create_adjustment(st["slip_id"])
        with self.assertRaises(Conflict):
            self.svc.close(adj["slip_id"])  # needs confirmation
        self.svc.confirm(adj["slip_id"], {"school": "A"})
        adj = self.svc.confirm(adj["slip_id"], {"school": "B"})
        adj = self.svc.close(adj["slip_id"])
        self.assertEqual(adj["status"], "closed")
        self.assertEqual(adj["total_cents"], 2400)

    def test_correction_reduces_then_revert_restores_once(self):
        self._setup_loan()
        F.add_session(self.svc, "S1b", "B", "T1",
                      "2026-12-01T01:00", "2026-12-01T02:00", "B",
                      created="2026-12-01T03:00:00Z")
        # remove the shorter overlapping claim so only the 60-min one exists
        with self.svc.db.write() as c:
            c.execute("DELETE FROM sessions WHERE id='S1'")
        st = self._statement()
        self.assertEqual(self._close(st["slip_id"])["total_cents"], 7200)
        # shorten to 1:00-1:30
        with self.svc.db.write() as c:
            c.execute("INSERT INTO corrections (target_type,target_id,field,old_value,"
                      "new_value,created_at) VALUES ('session','S1b','end_ts',"
                      "'2026-12-01T02:00','2026-12-01T01:30','2026-12-01T06:00:00Z')")
        a1 = self.svc.create_adjustment(st["slip_id"])
        self.assertEqual(a1["total_cents"], -3600)
        self._close(a1["slip_id"])
        # revert
        with self.svc.db.write() as c:
            c.execute("INSERT INTO corrections (target_type,target_id,field,old_value,"
                      "new_value,created_at) VALUES ('session','S1b','end_ts',"
                      "'2026-12-01T01:30','2026-12-01T02:00','2026-12-01T07:00:00Z')")
        a2 = self.svc.create_adjustment(a1["slip_id"])
        self.assertEqual(a2["parent_id"], a1["slip_id"])
        self.assertEqual(a2["total_cents"], 3600)
        self._close(a2["slip_id"])
        # net across the chain is the original amount, paid exactly once
        slips = self.svc.list_slips(payee="A", payer="B")
        net = sum(s["total_cents"] for s in slips)
        self.assertEqual(net, 7200)

    def test_no_duplicate_open_statement(self):
        self._setup_loan()
        st = self._statement()
        with self.assertRaises(Conflict):
            self._statement()

    def test_only_one_open_adjustment_per_parent(self):
        self._setup_loan()
        st = self._statement()
        self._close(st["slip_id"])
        a1 = self.svc.create_adjustment(st["slip_id"])
        with self.assertRaises(Conflict):
            self.svc.create_adjustment(st["slip_id"])

    def test_unknown_slip_and_school(self):
        with self.assertRaises(NotFound):
            self.svc.get_slip("NOPE")
        with self.assertRaises(NotFound):
            self.svc.school_view("ZZ")

    def test_return_cross_school_payable_to_payer(self):
        self._setup_loan()
        view_b = self.svc.school_view("B")
        self.assertEqual(view_b["settled"]["payable_cents"], 4800)
        self.assertEqual(view_b["settled"]["receivable_cents"], 0)
        view_a = self.svc.school_view("A")
        self.assertEqual(view_a["settled"]["receivable_cents"], 4800)

    def test_disputes_are_per_school(self):
        F.add_session(self.svc, "X1", "B", "T1",
                      "2026-12-01T03:00", "2026-12-01T03:20", "B")
        self.assertIn("NO_TIME_SOURCE", {d["code"] for d in self.svc.school_view("B")["disputes"]})
        self.assertEqual(self.svc.school_view("C")["disputes"], [])


if __name__ == "__main__":
    unittest.main()
