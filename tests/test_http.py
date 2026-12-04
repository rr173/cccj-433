"""HTTP-level tests: JSON API, validation, and restart durability."""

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

from coursepay.app import Service
from coursepay.db import Database
from coursepay.http import make_server


class ServerFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.path = os.path.join(cls.dir, "coursepay.db")
        cls.httpd, cls.base = cls._start()

    @classmethod
    def _start(cls):
        port = 0
        httpd = make_server("127.0.0.1", port, Service(Database(cls.path)))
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


class TestHTTP(ServerFixture):
    def test_full_workflow_and_restart(self):
        checks = [
            ("POST", "/schools", {"id": "A", "name": "甲校"}),
            ("POST", "/schools", {"id": "B", "name": "乙校"}),
            ("POST", "/teachers", {"id": "T1", "name": "张", "home_school": "A"}),
            ("POST", "/lessons", {"id": "L1", "school": "A", "teacher": "T1",
                                  "start": "2026-12-01T01:00", "end": "2026-12-01T02:00"}),
            ("POST", "/price-tables", {"school": "B", "valid_from": "2026-01-01T00:00",
                                       "valid_to": "2027-01-01T00:00",
                                       "cents_per_minute": 120}),
            ("POST", "/loans", {"id": "LN1", "teacher": "T1", "from_school": "A",
                                "to_school": "B", "period_start": "2026-12-01T01:00",
                                "period_end": "2026-12-01T02:00"}),
            ("POST", "/sessions", {"id": "S1", "school": "B", "teacher": "T1",
                                   "start": "2026-12-01T01:00", "end": "2026-12-01T01:40",
                                   "recorded_by": "B", "created_at": "2026-12-01T03:00:00Z"}),
        ]
        for method, path, body in checks:
            status, payload = self.call(method, path, body)
            self.assertEqual(status, 200, (path, payload))
        status, facts = self.call("GET", "/facts")
        self.assertEqual(status, 200)
        self.assertEqual(facts["facts"][0]["amount_cents"], 4800)

        status, st = self.call("POST", "/slips/statements", {
            "payee_school": "A", "payer_school": "B",
            "start": "2026-12-01T00:00", "end": "2026-12-02T00:00",
        })
        self.assertEqual(status, 201)
        sid = st["slip_id"]
        for school in ("A", "B"):
            status, payload = self.call("POST", f"/slips/{sid}/confirm", {"school": school})
            self.assertEqual(status, 200)
            self.assertIn(school, payload["confirmed_by"])
        status, payload = self.call("POST", f"/slips/{sid}/close")
        self.assertEqual((status, payload["status"]), (200, "closed"))

        status, payload = self.call("POST", f"/slips/{sid}/close")
        self.assertEqual(status, 409)

        status, view = self.call("GET", "/schools/A")
        self.assertEqual(view["settled"]["receivable_cents"], 4800)
        status, view = self.call("GET", "/schools/B")
        self.assertEqual(view["settled"]["payable_cents"], 4800)

        # restart the process, same file, recover the closed slip
        self.httpd.shutdown()
        self.httpd.server_close()
        type(self).httpd, type(self).base = self._start()
        status, payload = self.call("GET", f"/slips/{sid}")
        self.assertEqual((payload["status"], payload["total_cents"]), ("closed", 4800))
        status, view = self.call("GET", "/schools/A")
        self.assertEqual(view["settled"]["receivable_cents"], 4800)

    def test_validation_errors(self):
        status, payload = self.call("POST", "/schools", {"id": "A"})
        self.assertEqual(status, 400)
        status, payload = self.call("GET", "/schools/NOPE")
        self.assertEqual(status, 404)
        status, payload = self.call("POST", "/slips/statements",
                                    {"payee_school": "A", "payer_school": "B"})
        self.assertEqual(status, 400)
        status, payload = self.call("POST", "/sessions",
                                    {"id": "X", "school": "B", "teacher": "T1",
                                     "start": "2026-12-01T02:00", "end": "2026-12-01T01:00",
                                     "recorded_by": "B"})
        self.assertEqual(status, 400)
        status, payload = self.call("GET", "/no-such-endpoint")
        self.assertEqual(status, 404)
