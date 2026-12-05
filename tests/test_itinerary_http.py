"""End-to-end HTTP tests: coursepay (教务端) ↔ transit (交通端) over HTTP.

Both servers run in-process on ephemeral ports with their own SQLite files and
talk only JSON HTTP — the same shape as the two-process deployment.  Crash and
lost-reply scenarios are driven by wrapping the transit client inside the
coursepay service.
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
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import itinerary_fixtures as IF
from coursepay.db import Database
from coursepay.http import make_server
from coursepay.itinerary import ItineraryService
from coursepay.service import Service
from coursepay.transit.db import TransitDB
from coursepay.transit.http import make_server as make_transit_server
from coursepay.transit.service import TransitService
from coursepay.transit_client import TransitClient, TransitDown

DAY = IF.DAY
T = lambda hm: f"{DAY}T{hm}"  # noqa: E731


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


def start(httpd):
    threading.Thread(target=httpd.serve_forever, daemon=True).start()


class TwoServers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.cp_path = os.path.join(cls.dir, "coursepay.db")
        cls.tr_path = os.path.join(cls.dir, "transit.db")
        cls.transit_svc = TransitService(TransitDB(cls.tr_path))
        cls.transit_http = Http(make_transit_server("127.0.0.1", 0, cls.transit_svc))
        start(cls.transit_http.server)
        cls.cp_svc = None
        cls.cp_http = None
        cls._start_coursepay()

    @classmethod
    def _start_coursepay(cls):
        cls.cp_svc = Service(Database(cls.cp_path),
                             transit_url=cls.transit_http.base)
        cls.cp_http = Http(make_server("127.0.0.1", 0, cls.cp_svc))
        start(cls.cp_http.server)

    @classmethod
    def restart_coursepay(cls):
        cls.cp_http.server.shutdown()
        cls.cp_http.server.server_close()
        cls._start_coursepay()

    @classmethod
    def tearDownClass(cls):
        cls.cp_http.server.shutdown()
        cls.cp_http.server.server_close()
        cls.transit_http.server.shutdown()
        cls.transit_http.server.server_close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        # one shared world: schools/teachers exist once for the whole class
        status, _ = self.cp_http.call("GET", "/schools")
        if not any(s["id"] == "A" for s in _.get("schools", [])):
            for sid in ("A", "B", "C"):
                self.cp_http.call("POST", "/schools", {"id": sid, "name": sid})
            for tid, home in (("T1", "A"), ("T2", "B")):
                self.cp_http.call("POST", "/teachers",
                                  {"id": tid, "name": tid, "home_school": home})

    # ------------------------------------------------------------- helpers
    def add_route(self, rid, seats, stops, date=DAY):
        status, body = self.transit_http.call(
            "POST", "/routes", IF.route_body(rid, seats, stops, date=date))
        assert status == 201, body
        return body

    def publish_body(self, op_id, teacher="T1", class_school="B",
                     class_start="08:30", class_end="10:00"):
        return {
            "op_id": op_id, "date": DAY,
            "teachers": [IF.teacher_entry(
                teacher, "A", T("06:30"), "A", T("18:00"),
                classes=[(class_school, T(class_start), T(class_end))])],
        }


class TestHttpPublish(TwoServers):
    def test_full_publish_flow_over_http(self):
        self.add_route("H-R1", 2, [("A", None, T("07:00")), ("B", T("07:45"), None)])
        self.add_route("H-R2", 2, [("B", None, T("16:00")), ("A", T("16:45"), None)])
        status, plan = self.cp_http.call("POST", "/itinerary/plans",
                                         self.publish_body("http-pub-1"))
        self.assertEqual(status, 201)
        self.assertEqual(plan["status"], "published")
        legs = plan["teachers"][0]["legs"]
        self.assertEqual([l["route"] for l in legs], ["H-R1", "H-R2"])
        self.assertEqual(legs[0]["depart"], T("07:00"))
        self.assertEqual(legs[0]["arrive"], T("07:45"))
        self.assertEqual(plan["teachers"][0]["classes"][0]["start"], T("08:30"))
        # transit side holds the group bookings
        status, group = self.transit_http.call(
            "GET", f"/group-bookings/{plan['group_id']}")
        self.assertEqual(status, 200)
        self.assertEqual(len(group["bookings"]), 2)
        # day view over HTTP
        status, day = self.cp_http.call("GET", f"/itinerary/days/{DAY}")
        self.assertEqual((status, day["status"]), (200, "published"))
        self.assertEqual(day["current_plan"]["plan_id"], plan["plan_id"])
        # plan detail endpoint
        status, fetched = self.cp_http.call(
            "GET", f"/itinerary/plans/{plan['plan_id']}")
        self.assertEqual((status, fetched["plan_id"]), (200, plan["plan_id"]))
        # op endpoint
        status, op = self.cp_http.call("GET", "/itinerary/ops/http-pub-1")
        self.assertEqual((status, op["status"]), (200, "published"))
        # idempotent replay over HTTP returns the same plan
        status, replay = self.cp_http.call("POST", "/itinerary/plans",
                                           self.publish_body("http-pub-1"))
        self.assertEqual((status, replay["plan_id"]), (201, plan["plan_id"]))
        # same op_id with changed content is rejected
        changed = self.publish_body("http-pub-1", class_start="09:00")
        status, err = self.cp_http.call("POST", "/itinerary/plans", changed)
        self.assertEqual((status, err["code"]), (409, "OP_ID_REUSED"))

    def test_publish_without_transit_configured(self):
        svc = Service(Database(os.path.join(self.dir, "standalone.db")))
        http = Http(make_server("127.0.0.1", 0, svc))
        start(http.server)
        try:
            http.call("POST", "/schools", {"id": "A", "name": "A"})
            http.call("POST", "/schools", {"id": "B", "name": "B"})
            http.call("POST", "/teachers",
                      {"id": "T1", "name": "T1", "home_school": "A"})
            status, err = http.call("POST", "/itinerary/plans",
                                    self.publish_body("no-transit"))
            self.assertEqual(status, 503)
            self.assertEqual(err["code"], "TRANSIT_UNAVAILABLE")
        finally:
            http.server.shutdown()
            http.server.server_close()


class TestHttpReplanAndRecovery(TwoServers):
    def test_replan_and_lost_reply_recovery_over_http(self):
        day2 = "2026-12-09"
        t2 = lambda hm: f"{day2}T{hm}"  # noqa: E731
        self.add_route("H2-R1", 1, [("A", None, t2("07:00")),
                                    ("B", t2("07:45"), None)], date=day2)
        self.add_route("H2-R2", 1, [("B", None, t2("16:00")),
                                    ("A", t2("16:45"), None)], date=day2)
        body = {
            "op_id": "http2-pub", "date": day2,
            "teachers": [IF.teacher_entry(
                "T1", "A", t2("06:30"), "A", t2("18:00"),
                classes=[("B", t2("08:30"), t2("10:00"))])],
        }
        status, plan = self.cp_http.call("POST", "/itinerary/plans", body)
        self.assertEqual(status, 201)

        # --- re-plan with a lost transit reply on the first attempt
        class DropOnce(TransitClient):
            def __init__(self, base):
                super().__init__(base)
                self.armed = True

            def group_book(self, payload):
                if self.armed:
                    self.armed = False
                    super().group_book(payload)   # commits on the transit side
                    raise TransitDown("reply lost")
                return super().group_book(payload)

        self.cp_svc.itinerary.transit = DropOnce(self.transit_http.base)
        replan = {
            "op_id": "http2-re", "date": day2, "base_plan_id": plan["plan_id"],
            "teachers": [IF.teacher_entry(
                "T2", "B", t2("07:00"), "A", t2("18:00"),
                classes=[("B", t2("10:30"), t2("12:00"))])],
        }
        status, err = self.cp_http.call("POST", "/itinerary/replans", replan)
        self.assertEqual((status, err["code"]), (503, "TRANSIT_UNAVAILABLE"))
        # the day is processing; the old plan is still the current one
        status, day = self.cp_http.call("GET", f"/itinerary/days/{day2}")
        self.assertEqual(day["status"], "processing")
        self.assertEqual(day["current_plan"]["plan_id"], plan["plan_id"])
        self.assertEqual(day["processing_ops"][0]["op_id"], "http2-re")
        # other operations for the day are paused
        status, err = self.cp_http.call("POST", "/itinerary/plans",
                                        dict(body, op_id="http2-other"))
        self.assertEqual((status, err["code"]), (409, "PLAN_PENDING"))

        # --- the coursepay process restarts; the retry finishes the re-plan
        self.restart_coursepay()
        status, done = self.cp_http.call("POST", "/itinerary/replans", replan)
        self.assertEqual(status, 201)
        self.assertEqual(done["status"], "published")
        self.assertEqual(done["base_plan_id"], plan["plan_id"])
        # the transit side shows exactly one active group: the new one
        status, active = self.transit_http.call(
            "GET", f"/bookings?date={day2}&status=booked")
        self.assertEqual({b["grp"] for b in active["bookings"]},
                         {done["group_id"]})
        self.assertEqual(len(active["bookings"]), 1)  # T2 rides H2-R2 B→A only
        status, day = self.cp_http.call("GET", f"/itinerary/days/{day2}")
        self.assertEqual(day["status"], "published")
        self.assertEqual(day["current_plan"]["plan_id"], done["plan_id"])

    def test_transit_restart_keeps_op_log(self):
        # the transit process restarts between booking and retry
        day3 = "2026-12-10"
        t3 = lambda hm: f"{day3}T{hm}"  # noqa: E731
        self.add_route("H3-R1", 1, [("A", None, t3("07:00")),
                                    ("B", t3("07:45"), None)], date=day3)
        self.add_route("H3-R2", 1, [("B", None, t3("16:00")),
                                    ("A", t3("16:45"), None)], date=day3)

        class DropOnce(TransitClient):
            def __init__(self, base):
                super().__init__(base)
                self.armed = True

            def group_book(self, payload):
                if self.armed:
                    self.armed = False
                    super().group_book(payload)
                    raise TransitDown("reply lost")
                return super().group_book(payload)

        self.cp_svc.itinerary.transit = DropOnce(self.transit_http.base)
        body = {
            "op_id": "http3-pub", "date": day3,
            "teachers": [IF.teacher_entry(
                "T1", "A", t3("06:30"), "A", t3("18:00"),
                classes=[("B", t3("08:30"), t3("10:00"))])],
        }
        status, _ = self.cp_http.call("POST", "/itinerary/plans", body)
        self.assertEqual(status, 503)
        # restart the transit server on the same database file
        type(self).transit_http.server.shutdown()
        type(self).transit_http.server.server_close()
        type(self).transit_svc = TransitService(TransitDB(self.tr_path))
        type(self).transit_http = Http(
            make_transit_server("127.0.0.1", 0, type(self).transit_svc))
        start(type(self).transit_http.server)
        # point coursepay at the restarted transit side and retry
        self.cp_svc.itinerary.transit = TransitClient(self.transit_http.base)
        status, plan = self.cp_http.call("POST", "/itinerary/plans", body)
        self.assertEqual(status, 201)
        status, active = self.transit_http.call(
            "GET", f"/bookings?date={day3}&status=booked")
        self.assertEqual(len(active["bookings"]), 2)  # no double booking


class TestHttpCompetition(TwoServers):
    def test_ordinary_bookings_compete_and_can_force_conflict(self):
        day4 = "2026-12-11"
        t4 = lambda hm: f"{day4}T{hm}"  # noqa: E731
        self.add_route("H4-R1", 1, [("A", None, t4("07:00")),
                                    ("B", t4("07:45"), None)], date=day4)
        self.add_route("H4-R2", 1, [("B", None, t4("16:00")),
                                    ("A", t4("16:45"), None)], date=day4)
        # an ordinary passenger books the only morning seat first
        status, _ = self.transit_http.call(
            "POST", "/bookings",
            {"op_id": "walk-in-1", "route_id": "H4-R1",
             "from_school": "A", "to_school": "B", "passenger": "P1"})
        self.assertEqual(status, 201)
        body = {
            "op_id": "http4-pub", "date": day4,
            "teachers": [IF.teacher_entry(
                "T1", "A", t4("06:30"), "A", t4("18:00"),
                classes=[("B", t4("08:30"), t4("10:00"))])],
        }
        status, err = self.cp_http.call("POST", "/itinerary/plans", body)
        self.assertEqual((status, err["code"]), (422, "NO_FEASIBLE_ITINERARY"))
        # cancelling the ordinary booking frees the seat; a new op succeeds
        status, bookings = self.transit_http.call(
            "GET", f"/bookings?route_id=H4-R1&status=booked")
        bid = bookings["bookings"][0]["booking_id"]
        status, _ = self.transit_http.call(
            "POST", f"/bookings/{bid}/cancel", {"op_id": "walk-in-cancel"})
        self.assertEqual(status, 200)
        status, plan = self.cp_http.call(
            "POST", "/itinerary/plans", dict(body, op_id="http4-pub-2"))
        self.assertEqual(status, 201)

    def test_seat_conflict_when_raced_at_booking_time(self):
        day5 = "2026-12-12"
        t5 = lambda hm: f"{day5}T{hm}"  # noqa: E731
        self.add_route("H5-R1", 1, [("A", None, t5("07:00")),
                                    ("B", t5("07:45"), None)], date=day5)
        self.add_route("H5-R2", 1, [("B", None, t5("16:00")),
                                    ("A", t5("16:45"), None)], date=day5)

        class RacingClient(TransitClient):
            """A walk-in grabs the seat between planning and group booking."""

            def __init__(self, base, transit_base):
                super().__init__(base)
                self.transit_base = transit_base
                self.done = False

            def group_book(self, payload):
                if not self.done:
                    self.done = True
                    req = urllib.request.Request(
                        self.transit_base + "/bookings",
                        data=json.dumps({
                            "op_id": "race-1", "route_id": "H5-R1",
                            "from_seq": 0, "to_seq": 1}).encode(),
                        method="POST",
                        headers={"Content-Type": "application/json"})
                    urllib.request.urlopen(req).read()
                return super().group_book(payload)

        self.cp_svc.itinerary.transit = RacingClient(
            self.transit_http.base, self.transit_http.base)
        body = {
            "op_id": "http5-pub", "date": day5,
            "teachers": [IF.teacher_entry(
                "T1", "A", t5("06:30"), "A", t5("18:00"),
                classes=[("B", t5("08:30"), t5("10:00"))])],
        }
        status, err = self.cp_http.call("POST", "/itinerary/plans", body)
        self.assertEqual((status, err["code"]), (409, "SEAT_CONFLICT"))
        self.assertTrue(err["segments"])
        # replaying the op reports the recorded conflict
        status, err = self.cp_http.call("POST", "/itinerary/plans", body)
        self.assertEqual((status, err["code"]), (409, "SEAT_CONFLICT"))
        # no group seats leaked on the transit side
        status, active = self.transit_http.call(
            "GET", f"/bookings?date={day5}&status=booked")
        self.assertEqual(len(active["bookings"]), 1)
        self.assertIsNone(active["bookings"][0]["grp"])
        self.cp_svc.itinerary.transit = TransitClient(self.transit_http.base)


class TestExistingEndpointsUnaffected(TwoServers):
    def test_settlement_and_clearing_still_served(self):
        status, schools = self.cp_http.call("GET", "/schools")
        self.assertEqual(status, 200)
        self.assertTrue(any(s["id"] == "A" for s in schools["schools"]))
        status, payload = self.cp_http.call("GET", "/clearing/balances")
        self.assertEqual(status, 200)
        status, payload = self.cp_http.call("GET", "/disputes")
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
