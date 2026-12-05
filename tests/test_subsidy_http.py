"""HTTP-level tests for the county and school simulation servers.

The two servers run in-process on ephemeral ports with their own SQLite
files, and communicate only through JSON voucher payloads - exactly the
shape of the offline deployment.  The final test walks both headline
scenarios end to end over HTTP.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from coursepay.db import Database
from coursepay.service import Service
from coursepay.subsidy.county import CountyService
from coursepay.subsidy.http import county_server, school_server
from coursepay.subsidy.school import SchoolNode
from tests.subsidy_fixtures import make_closed_slip


class Http:
    def __init__(self, server):
        self.server = server
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())


class SubsidyHttpFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.cpdb = os.path.join(cls.dir, "coursepay.db")
        cp = Service(Database(cls.cpdb))
        make_closed_slip(cp, "SL-A", "A", "B", 5000)
        make_closed_slip(cp, "SL-C", "C", "A", 3000)
        # Extra slips so each test project can own a disjoint set (a slip may
        # be registered in at most one subsidy project).
        make_closed_slip(cp, "SL-A2", "A", "B", 5000)
        make_closed_slip(cp, "SL-C2", "C", "A", 3000)
        cls.county_http = Http(county_server(
            "127.0.0.1", 0,
            CountyService(os.path.join(cls.dir, "county.db"), cls.cpdb),
        ))
        cls.school_http = {}
        for sid in ("A", "B", "C"):
            node = SchoolNode(os.path.join(cls.dir, "nodes"), sid)
            cls.school_http[sid] = Http(school_server("127.0.0.1", 0, node))
        for t in (cls.county_http, *cls.school_http.values()):
            threading.Thread(target=t.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for t in (cls.county_http, *cls.school_http.values()):
            t.server.shutdown()
            t.server.server_close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def school(self, sid):
        return self.school_http[sid]


class TestSubsidyHTTP(SubsidyHttpFixture):
    def _open_project(self):
        status, body = self.county_http.call("POST", "/county/projects", {
            "op_id": "open", "project_id": "P1", "total_cents": 10000,
            "slips": ["SL-A", "SL-C"],
        })
        self.assertEqual(status, 201, body)
        return body["package"]

    def test_full_lifecycle_over_http(self):
        package = self._open_project()
        for sid in ("A", "B", "C"):
            status, body = self.school(sid).call(
                "POST", "/school/projects", package)
            self.assertEqual(status, 201, body)
        # idempotent re-import
        status, body = self.school("A").call("POST", "/school/projects", package)
        self.assertEqual(status, 201)
        self.assertTrue(body["already_imported"])

        # county appropriates 7000 to A
        status, ap = self.county_http.call(
            "POST", "/county/projects/P1/appropriate",
            {"op_id": "ap1", "school": "A", "amount_cents": 7000})
        self.assertEqual(status, 201)
        voucher = ap["voucher"]

        # wrong school cannot receive it
        status, body = self.school("B").call(
            "POST", "/school/vouchers/receive", voucher)
        self.assertEqual(status, 403)
        # A receives, twice (second is an idempotent replay)
        self.assertEqual(self.school("A").call(
            "POST", "/school/vouchers/receive", voucher)[0], 200)
        status, body = self.school("A").call(
            "POST", "/school/vouchers/receive", voucher)
        self.assertTrue(body["already_booked"])

        # A reimburses part of SL-A
        status, body = self.school("A").call(
            "POST", "/school/projects/P1/reimburse",
            {"op_id": "rb1", "slip_id": "SL-A", "amount_cents": 4000})
        self.assertEqual(status, 201, body)
        rb = body["voucher"]
        # replay same op_id returns the same voucher id
        status, again = self.school("A").call(
            "POST", "/school/projects/P1/reimburse",
            {"op_id": "rb1", "slip_id": "SL-A", "amount_cents": 4000})
        self.assertEqual(again["voucher"]["id"], rb["id"])
        # reuse op_id with other content -> conflict
        status, body = self.school("A").call(
            "POST", "/school/projects/P1/reimburse",
            {"op_id": "rb1", "slip_id": "SL-A", "amount_cents": 10})
        self.assertEqual(status, 409)

        # A transfers 3000 to B, books leave A immediately
        status, body = self.school("A").call(
            "POST", "/school/projects/P1/transfer",
            {"op_id": "tf1", "to_school": "B", "amount_cents": 3000})
        self.assertEqual(status, 201)
        tf = body["voucher"]
        status, bal = self.school("A").call(
            "GET", "/school/projects/P1/balance")
        self.assertEqual(bal["available_cents"], 0)
        # B books offline
        status, body = self.school("B").call(
            "POST", "/school/vouchers/receive", tf)
        self.assertEqual(status, 200)

        # school export and county reconciliation
        status, bundle = self.school("A").call(
            "GET", "/school/projects/P1/export")
        self.assertEqual(status, 200)
        status, body = self.county_http.call(
            "POST", "/county/vouchers", bundle)
        self.assertEqual(status, 200)
        statuses = {r["voucher_id"]: r["status"] for r in body["results"]}
        self.assertEqual(statuses[rb["id"]], "verified")
        # The transfer itself verifies (A's lot is deducted), but B's lot
        # stays unconfirmed/in-transit until B's receipt arrives.
        self.assertEqual(statuses[tf["id"]], "verified")
        status, view = self.county_http.call("GET", "/county/projects/P1")
        self.assertEqual(view["in_transit_cents"], 3000)

        # B's receipt confirms the in-transit lot
        status, receipts = self.school("B").call(
            "GET", "/school/projects/P1/export-receipts")
        self.assertEqual(status, 200)
        status, body = self.county_http.call(
            "POST", "/county/vouchers", receipts)
        self.assertEqual(body["results"][0]["status"], "receipt_recorded")
        status, view = self.county_http.call("GET", "/county/projects/P1")
        self.assertEqual(view["verified_reimbursed_cents"], 4000)
        self.assertEqual(view["in_transit_cents"], 0)
        self.assertEqual(view["with_schools_spendable_cents"], 3000)

        # trace the appropriation
        status, trace = self.county_http.call(
            "GET", f"/county/appropriations/{voucher['id']}/trace")
        self.assertEqual(status, 200)
        ids = {u["voucher_id"] for u in trace["flow"]["uses"]}
        self.assertIn(rb["id"], ids)
        self.assertIn(tf["id"], ids)

    def test_county_rejects_over_budget_appropriation(self):
        self._open_project()
        status, body = self.county_http.call(
            "POST", "/county/projects/P1/appropriate",
            {"op_id": "big", "school": "A", "amount_cents": 10001})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "BAD_REQUEST")

    def test_validation_and_not_found_routes(self):
        status, body = self.county_http.call(
            "POST", "/county/projects", {"op_id": "x"})
        self.assertEqual(status, 400)
        status, body = self.county_http.call("GET", "/county/projects/NOPE")
        self.assertEqual(status, 404)
        status, body = self.school("A").call(
            "GET", "/school/projects/NOPE/balance")
        self.assertEqual(status, 404)
        status, body = self.school("A").call("GET", "/no-such-endpoint")
        self.assertEqual(status, 404)


class TestHttpHeadlineScenarios(SubsidyHttpFixture):
    def setUp(self):
        # Each test method gets its own project (and its own slips) so
        # county-level budgets, op ids and slip registries never leak between
        # methods on the shared server.
        suffix = "2" if self._testMethodName == \
            "test_return_first_blocks_reappropriation_until_verified" else ""
        self.slip_a, self.slip_c = f"SL-A{suffix}", f"SL-C{suffix}"
        self.project_id = f"P2-{self._testMethodName}"
        status, body = self.county_http.call("POST", "/county/projects", {
            "op_id": f"open-{self._testMethodName}",
            "project_id": self.project_id, "total_cents": 10000,
            "slips": [self.slip_a, self.slip_c],
        })
        self.assertEqual(status, 201, body)
        self.package = body["package"]
        for sid in ("A", "B", "C"):
            self.school(sid).call("POST", "/school/projects", self.package)

    def _give_a_money(self, amount: int, op: str):
        _, ap = self.county_http.call(
            f"POST", f"/county/projects/{self.project_id}/appropriate",
            {"op_id": f"{op}-{amount}", "school": "A",
             "amount_cents": amount})
        self.assertEqual(_, 201, ap)
        self.school("A").call("POST", "/school/vouchers/receive", ap["voucher"])
        return ap["voucher"]

    def test_missing_middle_voucher_downstream_already_booked(self):
        ap = self._give_a_money(7000, "ap-7000")
        # A reimburses 4000 and sends 3000 to B
        _, rb = self.school("A").call(
            "POST", "/school/projects/" + self.project_id + "/reimburse",
            {"op_id": "rb", "slip_id": self.slip_a, "amount_cents": 4000})
        _, tf = self.school("A").call(
            "POST", "/school/projects/" + self.project_id + "/transfer",
            {"op_id": "tf", "to_school": "B", "amount_cents": 3000})
        # B receives and immediately reimburses its own eligible... B has no
        # slip, so B forwards everything to C, which claims SL-C.
        self.school("B").call("POST", "/school/vouchers/receive", tf["voucher"])
        _, tf2 = self.school("B").call(
            "POST", "/school/projects/" + self.project_id + "/transfer",
            {"op_id": "tf2", "to_school": "C", "amount_cents": 3000})
        self.school("C").call("POST", "/school/vouchers/receive", tf2["voucher"])
        _, rbc = self.school("C").call(
            "POST", "/school/projects/" + self.project_id + "/reimburse",
            {"op_id": "rbc", "slip_id": self.slip_c, "amount_cents": 3000})

        # County receives C's deepest voucher but neither transfer voucher.
        status, body = self.county_http.call(
            "POST", "/county/vouchers",
            {"vouchers": [rb["voucher"], rbc["voucher"]]})
        self.assertEqual(status, 200)
        _, view = self.county_http.call("GET", "/county/projects/" + self.project_id)
        self.assertEqual(view["verified_reimbursed_cents"], 4000)  # A's only
        # C's reimbursement is parked pending: its source lot (the B->C
        # transfer) and the A->B handover above it have not arrived.
        self.assertEqual(
            {v["voucher_id"] for v in view["pending_vouchers"]},
            {rbc["voucher"]["id"]},
        )
        self.assertIn("antecedent",
                      view["pending_vouchers"][0]["missing"][0])
        # C's local ledger nonetheless shows the money fully spent.
        _, cbal = self.school("C").call("GET", "/school/projects/" + self.project_id + "/balance")
        self.assertEqual(cbal["reimbursed_cents"], 3000)
        self.assertEqual(cbal["available_cents"], 0)

        # Missing pieces arrive: both transfers and both receipts.
        self.county_http.call("POST", "/county/vouchers",
                              {"vouchers": [tf["voucher"], tf2["voucher"]]})
        for sid in ("B", "C"):
            _, receipts = self.school(sid).call(
                "GET", "/school/projects/" + self.project_id + "/export-receipts")
            self.county_http.call("POST", "/county/vouchers", receipts)
        _, view = self.county_http.call("GET", "/county/projects/" + self.project_id)
        self.assertEqual(view["pending_vouchers"], [])
        self.assertEqual(view["verified_reimbursed_cents"], 7000)

    def test_return_first_blocks_reappropriation_until_verified(self):
        ap = self._give_a_money(4000, "ap-4000")
        _, tf = self.school("A").call(
            "POST", "/school/projects/" + self.project_id + "/transfer",
            {"op_id": "tfx", "to_school": "B", "amount_cents": 2000})
        self.school("B").call("POST", "/school/vouchers/receive", tf["voucher"])
        _, rt = self.school("B").call(
            "POST", "/school/projects/" + self.project_id + "/return",
            {"op_id": "rt", "amount_cents": 2000})

        # Return reaches the county before the transfer that funds it.
        status, body = self.county_http.call(
            "POST", "/county/vouchers", {"vouchers": [rt["voucher"]]})
        self.assertEqual(body["results"][0]["status"], "pending")
        _, view = self.county_http.call("GET", "/county/projects/" + self.project_id)
        # 6000 unallocated remains; the unverified return adds nothing.
        self.assertEqual(view["available_to_appropriate_cents"], 6000)
        status, body = self.county_http.call(
            "POST", "/county/projects/" + self.project_id + "/appropriate",
            {"op_id": "greedy", "school": "C", "amount_cents": 6001})
        self.assertEqual(status, 400)

        # Once source transfer + B's receipt arrive, the return verifies and
        # its 2000 becomes re-appropriable (6000 + 2000).
        self.county_http.call("POST", "/county/vouchers",
                              {"vouchers": [tf["voucher"]]})
        _, receipts = self.school("B").call(
            "GET", "/school/projects/" + self.project_id + "/export-receipts")
        self.county_http.call("POST", "/county/vouchers", receipts)
        _, view = self.county_http.call("GET", "/county/projects/" + self.project_id)
        self.assertEqual(view["verified_returned_cents"], 2000)
        self.assertEqual(view["available_to_appropriate_cents"], 8000)
        status, body = self.county_http.call(
            "POST", "/county/projects/" + self.project_id + "/appropriate",
            {"op_id": "reuse", "school": "C", "amount_cents": 8000})
        self.assertEqual(status, 201, body)


if __name__ == "__main__":
    unittest.main()
