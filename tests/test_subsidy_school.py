"""School workstation tests: offline ledgers, idempotency and handover.

These tests never open a network connection: every node touches only its own
SQLite file plus voucher objects handed to it directly, mirroring the
sneakernet deployment.
"""

from __future__ import annotations

import copy
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from coursepay.subsidy import vouchers as V
from coursepay.subsidy.errors import (
    Conflict, NotFound, SubsidyError, WrongRecipient,
)
from tests.subsidy_fixtures import SubsidyWorld


class TestSchoolLedger(unittest.TestCase):
    def setUp(self):
        self.w = SubsidyWorld()
        self.slip = self.w.slip("A", "B", 5000)  # payee A is the claimant
        self.pkg = self.w.open_project("P1", 10000, [self.slip])
        self.w.import_all(self.pkg)
        self.A, self.B, self.C = self.w.nodes["A"], self.w.nodes["B"], self.w.nodes["C"]
        self.ap = self.w.appropriate("P1", "A", 7000)

    # ------------------------------------------------------------- isolation
    def test_each_project_school_has_its_own_database_file(self):
        self.A.receive_voucher(self.ap)
        path = os.path.join(self.w.node_dir, "P1__A.db")
        self.assertTrue(os.path.exists(path))
        self.assertTrue(os.path.exists(os.path.join(self.w.node_dir, "P1__B.db")))
        # B's ledger is physically separate and cannot see A's money.
        self.assertEqual(self.B.balance("P1")["received_cents"], 0)
        with self.assertRaises(NotFound):
            self.B.get_voucher("P1", self.ap["id"])

    def test_operations_work_without_county_or_other_schools(self):
        # No reference to the county service appears anywhere below: once the
        # package and an appropriation voucher have been imported, the laptop
        # runs entirely on its own database.
        self.A.receive_voucher(self.ap)
        rb = self.A.reimburse({
            "op_id": "rb-1", "project_id": "P1",
            "slip_id": self.slip, "amount_cents": 3000,
        })["voucher"]
        tf = self.A.transfer({
            "op_id": "tf-1", "project_id": "P1",
            "to_school": "B", "amount_cents": 2000,
        })["voucher"]
        self.B.receive_voucher(tf)
        self.B.return_funds({
            "op_id": "rt-1", "project_id": "P1", "amount_cents": 500,
        })
        self.assertEqual(self.A.balance("P1")["available_cents"], 2000)
        self.assertEqual(self.B.balance("P1")["available_cents"], 1500)
        self.assertEqual(rb["slip_id"], self.slip)

    # ------------------------------------------------------------- receiving
    def test_receive_is_idempotent_and_recipient_locked(self):
        first = self.A.receive_voucher(self.ap)
        second = self.A.receive_voucher(self.ap)
        self.assertFalse(first["already_booked"])
        self.assertTrue(second["already_booked"])
        with self.assertRaises(WrongRecipient):
            self.B.receive_voucher(self.ap)

    def test_receive_rejects_same_identity_with_changed_content(self):
        self.A.receive_voucher(self.ap)
        evil = copy.deepcopy(self.ap)
        evil["amount_cents"] = 9999
        del evil["hash"]
        evil = V.seal(evil)
        with self.assertRaises(Conflict):
            self.A.receive_voucher(evil)
        # original record is untouched
        self.assertEqual(self.A.balance("P1")["received_cents"], 7000)

    def test_inbound_transfer_before_any_local_paperwork_still_books(self):
        # A receives money and transfers to C; C only ever sees the transfer.
        self.A.receive_voucher(self.ap)
        tf = self.A.transfer({
            "op_id": "tf-c", "project_id": "P1",
            "to_school": "C", "amount_cents": 1500,
        })["voucher"]
        outcome = self.C.receive_voucher(tf)
        self.assertFalse(outcome["already_booked"])
        self.assertEqual(self.C.balance("P1")["available_cents"], 1500)

    def test_reject_tampered_hash_and_unknown_project(self):
        bad = copy.deepcopy(self.ap)
        bad["hash"] = "deadbeef"
        with self.assertRaises(SubsidyError):
            self.A.receive_voucher(bad)
        other = copy.deepcopy(self.ap)
        other["project_id"] = "GHOST"
        del other["hash"]
        other = V.seal(other)
        with self.assertRaises(NotFound):
            self.A.receive_voucher(other)

    # ------------------------------------------------------------- spending
    def test_reimburse_in_instalments_up_to_the_cap(self):
        self.A.receive_voucher(self.ap)
        self.A.reimburse({"op_id": "r1", "project_id": "P1",
                          "slip_id": self.slip, "amount_cents": 2000})
        self.A.reimburse({"op_id": "r2", "project_id": "P1",
                          "slip_id": self.slip, "amount_cents": 3000})
        view = self.A.balance("P1")
        self.assertEqual(view["reimbursed_cents"], 5000)
        self.assertEqual(view["eligible_slips"][0]["used_cents"], 5000)
        with self.assertRaises(SubsidyError):
            self.A.reimburse({"op_id": "r3", "project_id": "P1",
                              "slip_id": self.slip, "amount_cents": 1})

    def test_cap_is_frozen_at_opening_and_belongs_to_payee(self):
        # B cannot claim A's slip even though B was the original payer school.
        self.B.receive_voucher(self.w.appropriate("P1", "B", 1000, op_id="ap-b"))
        with self.assertRaises(NotFound):
            self.B.reimburse({"op_id": "x", "project_id": "P1",
                              "slip_id": self.slip, "amount_cents": 1})

    def test_transfer_and_return_deduct_immediately_without_receipt(self):
        self.A.receive_voucher(self.ap)
        self.A.transfer({"op_id": "t", "project_id": "P1",
                         "to_school": "B", "amount_cents": 4000})
        self.A.return_funds({"op_id": "u", "project_id": "P1",
                             "amount_cents": 2000})
        bal = self.A.balance("P1")
        self.assertEqual(bal["available_cents"], 1000)
        self.assertEqual(bal["transferred_out_cents"], 4000)
        self.assertEqual(bal["returned_cents"], 2000)
        # cannot move the same money twice
        with self.assertRaises(SubsidyError):
            self.A.transfer({"op_id": "t2", "project_id": "P1",
                             "to_school": "B", "amount_cents": 1001})

    def test_received_money_from_many_sources_is_pooled_and_splittable(self):
        self.A.receive_voucher(self.ap)
        t1 = self.A.transfer({"op_id": "t1", "project_id": "P1",
                              "to_school": "C", "amount_cents": 1000})["voucher"]
        t2 = self.A.transfer({"op_id": "t2", "project_id": "P1",
                              "to_school": "C", "amount_cents": 2000})["voucher"]
        self.C.receive_voucher(t1)
        self.C.receive_voucher(t2)
        self.assertEqual(len(self.C.balance("P1")["lots"]), 2)
        # split onward, return and reimburse from the pooled balance
        self.C.transfer({"op_id": "c1", "project_id": "P1",
                         "to_school": "B", "amount_cents": 1200})
        self.C.return_funds({"op_id": "c2", "project_id": "P1",
                             "amount_cents": 800})
        self.assertEqual(self.C.balance("P1")["available_cents"], 1000)

    def test_explicit_sources_are_validated(self):
        self.A.receive_voucher(self.ap)
        good_lot = self.ap["id"]
        # over-drawing a named lot
        with self.assertRaises(SubsidyError):
            self.A.transfer({
                "op_id": "ex", "project_id": "P1", "to_school": "B",
                "amount_cents": 7000,
                "sources": [{"lot_id": good_lot, "amount_cents": 7001}],
            })
        # sources not summing to the amount
        with self.assertRaises(SubsidyError):
            self.A.transfer({
                "op_id": "ex2", "project_id": "P1", "to_school": "B",
                "amount_cents": 100,
                "sources": [{"lot_id": good_lot, "amount_cents": 99}],
            })
        # unknown lot
        with self.assertRaises(NotFound):
            self.A.transfer({
                "op_id": "ex3", "project_id": "P1", "to_school": "B",
                "amount_cents": 10,
                "sources": [{"lot_id": "NOPE", "amount_cents": 10}],
            })

    # ------------------------------------------------------------- idempotency
    def test_op_id_replay_returns_original_result(self):
        self.A.receive_voucher(self.ap)
        req = {"op_id": "same", "project_id": "P1",
               "slip_id": self.slip, "amount_cents": 100}
        first = self.A.reimburse(req)
        second = self.A.reimburse(dict(req))
        self.assertEqual(first["voucher"]["id"], second["voucher"]["id"])
        self.assertEqual(self.A.balance("P1")["reimbursed_cents"], 100)

    def test_op_id_reuse_with_changed_content_is_conflict(self):
        self.A.receive_voucher(self.ap)
        self.A.reimburse({"op_id": "k", "project_id": "P1",
                          "slip_id": self.slip, "amount_cents": 100})
        with self.assertRaises(Conflict):
            self.A.reimburse({"op_id": "k", "project_id": "P1",
                              "slip_id": self.slip, "amount_cents": 200})

    def test_concurrent_requests_cannot_double_spend(self):
        self.A.receive_voucher(self.ap)
        errors = []

        def spend(op_id):
            try:
                self.A.transfer({"op_id": op_id, "project_id": "P1",
                                 "to_school": "B", "amount_cents": 4000})
            except SubsidyError as e:  # pragma: no cover - recorded on failure
                errors.append(str(e))

        threads = [threading.Thread(target=spend, args=(f"op-{i}",))
                   for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # Exactly one of the eight can win 4000; the rest must fail (only
        # 7000 exists and a second 4000 would overdraw after the first).
        successes = self.A.balance("P1")["transferred_out_cents"]
        self.assertEqual(successes, 4000)
        self.assertEqual(len(errors), 7)

    def test_concurrent_receive_of_one_voucher_books_once(self):
        outcomes = []

        def receive():
            outcomes.append(self.A.receive_voucher(self.ap))

        threads = [threading.Thread(target=receive) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for o in outcomes if not o["already_booked"]), 1)
        self.assertEqual(self.A.balance("P1")["received_cents"], 7000)

    # ------------------------------------------------------------- durability
    def test_state_survives_workstation_restart(self):
        self.A.receive_voucher(self.ap)
        self.A.reimburse({"op_id": "r", "project_id": "P1",
                          "slip_id": self.slip, "amount_cents": 2500})
        reborn = type(self.A)(self.w.node_dir, "A")  # fresh object, same files
        bal = reborn.balance("P1")
        self.assertEqual(bal["available_cents"], 4500)
        self.assertEqual(bal["reimbursed_cents"], 2500)
        # op log survived too: replay stays idempotent after restart
        again = reborn.reimburse({"op_id": "r", "project_id": "P1",
                                  "slip_id": self.slip, "amount_cents": 2500})
        self.assertEqual(again["voucher"]["amount_cents"], 2500)
        self.assertEqual(reborn.balance("P1")["reimbursed_cents"], 2500)

    def test_export_round_trip_preserves_sealed_documents(self):
        self.A.receive_voucher(self.ap)
        voucher = self.A.reimburse({
            "op_id": "e", "project_id": "P1",
            "slip_id": self.slip, "amount_cents": 777,
        })["voucher"]
        bundle = self.A.export_bundle("P1")
        self.assertEqual(bundle["vouchers"][0]["hash"], voucher["hash"])
        # export only contains outbound vouchers
        self.assertTrue(all(
            v["id"] != self.ap["id"] for v in bundle["vouchers"]
        ))

    def test_every_amount_must_be_a_positive_integer(self):
        self.A.receive_voucher(self.ap)
        bad_values = (0, -5, 1.5, "100", None, True)
        for bad in bad_values:
            with self.assertRaises(SubsidyError):
                self.A.reimburse({
                    "op_id": f"rb-{bad}", "project_id": "P1",
                    "slip_id": self.slip, "amount_cents": bad,
                })
            with self.assertRaises(SubsidyError):
                self.A.transfer({
                    "op_id": f"tf-{bad}", "project_id": "P1",
                    "to_school": "B", "amount_cents": bad,
                })
            with self.assertRaises(SubsidyError):
                self.A.return_funds({
                    "op_id": f"rt-{bad}", "project_id": "P1",
                    "amount_cents": bad,
                })

    def test_missing_op_id_is_rejected(self):
        self.A.receive_voucher(self.ap)
        with self.assertRaises(SubsidyError):
            self.A.reimburse({"project_id": "P1", "slip_id": self.slip,
                              "amount_cents": 100})

    def test_school_ledger_conservation_invariant(self):
        # received = available + reimbursed + transferred out + returned
        self.A.receive_voucher(self.ap)
        self.A.reimburse({"op_id": "k1", "project_id": "P1",
                          "slip_id": self.slip, "amount_cents": 2000})
        self.A.transfer({"op_id": "k2", "project_id": "P1",
                         "to_school": "B", "amount_cents": 3000})
        self.A.return_funds({"op_id": "k3", "project_id": "P1",
                             "amount_cents": 1000})
        bal = self.A.balance("P1")
        self.assertEqual(
            bal["received_cents"],
            bal["available_cents"] + bal["reimbursed_cents"]
            + bal["transferred_out_cents"] + bal["returned_cents"],
        )
        self.assertEqual(bal["received_cents"], 7000)
        self.assertEqual(bal["available_cents"], 1000)

    def test_transfer_to_self_and_unknown_project_rejected(self):
        self.A.receive_voucher(self.ap)
        with self.assertRaises(SubsidyError):
            self.A.transfer({"op_id": "self", "project_id": "P1",
                             "to_school": "A", "amount_cents": 10})
        with self.assertRaises(NotFound):
            self.A.transfer({"op_id": "ghost", "project_id": "GHOST",
                             "to_school": "B", "amount_cents": 10})


if __name__ == "__main__":
    unittest.main()
