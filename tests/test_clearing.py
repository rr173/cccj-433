"""Remittance and multi-school offset (netting) tests.

Covers the rules in coursepay/clearing.py:
* every closed non-zero statement or adjustment is one independent debt, with
  the cash direction reversed for a negative adjustment;
* remittances reserve their amount in flight until one final receipt;
* offset plans maximise the total offset and break ties by submitted priority;
* only payer/payee schools of actually-offset lines confirm;
* posting is atomic and refused when slips can no longer cover the detail;
* every write is idempotent on op_id and durable across a process restart.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import clearing_fixtures as CF
from coursepay.db import Database
from coursepay.service import Conflict, NotFound, SettlementError
from coursepay.clearing import ClearingConflict, ClearingService, solve_offsets
from coursepay.service import Service


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "coursepay.db")
        self.svc = Service(Database(self.path))
        self.clr = self.svc.clearing

    def reopen(self):
        """Simulate a process restart against the same file."""
        self.svc = Service(Database(self.path))
        self.clr = self.svc.clearing
        return self.clr


# =============================================================== remittances
class TestRemittances(Base):
    def test_inflight_reserves_then_success_reduces_balance(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 1000)
        rm = self.clr.register_remittance(
            {"op_id": "r1", "slip_id": "ST-0001", "amount_cents": 300})
        self.assertEqual(rm["status"], "in_flight")
        bal = self.clr.slip_balance("ST-0001")
        self.assertEqual((bal["remitted_cents"], bal["in_flight_cents"],
                          bal["balance_cents"], bal["available_cents"]),
                         (0, 300, 1000, 700))
        # cannot reserve more than what is still available
        with self.assertRaises(Conflict):
            self.clr.register_remittance(
                {"op_id": "r2", "slip_id": "ST-0001", "amount_cents": 701})
        receipt = self.clr.register_receipt(
            {"op_id": "k1", "remittance_id": rm["remittance_id"], "result": "succeeded"})
        self.assertEqual(receipt["status"], "succeeded")
        bal = self.clr.slip_balance("ST-0001")
        self.assertEqual((bal["remitted_cents"], bal["in_flight_cents"],
                          bal["balance_cents"], bal["available_cents"]),
                         (300, 0, 700, 700))

    def test_failed_receipt_releases_the_hold(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 500)
        rm = self.clr.register_remittance(
            {"op_id": "r1", "slip_id": "ST-0001", "amount_cents": 500})
        self.assertEqual(self.clr.slip_balance("ST-0001")["available_cents"], 0)
        self.clr.register_receipt(
            {"op_id": "k1", "remittance_id": rm["remittance_id"], "result": "failed"})
        bal = self.clr.slip_balance("ST-0001")
        self.assertEqual((bal["remitted_cents"], bal["in_flight_cents"],
                          bal["available_cents"]), (0, 0, 500))

    def test_one_remittance_has_a_single_final_result(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 500)
        rm = self.clr.register_remittance(
            {"op_id": "r1", "slip_id": "ST-0001", "amount_cents": 200})
        self.clr.register_receipt(
            {"op_id": "k1", "remittance_id": rm["remittance_id"], "result": "succeeded"})
        with self.assertRaises(Conflict):
            self.clr.register_receipt(
                {"op_id": "k2", "remittance_id": rm["remittance_id"], "result": "failed"})
        # the stored remittance keeps its first, single result
        got = self.clr.get_remittance(rm["remittance_id"])
        self.assertEqual(got["status"], "succeeded")
        self.assertEqual(got["receipt"]["result"], "succeeded")

    def test_partial_then_full_remittance_clears_the_debt(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 1000)
        rm1 = self.clr.register_remittance(
            {"op_id": "r1", "slip_id": "ST-0001", "amount_cents": 400})
        self.clr.register_receipt(
            {"op_id": "k1", "remittance_id": rm1["remittance_id"], "result": "succeeded"})
        rm2 = self.clr.register_remittance(
            {"op_id": "r2", "slip_id": "ST-0001", "amount_cents": 600})
        self.clr.register_receipt(
            {"op_id": "k2", "remittance_id": rm2["remittance_id"], "result": "succeeded"})
        bal = self.clr.slip_balance("ST-0001")
        self.assertEqual((bal["remitted_cents"], bal["balance_cents"],
                          bal["available_cents"]), (1000, 0, 0))
        with self.assertRaises(Conflict):
            self.clr.register_remittance(
                {"op_id": "r3", "slip_id": "ST-0001", "amount_cents": 1})

    def test_validation_and_unknown_targets(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 1000)
        with self.assertRaises(SettlementError):
            self.clr.register_remittance(
                {"slip_id": "ST-0001", "amount_cents": 100})  # no op_id
        with self.assertRaises(SettlementError):
            self.clr.register_remittance(
                {"op_id": "x", "slip_id": "ST-0001", "amount_cents": 0})
        with self.assertRaises(SettlementError):
            self.clr.register_remittance(
                {"op_id": "x", "slip_id": "ST-0001", "amount_cents": 1.5})
        with self.assertRaises(SettlementError):
            self.clr.register_receipt(
                {"op_id": "x", "remittance_id": "RM-9999", "result": "maybe"})
        with self.assertRaises(NotFound):
            self.clr.register_receipt(
                {"op_id": "x", "remittance_id": "RM-9999", "result": "succeeded"})

    def test_only_closed_nonzero_debts_accept_remittances(self):
        # an open slip cannot be cleared
        with self.svc.db.write() as c:
            c.execute("INSERT OR IGNORE INTO schools (id,name) VALUES ('A','A')")
            c.execute("INSERT OR IGNORE INTO schools (id,name) VALUES ('B','B')")
            c.execute(
                "INSERT INTO slips (id,kind,payee_school,payer_school,window_start,"
                "window_end,status,created_at,total_cents) "
                "VALUES ('ST-OPEN','statement','A','B','w','w','pending','t',100)")
        with self.assertRaises(Conflict):
            self.clr.register_remittance(
                {"op_id": "x", "slip_id": "ST-OPEN", "amount_cents": 10})
        # a closed zero slip carries no debt
        CF.closed_slip(self.svc, "ST-ZERO", "A", "B", 0)
        with self.assertRaises(Conflict):
            self.clr.register_remittance(
                {"op_id": "y", "slip_id": "ST-ZERO", "amount_cents": 10})

    def test_idempotent_resend_same_body_returns_original(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 1000)
        body = {"op_id": "r1", "slip_id": "ST-0001", "amount_cents": 250}
        first = self.clr.register_remittance(body)
        second = self.clr.register_remittance(dict(body))
        self.assertEqual(first, second)
        # only one remittance row was created, so the amount is reserved once
        bal = self.clr.slip_balance("ST-0001")
        self.assertEqual(bal["in_flight_cents"], 250)
        # same op_id, changed content is rejected
        with self.assertRaises(Conflict):
            self.clr.register_remittance(
                {"op_id": "r1", "slip_id": "ST-0001", "amount_cents": 251})

    def test_remittance_against_negative_adjustment_flows_backwards(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 1000)
        CF.closed_slip(self.svc, "AD-0001", "A", "B", -300,
                       kind="adjustment", parent="ST-0001")
        # the adjustment is a 300-cent debt owed by A back to B
        bal = self.clr.slip_balance("AD-0001")
        self.assertEqual((bal["cash_payer"], bal["cash_payee"]), ("A", "B"))
        rm = self.clr.register_remittance(
            {"op_id": "r1", "slip_id": "AD-0001", "amount_cents": 300})
        self.assertEqual((rm["cash_payer"], rm["cash_payee"]), ("A", "B"))
        self.clr.register_receipt(
            {"op_id": "k1", "remittance_id": rm["remittance_id"], "result": "succeeded"})
        self.assertEqual(self.clr.slip_balance("AD-0001")["available_cents"], 0)

    def test_restart_keeps_remittance_and_receipt_state(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 800)
        rm = self.clr.register_remittance(
            {"op_id": "r1", "slip_id": "ST-0001", "amount_cents": 300})
        self.clr.register_receipt(
            {"op_id": "k1", "remittance_id": rm["remittance_id"], "result": "succeeded"})
        clr = self.reopen()
        bal = clr.slip_balance("ST-0001")
        self.assertEqual((bal["remitted_cents"], bal["in_flight_cents"]), (300, 0))
        # the op log survived too: resend still returns the stored result
        again = clr.register_receipt(
            {"op_id": "k1", "remittance_id": rm["remittance_id"], "result": "succeeded"})
        self.assertEqual(again["remittance_id"], rm["remittance_id"])


# ============================================================== offset plans
class TestPlanCreation(Base):
    def test_full_three_school_cycle_is_fully_offset(self):
        ids = CF.cycle_world(self.svc)
        plan = self.clr.create_plan({"op_id": "p1", "slip_ids": ids})
        self.assertEqual(plan["status"], "draft")
        self.assertEqual(plan["total_offset_cents"], 3000)
        self.assertEqual([l["offset_cents"] for l in plan["lines"]], [1000, 1000, 1000])
        self.assertEqual(plan["entitled_schools"], ["A", "B", "C"])
        # every school pays on one line and receives on another
        schools = set()
        for line in plan["offset_lines"]:
            schools.add(line["cash_payer"])
            schools.add(line["cash_payee"])
        self.assertEqual(schools, {"A", "B", "C"})

    def test_negative_adjustment_reverses_cash_direction(self):
        # original: B pays A 1000.  adjustment says -400: A repays B 400.
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 1000)
        CF.closed_slip(self.svc, "AD-0001", "A", "B", -400,
                       kind="adjustment", parent="ST-0001")
        plan = self.clr.create_plan(
            {"op_id": "p1", "slip_ids": ["ST-0001", "AD-0001"]})
        # the two debts point at each other; the smaller one nets fully
        self.assertEqual([l["offset_cents"] for l in plan["lines"]], [400, 400])
        adj_line = [l for l in plan["offset_lines"]
                    if l["slip_id"] == "AD-0001"][0]
        self.assertEqual((adj_line["cash_payer"], adj_line["cash_payee"]), ("A", "B"))
        st_line = [l for l in plan["offset_lines"]
                   if l["slip_id"] == "ST-0001"][0]
        self.assertEqual((st_line["cash_payer"], st_line["cash_payee"]), ("B", "A"))
        # only A and B are involved
        self.assertEqual(plan["entitled_schools"], ["A", "B"])

    def test_no_offset_possible_returns_zero_result(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 1000)
        CF.closed_slip(self.svc, "ST-0002", "A", "C", 500)
        plan = self.clr.create_plan(
            {"op_id": "p1", "slip_ids": ["ST-0001", "ST-0002"]})
        self.assertEqual(plan["total_offset_cents"], 0)
        self.assertEqual([l["offset_cents"] for l in plan["lines"]], [0, 0])
        self.assertEqual(plan["offset_lines"], [])
        self.assertEqual(plan["entitled_schools"], [])

    def test_partial_offset_when_capacities_bottleneck_the_cycle(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 1000)
        CF.closed_slip(self.svc, "ST-0002", "B", "C", 400)
        CF.closed_slip(self.svc, "ST-0003", "C", "A", 1000)
        plan = self.clr.create_plan(
            {"op_id": "p1", "slip_ids": ["ST-0001", "ST-0002", "ST-0003"]})
        # the smallest debt caps the whole cycle at 400 per slip
        self.assertEqual([l["offset_cents"] for l in plan["lines"]], [400, 400, 400])
        self.assertEqual(plan["total_offset_cents"], 1200)

    def test_available_amount_deducts_inflight_and_prior_offsets(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 1000)
        CF.closed_slip(self.svc, "ST-0002", "B", "C", 1000)
        CF.closed_slip(self.svc, "ST-0003", "C", "A", 1000)
        # a pending remittance on ST-1 shrinks the offsettable capacity to 600
        rm = self.clr.register_remittance(
            {"op_id": "r1", "slip_id": "ST-0001", "amount_cents": 400})
        plan = self.clr.create_plan(
            {"op_id": "p1", "slip_ids": ["ST-0001", "ST-0002", "ST-0003"]})
        self.assertEqual([l["offset_cents"] for l in plan["lines"]], [600, 600, 600])
        # if that remittance fails, the hold is released and a new plan sees 1000
        self.clr.register_receipt(
            {"op_id": "k1", "remittance_id": rm["remittance_id"], "result": "failed"})
        plan2 = self.clr.create_plan(
            {"op_id": "p2", "slip_ids": ["ST-0001", "ST-0002", "ST-0003"]})
        self.assertEqual([l["offset_cents"] for l in plan2["lines"]], [1000, 1000, 1000])

    def test_priority_tie_break_prefers_earlier_slips(self):
        # two independent A<->B pairs; total is fixed by the B->A side, and the
        # earlier A->B slip must absorb as much as possible.
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 4)
        CF.closed_slip(self.svc, "ST-0002", "B", "A", 2)
        CF.closed_slip(self.svc, "ST-0003", "A", "B", 5)
        CF.closed_slip(self.svc, "ST-0004", "B", "A", 5)
        plan = self.clr.create_plan({
            "op_id": "p1",
            "slip_ids": ["ST-0001", "ST-0002", "ST-0003", "ST-0004"],
        })
        self.assertEqual([l["offset_cents"] for l in plan["lines"]], [4, 2, 3, 5])
        # reversing priority moves the same total onto the other A->B slip
        plan2 = self.clr.create_plan({
            "op_id": "p2",
            "slip_ids": ["ST-0003", "ST-0004", "ST-0001", "ST-0002"],
        })
        self.assertEqual(plan2["total_offset_cents"], plan["total_offset_cents"])
        by_id = {l["slip_id"]: l["offset_cents"] for l in plan2["lines"]}
        self.assertEqual(by_id["ST-0003"], 5)
        self.assertEqual(by_id["ST-0001"], 2)

    def test_submission_must_be_nonempty_unique_and_closed(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 1000)
        with self.assertRaises(SettlementError):
            self.clr.create_plan({"op_id": "p", "slip_ids": []})
        with self.assertRaises(SettlementError):
            self.clr.create_plan(
                {"op_id": "p", "slip_ids": ["ST-0001", "ST-0001"]})
        with self.assertRaises(NotFound):
            self.clr.create_plan({"op_id": "p", "slip_ids": ["NOPE"]})

    def test_drafts_coexist_and_are_independent(self):
        ids = CF.cycle_world(self.svc)
        p1 = self.clr.create_plan({"op_id": "p1", "slip_ids": ids})
        p2 = self.clr.create_plan({"op_id": "p2", "slip_ids": list(reversed(ids))})
        self.assertNotEqual(p1["plan_id"], p2["plan_id"])
        self.assertEqual({p["status"] for p in self.clr.list_plans()["plans"]}, {"draft"})

    def test_create_plan_idempotency(self):
        ids = CF.cycle_world(self.svc)
        body = {"op_id": "p1", "slip_ids": ids}
        first = self.clr.create_plan(body)
        second = self.clr.create_plan(dict(body))
        self.assertEqual(first, second)
        self.assertEqual(len(self.clr.list_plans()["plans"]), 1)
        with self.assertRaises(Conflict):
            self.clr.create_plan({"op_id": "p1", "slip_ids": list(reversed(ids))})


class TestConfirmAndPost(Base):
    def _cycle_plan(self, op="p1"):
        ids = CF.cycle_world(self.svc)
        return self.clr.create_plan({"op_id": op, "slip_ids": ids}), ids

    def test_only_entitled_schools_may_confirm(self):
        plan, _ = self._cycle_plan()
        with self.svc.db.write() as c:
            c.execute("INSERT OR IGNORE INTO schools (id,name) VALUES ('Z','Z')")
        with self.assertRaises(Conflict):
            self.clr.confirm_plan(plan["plan_id"], {"op_id": "c", "school": "Z"})
        for school in ("A", "B", "C"):
            out = self.clr.confirm_plan(
                plan["plan_id"], {"op_id": f"c-{school}", "school": school})
            self.assertIn(school, out["confirmed_by"])

    def test_detail_hash_must_match_when_supplied(self):
        plan, _ = self._cycle_plan()
        with self.assertRaises(Conflict):
            self.clr.confirm_plan(plan["plan_id"], {
                "op_id": "c", "school": "A", "detail_hash": "wrong"})
        out = self.clr.confirm_plan(plan["plan_id"], {
            "op_id": "c", "school": "A", "detail_hash": plan["detail_hash"]})
        self.assertIn("A", out["confirmed_by"])

    def test_post_requires_every_entitled_school(self):
        plan, _ = self._cycle_plan()
        self.clr.confirm_plan(plan["plan_id"], {"op_id": "c1", "school": "A"})
        self.clr.confirm_plan(plan["plan_id"], {"op_id": "c2", "school": "B"})
        with self.assertRaises(Conflict):
            self.clr.post_plan(plan["plan_id"], {"op_id": "go"})

    def test_successful_post_books_entries_and_reduces_balances(self):
        plan, ids = self._cycle_plan()
        for school in ("A", "B", "C"):
            self.clr.confirm_plan(plan["plan_id"], {"op_id": f"c-{school}", "school": school})
        posted = self.clr.post_plan(plan["plan_id"], {"op_id": "go"})
        self.assertEqual(posted["status"], "posted")
        self.assertEqual(len(posted["booked_entries"]), 3)
        for sid in ids:
            bal = self.clr.slip_balance(sid)
            self.assertEqual((bal["offset_cents"], bal["available_cents"]), (1000, 0))
        # every booked cent is queryable and the plan is now immutable
        with self.assertRaises(Conflict):
            self.clr.confirm_plan(plan["plan_id"], {"op_id": "x", "school": "A"})

    def test_post_refused_when_inflight_remittance_breaks_coverage(self):
        plan, ids = self._cycle_plan()
        for school in ("A", "B", "C"):
            self.clr.confirm_plan(plan["plan_id"], {"op_id": f"c-{school}", "school": school})
        # finance keeps doing business during confirmation: reserve 300 on ST-1
        self.clr.register_remittance(
            {"op_id": "r1", "slip_id": "ST-0001", "amount_cents": 300})
        with self.assertRaises(ClearingConflict) as cm:
            self.clr.post_plan(plan["plan_id"], {"op_id": "go"})
        self.assertEqual(cm.exception.payload["code"], "INSUFFICIENT_AVAILABLE")
        self.assertEqual(cm.exception.payload["uncovered"][0]["slip_id"], "ST-0001")
        # nothing was booked: the plan stays a draft and offsets are untouched
        self.assertEqual(self.clr.get_plan(plan["plan_id"])["status"], "draft")
        self.assertEqual(self.clr.slip_balance("ST-0001")["offset_cents"], 0)
        # release the hold and the same agreed detail posts in one shot
        rm = self.clr.list_remittances("ST-0001")["remittances"][0]
        self.clr.register_receipt(
            {"op_id": "k1", "remittance_id": rm["id"], "result": "failed"})
        posted = self.clr.post_plan(plan["plan_id"], {"op_id": "go2"})
        self.assertEqual(posted["status"], "posted")

    def test_post_refused_when_another_posted_plan_consumed_capacity(self):
        # a smaller first round nets part of the cycle; a stale draft then fails
        ids = CF.cycle_world(self.svc)
        first = self.clr.create_plan({"op_id": "p1", "slip_ids": ids})
        # make a smaller plan feasible by reserving most of one slip
        self.clr.register_remittance(
            {"op_id": "hold", "slip_id": "ST-0001", "amount_cents": 700})
        small = self.clr.create_plan({"op_id": "p2", "slip_ids": ids})
        self.assertEqual([l["offset_cents"] for l in small["lines"]], [300, 300, 300])
        for school in ("A", "B", "C"):
            self.clr.confirm_plan(small["plan_id"],
                                  {"op_id": f"s-{school}", "school": school})
        self.clr.post_plan(small["plan_id"], {"op_id": "go-small"})
        # the original 1000-per-slip draft can no longer be covered by ST-1
        for school in ("A", "B", "C"):
            self.clr.confirm_plan(first["plan_id"],
                                  {"op_id": f"f-{school}", "school": school})
        with self.assertRaises(ClearingConflict):
            self.clr.post_plan(first["plan_id"], {"op_id": "go-big"})
        # release the in-flight hold; the small round already booked 300, so the
        # remaining capacity on every slip is 700 and a fresh plan nets it
        hold = self.clr.list_remittances("ST-0001")["remittances"][0]
        self.clr.register_receipt(
            {"op_id": "release-hold", "remittance_id": hold["id"], "result": "failed"})
        fresh = self.clr.create_plan({"op_id": "p3", "slip_ids": ids})
        self.assertEqual([l["offset_cents"] for l in fresh["lines"]], [700, 700, 700])

    def test_post_idempotent_and_rejects_changed_op(self):
        plan, _ = self._cycle_plan()
        for school in ("A", "B", "C"):
            self.clr.confirm_plan(plan["plan_id"], {"op_id": f"c-{school}", "school": school})
        first = self.clr.post_plan(plan["plan_id"], {"op_id": "go"})
        second = self.clr.post_plan(plan["plan_id"], {"op_id": "go"})
        self.assertEqual(first, second)
        # entries were booked exactly once
        with self.svc.db.read() as c:
            n = c.execute("SELECT COUNT(*) n FROM offset_entries").fetchone()["n"]
        self.assertEqual(n, 3)
        # the same op_id reused for a different write request is rejected
        with self.assertRaises(Conflict):
            self.clr.post_plan("OP-0002", {"op_id": "go"})
        with self.assertRaises(Conflict):
            self.clr.register_remittance(
                {"op_id": "go", "slip_id": "ST-0001", "amount_cents": 1})

    def test_confirm_idempotent_per_school(self):
        plan, _ = self._cycle_plan()
        a1 = self.clr.confirm_plan(plan["plan_id"], {"op_id": "c1", "school": "A"})
        a2 = self.clr.confirm_plan(plan["plan_id"], {"op_id": "c1", "school": "A"})
        self.assertEqual(a1, a2)
        with self.assertRaises(Conflict):
            self.clr.confirm_plan(plan["plan_id"], {"op_id": "c1", "school": "B"})

    def test_zero_plan_posts_without_any_confirmation_and_books_nothing(self):
        CF.closed_slip(self.svc, "ST-Z1", "A", "B", 1000)
        CF.closed_slip(self.svc, "ST-Z2", "A", "C", 500)
        plan = self.clr.create_plan(
            {"op_id": "zp", "slip_ids": ["ST-Z1", "ST-Z2"]})
        self.assertEqual(plan["entitled_schools"], [])
        # no school is entitled, so posting succeeds and changes no balance
        posted = self.clr.post_plan(plan["plan_id"], {"op_id": "go"})
        self.assertEqual(posted["status"], "posted")
        self.assertEqual(posted["booked_entries"], [])
        for sid in ("ST-Z1", "ST-Z2"):
            self.assertEqual(self.clr.slip_balance(sid)["offset_cents"], 0)

    def test_restart_preserves_confirmations_and_booked_entries(self):
        plan, ids = self._cycle_plan()
        for school in ("A", "B", "C"):
            self.clr.confirm_plan(plan["plan_id"], {"op_id": f"c-{school}", "school": school})
        self.clr.post_plan(plan["plan_id"], {"op_id": "go"})
        clr = self.reopen()
        got = clr.get_plan(plan["plan_id"])
        self.assertEqual(got["status"], "posted")
        self.assertEqual(sorted(got["confirmed_by"]), ["A", "B", "C"])
        self.assertEqual(len(got["booked_entries"]), 3)
        for sid in ids:
            self.assertEqual(clr.slip_balance(sid)["offset_cents"], 1000)


class TestBalanceView(Base):
    def test_balances_list_only_closed_nonzero_debts(self):
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 1000)
        CF.closed_slip(self.svc, "AD-0001", "A", "B", -250,
                       kind="adjustment", parent="ST-0001")
        rows = {r["slip_id"]: r for r in self.clr.balances()["slips"]}
        self.assertEqual(set(rows), {"ST-0001", "AD-0001"})
        adj = rows["AD-0001"]
        self.assertEqual(adj["debt_cents"], 250)
        self.assertEqual((adj["cash_payer"], adj["cash_payee"]), ("A", "B"))
        self.assertEqual(adj["available_cents"], 250)

    def test_unknown_slip_balance_is_404(self):
        with self.assertRaises(NotFound):
            self.clr.slip_balance("NOPE")


# ============================================================== solver alone
class TestSolver(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(solve_offsets([], []), [])

    def test_all_zero_capacity(self):
        self.assertEqual(
            solve_offsets([0, 0], [("A", "B", 0), ("B", "A", 1)]), [0, 0])

    def test_single_edge_cannot_circulate(self):
        self.assertEqual(solve_offsets([9], [("A", "B", 0)]), [0])

    def test_direct_pair_nets_the_minimum(self):
        self.assertEqual(
            solve_offsets([3, 7], [("A", "B", 0), ("B", "A", 1)]), [3, 3])

    def test_every_school_offset_payable_equals_receivable(self):
        # four schools, several debts in both directions, parallel edges
        edges = [("A", "B", 0), ("B", "A", 1), ("B", "C", 2),
                 ("C", "A", 3), ("A", "C", 4), ("C", "B", 5)]
        caps = [120, 80, 60, 90, 40, 70]
        flow = solve_offsets(caps, edges)
        net = {}
        for (u, v, _), f in zip(edges, flow):
            net[u] = net.get(u, 0) - f   # cash leaving u
            net[v] = net.get(v, 0) + f   # cash arriving at v
        self.assertTrue(all(x == 0 for x in net.values()))
        self.assertTrue(all(0 <= f <= c for f, c in zip(flow, caps)))


class TestPlanBalanceInvariant(Base):
    def test_booked_plan_keeps_every_school_net_zero(self):
        # A<->B pair plus a B->C->A cycle, with mixed sizes
        CF.closed_slip(self.svc, "ST-0001", "A", "B", 1000)   # B pays A
        CF.closed_slip(self.svc, "ST-0002", "B", "A", 400)    # A pays B
        CF.closed_slip(self.svc, "ST-0003", "B", "C", 600)    # C pays B
        CF.closed_slip(self.svc, "ST-0004", "C", "A", 600)    # A pays C
        ids = ["ST-0001", "ST-0002", "ST-0003", "ST-0004"]
        plan = self.clr.create_plan({"op_id": "p1", "slip_ids": ids})
        for school in plan["entitled_schools"]:
            self.clr.confirm_plan(
                plan["plan_id"], {"op_id": f"c-{school}", "school": school})
        self.clr.post_plan(plan["plan_id"], {"op_id": "go"})
        # recompute each school's booked offset payable vs receivable from the
        # cash direction recorded on the plan lines
        payable, receivable = {}, {}
        for line in plan["offset_lines"]:
            amt = line["offset_cents"]
            payable[line["cash_payer"]] = payable.get(line["cash_payer"], 0) + amt
            receivable[line["cash_payee"]] = receivable.get(line["cash_payee"], 0) + amt
        self.assertEqual(payable, receivable)
        for school in payable:
            self.assertEqual(payable[school], receivable[school])


if __name__ == "__main__":
    unittest.main()
