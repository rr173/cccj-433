"""End-to-end HTTP tests for the clearing API, including concurrency."""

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
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import clearing_fixtures as CF
from coursepay.db import Database
from coursepay.http import make_server
from coursepay.service import Service


class ServerBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.path = os.path.join(cls.dir, "coursepay.db")
        cls.httpd, cls.base = cls._start()

    @classmethod
    def _start(cls):
        httpd = make_server("127.0.0.1", 0, Service(Database(cls.path)))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.dir, ignore_errors=True)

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

    def reopen(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        type(self).httpd, type(self).base = self._start()


class TestClearingHTTP(ServerBase):
    _seq = 0

    def _slip(self, payee, payer, amount):
        type(self)._seq += 1
        sid = f"ST-HTTP-{self._seq:03d}"
        CF.closed_slip(Service(Database(self.path)), sid, payee, payer, amount)
        return sid

    def _cycle(self, amounts=(1000, 1000, 1000)):
        a, b, c = amounts
        return [
            self._slip("A", "B", a),
            self._slip("B", "C", b),
            self._slip("C", "A", c),
        ]

    def test_full_offset_workflow_over_http(self):
        ids = self._cycle()

        # 1. balances before any activity
        status, payload = self.call("GET", f"/clearing/slips/{ids[0]}/balance")
        self.assertEqual(status, 200)
        self.assertEqual(payload["available_cents"], 1000)
        self.assertEqual(payload["cash_payer"], "B")

        # 2. a remittance and its receipt
        status, rm = self.call("POST", "/remittances", {
            "op_id": "rm-1", "slip_id": ids[1], "amount_cents": 250})
        self.assertEqual(status, 201)
        self.assertEqual(rm["status"], "in_flight")
        status, receipt = self.call("POST", "/remittances/receipts", {
            "op_id": "rc-1", "remittance_id": rm["remittance_id"], "result": "succeeded"})
        self.assertEqual((status, receipt["status"]), (200, "succeeded"))
        status, bal = self.call("GET", f"/clearing/slips/{ids[1]}/balance")
        self.assertEqual((bal["remitted_cents"], bal["available_cents"]), (250, 750))

        # 3. create the plan: cycle is capped by ST-2's remaining 750
        status, plan = self.call("POST", "/offset-plans",
                                 {"op_id": "plan-1", "slip_ids": ids})
        self.assertEqual(status, 201)
        self.assertEqual([l["offset_cents"] for l in plan["lines"]], [750, 750, 750])
        self.assertEqual(plan["entitled_schools"], ["A", "B", "C"])
        plan_id = plan["plan_id"]

        # 4. every entitled school confirms; an outsider is refused
        status, payload = self.call("POST", f"/offset-plans/{plan_id}/confirm",
                                    {"op_id": "cf-z", "school": "Z"})
        self.assertEqual(status, 409)
        for school in ("A", "B", "C"):
            status, payload = self.call("POST", f"/offset-plans/{plan_id}/confirm", {
                "op_id": f"cf-{school}", "school": school,
                "detail_hash": plan["detail_hash"]})
            self.assertEqual(status, 200)

        # 5. post and verify balances
        status, posted = self.call("POST", f"/offset-plans/{plan_id}/post",
                                   {"op_id": "post-1"})
        self.assertEqual(status, 200)
        self.assertEqual(posted["status"], "posted")
        status, bal1 = self.call("GET", f"/clearing/slips/{ids[0]}/balance")
        self.assertEqual((bal1["offset_cents"], bal1["available_cents"]), (750, 250))
        status, bal2 = self.call("GET", f"/clearing/slips/{ids[1]}/balance")
        self.assertEqual((bal2["remitted_cents"], bal2["offset_cents"],
                          bal2["available_cents"]), (250, 750, 0))

        # 6. listing endpoints
        status, plans = self.call("GET", "/offset-plans")
        self.assertIn(plan_id, [p["plan_id"] for p in plans["plans"]])
        status, rems = self.call("GET", f"/remittances?slip_id={ids[1]}")
        self.assertEqual(len(rems["remittances"]), 1)
        status, all_rem = self.call("GET", "/remittances")
        self.assertIn(rm["remittance_id"],
                      [r["id"] for r in all_rem["remittances"]])
        status, balances = self.call("GET", "/clearing/balances")
        self.assertEqual(set(ids), {b["slip_id"] for b in balances["slips"]} & set(ids))

        # 7. idempotency over HTTP: resend returns the same plan
        status, again = self.call("POST", "/offset-plans",
                                  {"op_id": "plan-1", "slip_ids": ids})
        self.assertEqual(again["plan_id"], plan_id)
        status, conflict = self.call("POST", "/offset-plans",
                                     {"op_id": "plan-1", "slip_ids": list(reversed(ids))})
        self.assertEqual(status, 409)

        # 8. restart: everything is still there
        self.reopen()
        status, got = self.call("GET", f"/offset-plans/{plan_id}")
        self.assertEqual((got["status"], len(got["booked_entries"])), ("posted", 3))
        status, bal = self.call("GET", f"/clearing/slips/{ids[0]}/balance")
        self.assertEqual(bal["offset_cents"], 750)

    def test_zero_plan_and_missing_op_id(self):
        z1, z2 = self._slip("A", "B", 1000), self._slip("A", "C", 500)
        status, plan = self.call("POST", "/offset-plans",
                                 {"op_id": "zp", "slip_ids": [z1, z2]})
        self.assertEqual(status, 201)
        self.assertEqual(plan["total_offset_cents"], 0)
        status, payload = self.call("POST", "/remittances",
                                    {"slip_id": z1, "amount_cents": 10})
        self.assertEqual(status, 400)

    def test_concurrent_remittances_never_oversell_available(self):
        sid = self._slip("A", "B", 1000)
        results = []

        def worker(i):
            status, payload = self.call("POST", "/remittances", {
                "op_id": f"conc-{self._seq}-{i}", "slip_id": sid, "amount_cents": 300})
            results.append((status, payload))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        accepted = [p for s, p in results if s == 201]
        refused = [s for s, _ in results if s == 409]
        # 1000 available, 300 each: exactly three fit, the rest are refused
        self.assertEqual(len(accepted), 3)
        self.assertEqual(len(refused), 3)
        status, bal = self.call("GET", f"/clearing/slips/{sid}/balance")
        self.assertEqual((bal["in_flight_cents"], bal["available_cents"]), (900, 100))

    def test_concurrent_plan_posting_books_each_cent_once(self):
        ids = self._cycle(amounts=(500, 500, 500))
        plans = []
        for i in range(2):  # two competing full-cycle drafts
            _, plan = self.call("POST", "/offset-plans",
                                {"op_id": f"cp-{self._seq}-{i}", "slip_ids": ids})
            plans.append(plan)
        for plan in plans:
            for school in ("A", "B", "C"):
                self.call("POST", f"/offset-plans/{plan['plan_id']}/confirm",
                          {"op_id": f"{plan['plan_id']}-{school}", "school": school})
        outcomes = []

        def poster(plan):
            status, payload = self.call("POST", f"/offset-plans/{plan['plan_id']}/post",
                                        {"op_id": f"post-{plan['plan_id']}"})
            outcomes.append((status, payload))

        threads = [threading.Thread(target=poster, args=(p,)) for p in plans]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        statuses = sorted(s for s, _ in outcomes)
        self.assertEqual(statuses, [200, 409])
        # only one plan booked, and exactly once per slip
        status, balances = self.call("GET", "/clearing/balances")
        relevant = [b for b in balances["slips"] if b["slip_id"] in ids]
        for b in relevant:
            self.assertEqual(b["offset_cents"], 500)
            self.assertEqual(b["available_cents"], 0)


if __name__ == "__main__":
    unittest.main()
