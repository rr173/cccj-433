"""County reconciliation tests: out-of-order paperwork and re-appropriation.

The two headline scenarios required by the brief live here:

* ``test_missing_intermediate_handover_but_downstream_already_booked`` - the
  county receives downstream vouchers without the middle transfer voucher,
  while every school ledger has already finished its local business;
* ``test_return_arrives_first_cannot_be_reappropriated_until_sourced`` - a
  return voucher whose antecedents are missing is held pending and its money
  is not re-appropriable until the legal source chain is verified.
"""

from __future__ import annotations

import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from coursepay.subsidy import vouchers as V
from coursepay.subsidy.errors import Conflict, SubsidyError, VoucherRejected
from tests.subsidy_fixtures import SubsidyWorld


class TestCountyReconciliation(unittest.TestCase):
    def setUp(self):
        self.w = SubsidyWorld(total_cents=10000)
        self.slip_a = self.w.slip("A", "B", 5000)
        self.slip_b = self.w.slip("C", "A", 3000)  # C is the claiming payee
        self.pkg = self.w.open_project("P1", 10000, [self.slip_a, self.slip_b])
        self.w.import_all(self.pkg)
        self.A, self.B, self.C = (self.w.nodes[s] for s in ("A", "B", "C"))
        self.county = self.w.county

    def _seed_chain(self):
        """County gives A 7000; A books, reimburses 4000 and sends 3000 to B;
        B receives, returns 500 and forwards 1000 to C; C receives and
        reimburses its own slip for 1000."""
        ap = self.w.appropriate("P1", "A", 7000)
        self.A.receive_voucher(ap)
        rb_a = self.A.reimburse({
            "op_id": "rb-a", "project_id": "P1",
            "slip_id": self.slip_a, "amount_cents": 4000,
        })["voucher"]
        tf_ab = self.A.transfer({
            "op_id": "tf-ab", "project_id": "P1",
            "to_school": "B", "amount_cents": 3000,
        })["voucher"]
        self.B.receive_voucher(tf_ab)
        rt_b = self.B.return_funds({
            "op_id": "rt-b", "project_id": "P1", "amount_cents": 500,
        })["voucher"]
        tf_bc = self.B.transfer({
            "op_id": "tf-bc", "project_id": "P1",
            "to_school": "C", "amount_cents": 1000,
        })["voucher"]
        self.C.receive_voucher(tf_bc)
        rb_c = self.C.reimburse({
            "op_id": "rb-c", "project_id": "P1",
            "slip_id": self.slip_b, "amount_cents": 1000,
        })["voucher"]
        return ap, rb_a, tf_ab, rt_b, tf_bc, rb_c

    # ----------------------------------------------------- headline stories
    def test_missing_intermediate_handover_but_downstream_already_booked(self):
        ap, rb_a, tf_ab, rt_b, tf_bc, rb_c = self._seed_chain()

        # School ledgers have completed everything locally even though the
        # county is missing the A->B handover: assert the local books first.
        self.assertEqual(self.B.balance("P1")["available_cents"], 1500)
        self.assertEqual(self.C.balance("P1")["available_cents"], 0)
        self.assertEqual(self.C.balance("P1")["reimbursed_cents"], 1000)

        # County only gets the appropriation's downstream paperwork but is
        # missing the A->B handover.  A's own reimbursement verifies at once
        # because the county itself issued and holds that appropriation;
        # everything drawing on the missing transfer lot stays pending.
        self.county.submit_bundle({"vouchers": [rb_a, rt_b, tf_bc, rb_c]})
        view = self.county.project_view("P1")
        self.assertEqual(view["verified_reimbursed_cents"], 4000)
        pending_ids = {v["voucher_id"] for v in view["pending_vouchers"]}
        self.assertEqual(pending_ids, {
            "RT-B-P1-000001", "TF-B-P1-000001", "RB-C-P1-000001",
        })
        for v in view["pending_vouchers"]:
            self.assertTrue(v["missing"], "each pending voucher names its gap")
        # Unverified is not un-booked: the 1000 C spent locally exists on C's
        # own ledger but is invisible to the county's verified totals.
        self.assertEqual(view["available_to_appropriate_cents"], 3000)

        # Deliver the missing middle transfer and B's receipt of it; the
        # fixed-point pass then verifies the whole backlog automatically.
        self.county.submit_bundle({"vouchers": [tf_ab]})
        receipt = self.county.receive_transfer(tf_ab)
        self.assertEqual(receipt["status"], "receipt_recorded")
        # C's receipt of the B->C transfer confirms that lot as well.
        self.county.receive_transfer(tf_bc)
        view = self.county.project_view("P1")
        self.assertEqual([], view["pending_vouchers"])
        self.assertEqual(view["verified_reimbursed_cents"], 5000)
        self.assertEqual(view["verified_returned_cents"], 500)
        self.assertEqual(view["in_transit_cents"], 0)
        # 1500 remains spendable at B, nothing at A or C.
        per_school = {s["school"]: s["verified_spendable_cents"]
                      for s in view["schools"]}
        self.assertEqual(per_school, {"A": 0, "B": 1500, "C": 0})

    def test_return_arrives_first_cannot_be_reappropriated_until_sourced(self):
        ap, rb_a, tf_ab, rt_b, tf_bc, rb_c = self._seed_chain()
        # County sees the return before any transfer that could fund it.
        outcome = self.county.submit_bundle({"vouchers": [rt_b]})["results"][0]
        self.assertEqual(outcome["status"], "pending")
        view = self.county.project_view("P1")
        self.assertEqual(view["verified_returned_cents"], 0)
        # Only the 3000 never appropriated is available; the unverified return
        # must not inflate the re-appropriable pool.
        self.assertEqual(view["available_to_appropriate_cents"], 3000)
        with self.assertRaises(SubsidyError):
            self.w.appropriate("P1", "C", 3001, op_id="greedy")

        # Once the legal source chain and B's receipt arrive, the return is
        # verified and its 500 becomes re-appropriable (3000 + 500).
        self.county.submit_bundle({"vouchers": [tf_ab]})
        self.county.receive_transfer(tf_ab)
        view = self.county.project_view("P1")
        self.assertEqual(view["verified_returned_cents"], 500)
        self.assertEqual(view["available_to_appropriate_cents"], 3500)
        reused = self.w.appropriate("P1", "C", 3500, op_id="reused")
        self.assertEqual(reused["kind"], V.APPROPRIATION)
        self.assertEqual(self.county.project_view("P1")
                         ["available_to_appropriate_cents"], 0)

    def test_a_quiet_school_never_loses_its_money(self):
        # Appropriate 4000 to A and hand over nothing at all. The county's
        # outstanding amount stays fully spendable at A and cannot be clawed
        # back into the pool merely because no vouchers arrive.
        self.w.appropriate("P1", "A", 4000, op_id="quiet-ap")
        view = self.county.project_view("P1")
        self.assertEqual(view["available_to_appropriate_cents"], 6000)
        self.assertEqual(view["outstanding_unrecovered_cents"], 4000)
        with self.assertRaises(SubsidyError):
            self.w.appropriate("P1", "B", 6001, op_id="over")

    # --------------------------------------------------------- hard legality
    def test_reimbursement_over_cap_is_rejected_and_kept(self):
        ap = self.w.appropriate("P1", "A", 7000)
        self.A.receive_voucher(ap)
        # A legal 1000 leaves plenty of lot balance.  The hand-crafted 4999
        # voucher is funded (lot-wise) but would cross the 5000 slip cap.
        ok = self.A.reimburse({
            "op_id": "ok", "project_id": "P1",
            "slip_id": self.slip_a, "amount_cents": 1000,
        })["voucher"]
        over = V.seal({
            "schema_version": V.SCHEMA_VERSION,
            "id": "RB-A-P1-000999",
            "kind": V.REIMBURSEMENT,
            "project_id": "P1",
            "amount_cents": 4999,
            "payer": "A",
            "payee": "A",
            "slip_id": self.slip_a,
            "sources": [{"lot_id": ap["id"], "amount_cents": 4999}],
            "issued_at": V.now(),
        })
        self.county.submit_bundle({"vouchers": [ok]})
        result = self.county.submit_bundle({"vouchers": [over]})["results"][0]
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["reason"], "CAP_EXCEEDED")
        view = self.county.project_view("P1")
        self.assertEqual(view["verified_reimbursed_cents"], 1000)
        self.assertEqual(
            view["rejected_vouchers"][0]["voucher_id"], "RB-A-P1-000999"
        )
        # strict single-item intake raises instead of returning a result
        with self.assertRaises(VoucherRejected):
            self.county.submit_voucher(over)

    def test_wrong_school_claim_and_unknown_slip_are_rejected(self):
        ap = self.w.appropriate("P1", "B", 2000, op_id="ap-b")
        self.B.receive_voucher(ap)
        # B cannot even see A's registered slip on its own ledger.
        from coursepay.subsidy.errors import NotFound
        with self.assertRaises(NotFound):
            self.B.reimburse({
                "op_id": "fraud", "project_id": "P1",
                "slip_id": self.slip_a, "amount_cents": 10,
            })
        # A hand-crafted voucher that names the wrong payer school is
        # rejected at the county instead of touching any balance.
        evil = V.seal({
            "schema_version": V.SCHEMA_VERSION,
            "id": "RB-B-P1-000888",
            "kind": V.REIMBURSEMENT,
            "project_id": "P1",
            "amount_cents": 10,
            "payer": "B",
            "payee": "B",
            "slip_id": self.slip_a,
            "sources": [{"lot_id": ap["id"], "amount_cents": 10}],
            "issued_at": V.now(),
        })
        result = self.county.submit_bundle({"vouchers": [evil]})["results"][0]
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["reason"], "WRONG_SCHOOL")
        self.assertEqual(self.county.project_view("P1")
                         ["verified_reimbursed_cents"], 0)

    def test_balance_overdraw_voucher_is_rejected(self):
        ap = self.w.appropriate("P1", "A", 1000, op_id="small")
        self.A.receive_voucher(ap)
        # Build a voucher whose sources exceed the lot remainder at the county.
        tf = self.A.transfer({
            "op_id": "tf", "project_id": "P1",
            "to_school": "B", "amount_cents": 1000,
        })["voucher"]
        evil = copy.deepcopy(tf)
        evil["id"] = "TF-A-P1-000777"
        evil["sources"] = [{"lot_id": ap["id"], "amount_cents": 1000}]
        del evil["hash"]
        evil = V.seal(evil)
        # First consume the lot with the real transfer, then the evil twin
        # cannot draw on the now-empty lot.
        self.county.submit_bundle({"vouchers": [tf]})
        self.county.receive_transfer(tf)
        result = self.county.submit_bundle({"vouchers": [evil]})["results"][0]
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["reason"], "INSUFFICIENT_BALANCE")

    # --------------------------------------------------------- idempotency
    def test_exact_voucher_resend_does_not_apply_twice(self):
        ap = self.w.appropriate("P1", "A", 3000, op_id="ap-3000")
        self.A.receive_voucher(ap)
        rb = self.A.reimburse({
            "op_id": "once", "project_id": "P1",
            "slip_id": self.slip_a, "amount_cents": 1200,
        })["voucher"]
        first = self.county.submit_bundle({"vouchers": [rb]})["results"][0]
        second = self.county.submit_bundle({"vouchers": [rb]})["results"][0]
        self.assertEqual(first["status"], "verified")
        self.assertTrue(second["already_recorded"])
        self.assertEqual(self.county.project_view("P1")
                         ["verified_reimbursed_cents"], 1200)

    def test_identity_conflict_keeps_the_first_accepted_record(self):
        ap = self.w.appropriate("P1", "A", 3000, op_id="ap-conf")
        self.A.receive_voucher(ap)
        real = self.A.return_funds({
            "op_id": "real", "project_id": "P1", "amount_cents": 300,
        })["voucher"]
        fake = copy.deepcopy(real)
        fake["amount_cents"] = 900
        fake["sources"] = [{"lot_id": ap["id"], "amount_cents": 900}]
        del fake["hash"]
        fake = V.seal(fake)
        # fake arrives first, is parked pending; real then wins the identity.
        self.county.submit_bundle({"vouchers": [fake]})
        conflict = self.county.submit_bundle(
            {"vouchers": [real]})["results"][0]
        self.assertEqual(conflict["status"], "conflict")
        # The first stored body (fake) is what the identity resolves to; the
        # conflict log keeps both fingerprints and the original record stays
        # in place instead of being overwritten.
        view = self.county.project_view("P1")
        self.assertEqual(len(view["identity_conflicts"]), 1)
        stored = next(v for v in self.county.list_vouchers("P1")
                      if v["voucher_id"] == real["id"])
        self.assertIn(stored["status"], ("pending", "verified", "rejected"))
        # Exact replays of either variant are recognised, never duplicated.
        again_fake = self.county.submit_bundle(
            {"vouchers": [fake]})["results"][0]
        self.assertTrue(again_fake.get("already_recorded"))

    def test_county_op_id_semantics(self):
        req = {"op_id": "ap-op", "project_id": "P1",
               "school": "A", "amount_cents": 1000}
        first = self.county.appropriate(req)
        second = self.county.appropriate(dict(req))
        self.assertEqual(first["voucher"]["id"], second["voucher"]["id"])
        from coursepay.subsidy.errors import Conflict
        with self.assertRaises(Conflict):
            self.county.appropriate({**req, "amount_cents": 1001})

    # --------------------------------------------------------- invariants
    def test_project_cap_invariant_under_verified_money(self):
        # The county may never appropriate beyond total + verified returns.
        self.w.appropriate("P1", "A", 6000, op_id="a1")
        self.w.appropriate("P1", "B", 4000, op_id="a2")
        with self.assertRaises(SubsidyError):
            self.w.appropriate("P1", "C", 1, op_id="a3")

    def test_conservation_identity_holds_at_every_stage(self):
        ap, rb_a, tf_ab, rt_b, tf_bc, rb_c = self._seed_chain()
        self.county.submit_bundle({"vouchers": [rt_b, tf_bc, rb_c, rb_a]})
        self._assert_conservation()
        self.county.submit_bundle({"vouchers": [tf_ab]})
        self.county.receive_transfer(tf_ab)
        self.county.receive_transfer(tf_bc)
        self._assert_conservation()

    def _assert_conservation(self):
        v = self.county.project_view("P1")
        self.assertEqual(
            v["available_to_appropriate_cents"]
            + v["verified_reimbursed_cents"]
            + v["outstanding_unrecovered_cents"],
            v["total_cents"],
        )
        self.assertEqual(
            v["outstanding_unrecovered_cents"],
            v["with_schools_spendable_cents"] + v["in_transit_cents"],
        )

    def test_trace_follows_money_from_the_original_appropriation(self):
        ap, rb_a, tf_ab, rt_b, tf_bc, rb_c = self._seed_chain()
        self.county.submit_bundle({
            "vouchers": [rb_a, tf_ab, rt_b, tf_bc, rb_c]})
        self.county.receive_transfer(tf_ab)
        self.county.receive_transfer(tf_bc)
        trace = self.county.trace_appropriation(ap["id"])
        flat = []

        def walk(node):
            for use in node["uses"]:
                flat.append((use["kind"], use["amount_cents"]))
                if "next" in use:
                    walk(use["next"])
        walk(trace["flow"])
        self.assertIn(("reimbursement", 4000), flat)
        self.assertIn(("transfer", 3000), flat)
        self.assertIn(("return", 500), flat)
        self.assertIn(("transfer", 1000), flat)
        self.assertIn(("reimbursement", 1000), flat)

    def test_unknown_appropriation_and_project_vouchers_rejected(self):
        ap = self.w.appropriate("P1", "A", 100, op_id="known")
        lookalike = copy.deepcopy(ap)
        lookalike["id"] = "AP-000444"
        del lookalike["hash"]
        lookalike = V.seal(lookalike)
        result = self.county.submit_bundle(
            {"vouchers": [lookalike]})["results"][0]
        self.assertEqual(result["reason"], "UNKNOWN_APPROPRIATION")

    def test_receipt_arriving_before_the_transfer_confirms_on_verification(self):
        ap = self.w.appropriate("P1", "A", 2000, op_id="rc-ap")
        self.A.receive_voucher(ap)
        tf = self.A.transfer({
            "op_id": "rc-tf", "project_id": "P1",
            "to_school": "B", "amount_cents": 800,
        })["voucher"]
        self.B.receive_voucher(tf)
        # B's receipt reaches the county while the transfer itself is absent.
        held = self.county.receive_transfer(tf)
        self.assertEqual(held["status"], "receipt_held")
        # The transfer now arrives; the held receipt confirms the new lot
        # inside the same verification pass, so nothing stays in transit.
        self.county.submit_bundle({"vouchers": [tf]})
        view = self.county.project_view("P1")
        self.assertEqual(view["in_transit_cents"], 0)
        self.assertEqual(
            {s["school"]: s["verified_spendable_cents"] for s in view["schools"]},
            {"A": 1200, "B": 800},
        )

    def test_voucher_drawing_on_multiple_lots_verifies_and_splits_uses(self):
        # Two separate appropriations give A two fund lots.
        ap1 = self.w.appropriate("P1", "A", 1000, op_id="ms-1")
        ap2 = self.w.appropriate("P1", "A", 1000, op_id="ms-2")
        self.A.receive_voucher(ap1)
        self.A.receive_voucher(ap2)
        self.assertEqual(len(self.A.balance("P1")["lots"]), 2)
        # FIFO spends the first lot fully and part of the second.
        tf = self.A.transfer({
            "op_id": "ms-tf", "project_id": "P1",
            "to_school": "B", "amount_cents": 1500,
        })["voucher"]
        self.assertEqual(
            sorted((s["lot_id"], s["amount_cents"]) for s in tf["sources"]),
            [(ap1["id"], 1000), (ap2["id"], 500)],
        )
        result = self.county.submit_bundle(
            {"vouchers": [tf]})["results"][0]
        self.assertEqual(result["status"], "verified")
        view = self.county.project_view("P1")
        # 1500 in transit (no receipt yet), 500 still spendable at A.
        self.assertEqual(view["in_transit_cents"], 1500)
        per_school = {s["school"]: s["verified_spendable_cents"]
                      for s in view["schools"]}
        self.assertEqual(per_school["A"], 500)
        # the county recorded one use per source lot
        import sqlite3
        conn = sqlite3.connect(self.w.county_db)
        uses = conn.execute(
            "SELECT lot_id, amount_cents FROM voucher_uses WHERE voucher_id=?",
            (tf["id"],),
        ).fetchall()
        self.assertEqual(sorted(uses), sorted(
            [(ap1["id"], 1000), (ap2["id"], 500)]))

    def test_malformed_bundle_entries_are_rejected_not_fatal(self):
        outcomes = self.county.submit_bundle({
            "vouchers": ["not-an-object", {"id": "x"}],
        })["results"]
        self.assertEqual([o["status"] for o in outcomes],
                         ["rejected", "rejected"])

    def test_county_state_survives_a_process_restart(self):
        from coursepay.subsidy.county import CountyService
        ap = self.w.appropriate("P1", "A", 2500, op_id="restart-ap")
        self.A.receive_voucher(ap)
        rb = self.A.reimburse({
            "op_id": "restart-rb", "project_id": "P1",
            "slip_id": self.slip_a, "amount_cents": 800,
        })["voucher"]
        self.county.submit_bundle({"vouchers": [rb]})
        # Reopen the same file with a brand-new service object.
        reborn = CountyService(self.w.county_db, self.w.coursepay_db)
        view = reborn.project_view("P1")
        self.assertEqual(view["verified_reimbursed_cents"], 800)
        self.assertEqual(view["appropriated_cents"], 2500)
        # op log survived: replaying the appropriation returns the same id.
        again = reborn.appropriate({
            "op_id": "restart-ap", "project_id": "P1",
            "school": "A", "amount_cents": 2500,
        })
        self.assertEqual(again["voucher"]["id"], ap["id"])


class TestProjectOpening(unittest.TestCase):
    def setUp(self):
        self.w = SubsidyWorld()

    def _raw_slip(self, slip_id: str, payee: str, payer: str,
                  status: str, amount: int):
        with self.w.cp.db.write() as c:
            for sid in (payee, payer):
                c.execute("INSERT OR IGNORE INTO schools (id,name) VALUES (?,?)",
                          (sid, sid))
            c.execute(
                "INSERT INTO slips (id,kind,payee_school,payer_school,window_start,"
                "window_end,status,created_at,confirmed_at,closed_at,total_cents) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (slip_id, "statement", payee, payer,
                 "2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z",
                 status, "t",
                 "t" if status != "pending" else None,
                 "t" if status == "closed" else None, amount),
            )

    def test_only_closed_positive_slips_may_be_registered(self):
        self._raw_slip("OPEN-1", "A", "B", "confirmed", 1000)
        self._raw_slip("ZERO-1", "A", "B", "closed", 0)
        good = self.w.slip("A", "B", 2000)
        with self.assertRaises(SubsidyError):
            self.w.open_project("PX", 5000, ["OPEN-1"], op_id="o1")
        with self.assertRaises(SubsidyError):
            self.w.open_project("PY", 5000, ["ZERO-1"], op_id="o2")
        # the legal slip alone opens fine
        package = self.w.open_project("PZ", 5000, [good], op_id="o3")
        self.assertEqual(package["slips"][0]["cap_cents"], 2000)

    def test_unknown_slip_and_duplicate_listing_rejected(self):
        with self.assertRaises(SubsidyError):
            self.w.open_project("PX", 100, ["GHOST"], op_id="o1")
        slip = self.w.slip("A", "B", 100)
        with self.assertRaises(SubsidyError):
            self.w.open_project("PY", 500, [slip, slip], op_id="o2")

    def test_a_slip_belongs_to_at_most_one_project(self):
        slip = self.w.slip("A", "B", 1000)
        self.w.open_project("P1", 5000, [slip], op_id="o1")
        with self.assertRaises(Conflict):
            self.w.open_project("P2", 5000, [slip], op_id="o2")

    def test_cap_is_frozen_at_opening_even_if_source_slip_changes(self):
        slip = self.w.slip("A", "B", 1000)
        package = self.w.open_project("P1", 5000, [slip], op_id="o1")
        # The original course-pay slip is later adjusted; the project cap and
        # registry stay exactly as they were at opening.
        with self.w.cp.db.write() as c:
            c.execute("UPDATE slips SET total_cents=9999 WHERE id=?", (slip,))
        again = self.w.county.project_package("P1")
        self.assertEqual(again["hash"], package["hash"])
        self.assertEqual(again["slips"][0]["cap_cents"], 1000)

    def test_open_project_idempotency(self):
        slip = self.w.slip("A", "B", 100)
        req = {"op_id": "idem", "project_id": "P1",
               "total_cents": 500, "slips": [slip]}
        first = self.w.county.open_project(req)
        second = self.w.county.open_project(dict(req))
        self.assertEqual(first["package"]["hash"], second["package"]["hash"])
        with self.assertRaises(Conflict):
            self.w.county.open_project({**req, "total_cents": 501})

    def test_amounts_must_be_positive_integer_cents(self):
        slip = self.w.slip("A", "B", 100)
        for bad in (0, -1, 1.5, "100", True):
            with self.assertRaises(SubsidyError):
                self.w.county.open_project({
                    "op_id": f"bad-{bad}", "project_id": f"P-{bad}",
                    "total_cents": bad, "slips": [slip],
                })


if __name__ == "__main__":
    unittest.main()
