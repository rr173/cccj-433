"""Planner unit tests and itinerary-service tests with an in-process transit."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import itinerary_fixtures as IF
from coursepay import timeutil as tu
from coursepay.db import Database
from coursepay.itinerary import (ItineraryService, NoFeasibleItinerary,
                                 TransitUnavailable, plan_day)
from coursepay.service import Conflict, Service, SettlementError
from coursepay.transit.db import TransitDB
from coursepay.transit.service import TransitService
from coursepay.transit_client import TransitDown, TransitErrorResponse

DAY = IF.DAY
T = lambda hm: f"{DAY}T{hm}"  # noqa: E731


class LocalTransit:
    """Drive a real TransitService through the TransitClient interface."""

    def __init__(self, service):
        self.service = service

    def get_routes(self, date):
        return self.service.list_routes(date=date)["routes"]

    def get_bookings(self, date):
        return self.service.list_bookings(date=date, status="booked")["bookings"]

    def group_book(self, payload):
        from coursepay.transit.service import TransitError
        try:
            _status, body = self.service.create_group_booking(payload)
            return body
        except TransitError as e:
            raise TransitErrorResponse(
                e.status, getattr(e, "payload", None)
                or {"error": str(e), "code": e.code}) from None

    def cancel_group(self, group, body):
        from coursepay.transit.service import TransitError
        try:
            _status, payload = self.service.cancel_group(group, body)
            return payload
        except TransitError as e:
            raise TransitErrorResponse(
                e.status, getattr(e, "payload", None)
                or {"error": str(e), "code": e.code}) from None


class PlannerBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.transit = TransitService(TransitDB(os.path.join(self.dir, "t.db")))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def add_route(self, rid, seats, stops):
        self.transit.create_route(IF.route_body(rid, seats, stops))

    def routes(self):
        return IF.minute_routes(self.transit.list_routes()["routes"])

    def bookings(self):
        return self.transit.list_bookings(status="booked")["bookings"]

    def teacher(self, *args, **kwargs):
        return IF.minute_teacher(IF.teacher_entry(*args, **kwargs))


class TestPlanner(PlannerBase):
    def test_direct_ride(self):
        self.add_route("R1", 2, [("A", None, T("07:00")),
                                 ("B", T("07:45"), None)])
        teacher = self.teacher("T1", "A", T("06:30"), "B", T("20:00"),
                               classes=[("B", T("08:30"), T("10:00"))])
        sol = plan_day(self.routes(), [], [teacher])
        self.assertIsNotNone(sol)
        legs = sol["T1"]
        self.assertEqual(len(legs), 1)
        self.assertEqual((legs[0]["route"], legs[0]["from_school"],
                          legs[0]["to_school"]), ("R1", "A", "B"))
        self.assertEqual(legs[0]["arrive"], tu.minute_of(T("07:45")))

    def test_transfer_at_same_school_with_equality_connection(self):
        # R1 arrives at B exactly when R2 departs: the connection is allowed.
        self.add_route("R1", 1, [("A", None, T("07:00")), ("B", T("08:00"), None)])
        self.add_route("R2", 1, [("B", None, T("08:00")), ("C", T("08:50"), None)])
        teacher = self.teacher("T1", "A", T("06:30"), "C", T("20:00"),
                               classes=[("C", T("09:00"), T("10:00"))])
        sol = plan_day(self.routes(), [], [teacher])
        self.assertIsNotNone(sol)
        self.assertEqual([l["route"] for l in sol["T1"]], ["R1", "R2"])

    def test_ride_may_not_overlap_teaching(self):
        # The only morning bus A→C passes through B *during* the class at B,
        # so the teacher must ride A→B first, then B→C after class.
        self.add_route("R1", 1, [("A", None, T("07:00")),
                                 ("B", T("08:00"), T("08:05")),
                                 ("C", T("09:30"), None)])
        self.add_route("R2", 1, [("B", None, T("11:00")), ("C", T("11:45"), None)])
        teacher = self.teacher("T1", "A", T("06:30"), "C", T("20:00"),
                               classes=[("B", T("08:30"), T("10:30"))])
        sol = plan_day(self.routes(), [], [teacher])
        self.assertIsNotNone(sol)
        legs = sol["T1"]
        self.assertEqual([(l["route"], l["from_school"], l["to_school"])
                          for l in legs], [("R1", "A", "B"), ("R2", "B", "C")])
        # the R1 A→C through-ride would have overlapped the 08:30-10:30 class
        for l in legs:
            self.assertFalse(l["depart"] < tu.minute_of(T("10:30"))
                             and tu.minute_of(T("08:30")) < l["arrive"])

    def test_same_school_consecutive_classes_wait_in_place(self):
        self.add_route("R1", 1, [("A", None, T("07:00")), ("B", T("08:00"), None)])
        teacher = self.teacher("T1", "A", T("06:30"), "B", T("20:00"), classes=[
            ("B", T("08:30"), T("10:00")),
            ("B", T("10:00"), T("12:00")),  # back-to-back at the same school
        ])
        sol = plan_day(self.routes(), [], [teacher])
        self.assertIsNotNone(sol)
        self.assertEqual(len(sol["T1"]), 1)  # only the morning ride

    def test_infeasible_when_class_unreachable(self):
        self.add_route("R1", 1, [("A", None, T("09:30")), ("B", T("10:00"), None)])
        teacher = self.teacher("T1", "A", T("06:30"), "B", T("20:00"),
                               classes=[("B", T("08:30"), T("10:00"))])
        self.assertIsNone(plan_day(self.routes(), [], [teacher]))

    def test_infeasible_when_return_too_late(self):
        self.add_route("R1", 1, [("A", None, T("07:00")), ("B", T("08:00"), None)])
        # no bus back to A before the latest return time
        teacher = self.teacher("T1", "A", T("06:30"), "A", T("18:00"),
                               classes=[("B", T("08:30"), T("10:00"))])
        self.assertIsNone(plan_day(self.routes(), [], [teacher]))
        # with a return bus it becomes feasible
        self.add_route("R2", 1, [("B", None, T("16:00")), ("A", T("17:00"), None)])
        sol = plan_day(self.routes(), [], [teacher])
        self.assertIsNotNone(sol)
        self.assertEqual(sol["T1"][-1]["to_school"], "A")

    def test_teachers_share_remaining_seats(self):
        self.add_route("R1", 1, [("A", None, T("07:00")), ("B", T("07:45"), None)])
        self.add_route("R2", 1, [("A", None, T("08:00")), ("B", T("08:45"), None)])
        t1 = self.teacher("T1", "A", T("06:30"), "B", T("20:00"),
                          classes=[("B", T("09:30"), T("11:00"))])
        t2 = self.teacher("T2", "A", T("06:30"), "B", T("20:00"),
                          classes=[("B", T("09:30"), T("11:00"))])
        sol = plan_day(self.routes(), [], [t1, t2])
        self.assertIsNotNone(sol)
        # one seat per bus: the two teachers must take different buses
        self.assertNotEqual(sol["T1"][0]["route"], sol["T2"][0]["route"])
        # with only the first bus, two teachers no longer fit
        sol = plan_day(self.routes()[:1], [], [t1, t2])
        self.assertIsNone(sol)

    def test_existing_bookings_compete_for_seats(self):
        self.add_route("R1", 1, [("A", None, T("07:00")), ("B", T("07:45"), None)])
        self.add_route("R2", 1, [("A", None, T("08:00")), ("B", T("08:45"), None)])
        # an ordinary passenger takes the early bus
        self.transit.create_booking(
            {"op_id": "p1", "route_id": "R1", "from_seq": 0, "to_seq": 1})
        teacher = self.teacher("T1", "A", T("06:30"), "B", T("20:00"),
                               classes=[("B", T("09:30"), T("11:00"))])
        sol = plan_day(self.routes(), self.bookings(), [teacher])
        self.assertIsNotNone(sol)
        self.assertEqual(sol["T1"][0]["route"], "R2")

    def test_exclude_group_frees_seats_for_replan(self):
        self.add_route("R1", 1, [("A", None, T("07:00")), ("B", T("07:45"), None)])
        self.transit.create_group_booking(
            {"op_id": "g1", "group": "GRP-OLD",
             "legs": [{"route_id": "R1", "from_seq": 0, "to_seq": 1}]})
        teacher = self.teacher("T1", "A", T("06:30"), "B", T("20:00"),
                               classes=[("B", T("09:30"), T("11:00"))])
        # without the exclusion the only seat is taken
        self.assertIsNone(plan_day(self.routes(), self.bookings(), [teacher]))
        # the superseded group's seat counts as available for the re-plan
        sol = plan_day(self.routes(), self.bookings(), [teacher],
                       exclude_group="GRP-OLD")
        self.assertIsNotNone(sol)

    def test_seat_reuse_across_disjoint_segments(self):
        self.add_route("R1", 1, [("A", None, T("07:00")),
                                 ("B", T("08:00"), T("08:05")),
                                 ("C", T("09:00"), None)])
        t1 = self.teacher("T1", "A", T("06:30"), "B", T("20:00"),
                          classes=[("B", T("09:00"), T("10:00"))])
        t2 = self.teacher("T2", "B", T("06:30"), "C", T("20:00"),
                          classes=[("C", T("09:30"), T("11:00"))])
        sol = plan_day(self.routes(), [], [t1, t2])
        self.assertIsNotNone(sol)
        # both ride R1: T1 on segment 0, T2 on segment 1 — same physical seat
        self.assertEqual(sol["T1"][0]["to_school"], "B")
        self.assertEqual(sol["T2"][0]["from_school"], "B")


class ServiceBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cp = Service(Database(os.path.join(self.dir, "coursepay.db")))
        self.transit_svc = TransitService(
            TransitDB(os.path.join(self.dir, "transit.db")))
        self.transit = LocalTransit(self.transit_svc)
        self.cp.itinerary = ItineraryService(self.cp.db,
                                             transit_client=self.transit)
        with self.cp.db.write() as c:
            for sid in ("A", "B", "C"):
                c.execute("INSERT INTO schools (id,name) VALUES (?,?)", (sid, sid))
            for tid in ("T1", "T2"):
                c.execute("INSERT INTO teachers (id,name,home_school) "
                          "VALUES (?,?,'A')", (tid, tid))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def add_route(self, rid, seats, stops):
        self.transit_svc.create_route(IF.route_body(rid, seats, stops))

    def simple_request(self, op_id="pub-1", teacher="T1", **over):
        body = {
            "op_id": op_id,
            "date": DAY,
            "teachers": [IF.teacher_entry(
                teacher, "A", T("06:30"), "A", T("18:00"),
                classes=[("B", T("08:30"), T("10:00"))])],
        }
        body.update(over)
        return body

    def morning_routes(self):
        self.add_route("R1", 2, [("A", None, T("07:00")), ("B", T("07:45"), None)])
        self.add_route("R2", 2, [("B", None, T("16:00")), ("A", T("16:45"), None)])


class TestPublish(ServiceBase):
    def test_publish_happy_path(self):
        self.morning_routes()
        result = self.cp.itinerary.publish(self.simple_request())
        self.assertEqual(result["status"], 201)
        plan = result["body"]
        self.assertEqual(plan["status"], "published")
        teacher = plan["teachers"][0]
        self.assertEqual(teacher["teacher"], "T1")
        self.assertEqual([l["route"] for l in teacher["legs"]], ["R1", "R2"])
        self.assertEqual(teacher["legs"][0]["from_school"], "A")
        self.assertEqual(teacher["legs"][0]["to_school"], "B")
        self.assertEqual(teacher["classes"][0]["start"], T("08:30"))
        # every leg carries its transit booking id
        self.assertTrue(all("booking_id" in l for l in teacher["legs"]))
        # the transit side holds exactly the plan's bookings under one group
        active = self.transit_svc.list_bookings(status="booked")["bookings"]
        self.assertEqual(len(active), 2)
        self.assertEqual({b["grp"] for b in active}, {plan["group_id"]})
        # the day view shows the published plan
        day = self.cp.itinerary.day_view(DAY)
        self.assertEqual(day["status"], "published")
        self.assertEqual(day["current_plan"]["plan_id"], plan["plan_id"])

    def test_publish_replay_returns_same_result(self):
        self.morning_routes()
        first = self.cp.itinerary.publish(self.simple_request())
        again = self.cp.itinerary.publish(self.simple_request())
        self.assertEqual(again, first)
        # no extra bookings were made
        self.assertEqual(
            len(self.transit_svc.list_bookings(status="booked")["bookings"]), 2)

    def test_op_id_reuse_with_different_content_rejected(self):
        self.morning_routes()
        self.cp.itinerary.publish(self.simple_request())
        changed = self.simple_request(teacher="T2")
        with self.assertRaises(Conflict) as ctx:
            self.cp.itinerary.publish(changed)
        self.assertEqual(ctx.exception.payload["code"], "OP_ID_REUSED")

    def test_second_publish_same_day_rejected(self):
        self.morning_routes()
        self.cp.itinerary.publish(self.simple_request())
        with self.assertRaises(Conflict) as ctx:
            self.cp.itinerary.publish(self.simple_request(op_id="pub-2"))
        self.assertEqual(ctx.exception.payload["code"], "ALREADY_PUBLISHED")

    def test_no_feasible_itinerary_is_recorded(self):
        self.add_route("R1", 2, [("A", None, T("09:30")),
                                 ("B", T("10:00"), None)])  # too late for class
        with self.assertRaises(NoFeasibleItinerary) as ctx:
            self.cp.itinerary.publish(self.simple_request())
        self.assertEqual(ctx.exception.code, "NO_FEASIBLE_ITINERARY")
        # the failure is final: replaying the op reports the same outcome
        with self.assertRaises(NoFeasibleItinerary):
            self.cp.itinerary.publish(self.simple_request())
        # and nothing was booked on the transit side
        self.assertEqual(
            self.transit_svc.list_bookings(status="booked")["bookings"], [])
        # a failed op does not block the day: a new op may try again
        self.add_route("R9", 2, [("A", None, T("07:00")), ("B", T("07:45"), None)])
        self.add_route("R10", 2, [("B", None, T("16:00")), ("A", T("16:45"), None)])
        result = self.cp.itinerary.publish(self.simple_request(op_id="pub-2"))
        self.assertEqual(result["status"], 201)

    def test_validation_errors(self):
        self.morning_routes()
        with self.assertRaises(SettlementError):
            self.cp.itinerary.publish(self.simple_request(teacher="NOPE"))
        body = self.simple_request()
        body["teachers"][0]["classes"] = [
            {"school": "B", "start": T("08:30"), "end": T("10:00")},
            {"school": "B", "start": T("09:30"), "end": T("11:00")}]
        with self.assertRaises(SettlementError):
            self.cp.itinerary.publish(body)
        body = self.simple_request()
        body["teachers"][0]["origin"]["ready_at"] = "2026-12-09T06:30"
        with self.assertRaises(SettlementError):
            self.cp.itinerary.publish(body)
        body = self.simple_request()
        body["teachers"] = []
        with self.assertRaises(SettlementError):
            self.cp.itinerary.publish(body)

    def test_publish_creates_no_coursepay_facts(self):
        # the class schedule is an input only: publishing must not generate
        # loans, teaching facts or pay slips in the settlement tables
        self.morning_routes()
        result = self.cp.itinerary.publish(self.simple_request())
        self.assertEqual(result["status"], 201)
        with self.cp.db.read() as conn:
            for table in ("lessons", "loans", "re_loans", "sessions",
                          "handoffs", "substitutions", "slips"):
                n = conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
                self.assertEqual(n, 0, table)

    def test_concurrent_publishes_are_serialized(self):
        self.morning_routes()
        outcomes = []

        def pub(op):
            try:
                r = self.cp.itinerary.publish(self.simple_request(op_id=op))
                outcomes.append(("ok", r["body"]["plan_id"]))
            except Conflict as e:
                outcomes.append(("conflict", e.payload["code"]))

        threads = [threading.Thread(target=pub, args=(f"pc-{i}",))
                   for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        oks = [o for o in outcomes if o[0] == "ok"]
        self.assertEqual(len(oks), 1)
        for outcome in outcomes:
            if outcome[0] == "conflict":
                self.assertIn(outcome[1], ("PLAN_PENDING", "ALREADY_PUBLISHED"))
        # exactly one group booking exists on the transit side
        self.assertEqual(
            len(self.transit_svc.list_bookings(status="booked")["bookings"]), 2)

    def test_concurrent_same_op_returns_same_plan(self):
        self.morning_routes()
        plans, errors = [], []

        def pub():
            try:
                r = self.cp.itinerary.publish(self.simple_request())
                plans.append(r["body"]["plan_id"])
            except Exception as e:  # pragma: no cover - must not happen
                errors.append(e)

        threads = [threading.Thread(target=pub) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(set(plans)), 1)
        self.assertEqual(
            len(self.transit_svc.list_bookings(status="booked")["bookings"]), 2)


class DropOnceTransit:
    """First group_book commits on the transit side but the reply is lost."""

    def __init__(self, inner):
        self.inner = inner
        self.armed = True

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def group_book(self, payload):
        if self.armed:
            self.armed = False
            self.inner.group_book(payload)   # the booking actually happens
            raise TransitDown("reply lost")  # …but the answer never arrives
        return self.inner.group_book(payload)


class DownTransit:
    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def group_book(self, payload):
        raise TransitDown("transit unreachable")


class TestRecovery(ServiceBase):
    def test_lost_reply_retry_completes_same_publish(self):
        self.morning_routes()
        flaky = DropOnceTransit(self.transit)
        self.cp.itinerary.transit = flaky
        body = self.simple_request()
        with self.assertRaises(TransitUnavailable):
            self.cp.itinerary.publish(body)
        # the transit side did book the seats, but the op is still processing
        self.assertEqual(
            len(self.transit_svc.list_bookings(status="booked")["bookings"]), 2)
        day = self.cp.itinerary.day_view(DAY)
        self.assertEqual(day["status"], "processing")
        self.assertEqual(day["current_plan"], None)
        # other publishes for the day are paused
        with self.assertRaises(Conflict) as ctx:
            self.cp.itinerary.publish(self.simple_request(op_id="pub-2"))
        self.assertEqual(ctx.exception.payload["code"], "PLAN_PENDING")
        # retry with the original op_id completes the same publish
        result = self.cp.itinerary.publish(body)
        self.assertEqual(result["status"], 201)
        # still exactly the original two bookings — nothing double-booked
        self.assertEqual(
            len(self.transit_svc.list_bookings(status="booked")["bookings"]), 2)
        day = self.cp.itinerary.day_view(DAY)
        self.assertEqual(day["status"], "published")
        self.assertEqual(day["current_plan"]["plan_id"],
                         result["body"]["plan_id"])

    def test_retry_survives_coursepay_restart(self):
        self.morning_routes()
        flaky = DropOnceTransit(self.transit)
        self.cp.itinerary.transit = flaky
        body = self.simple_request()
        with self.assertRaises(TransitUnavailable):
            self.cp.itinerary.publish(body)
        # the coursepay process restarts on the same database
        restarted = Service(Database(self.cp.db.path))
        restarted.itinerary = ItineraryService(restarted.db,
                                               transit_client=self.transit)
        result = restarted.itinerary.publish(body)
        self.assertEqual(result["status"], 201)
        self.assertEqual(
            len(self.transit_svc.list_bookings(status="booked")["bookings"]), 2)

    def test_transit_down_keeps_op_processing(self):
        self.morning_routes()
        self.cp.itinerary.transit = DownTransit(self.transit)
        with self.assertRaises(TransitUnavailable):
            self.cp.itinerary.publish(self.simple_request())
        day = self.cp.itinerary.day_view(DAY)
        self.assertEqual(day["status"], "processing")
        # when communication recovers, the retry reaches the final result
        self.cp.itinerary.transit = self.transit
        result = self.cp.itinerary.publish(self.simple_request())
        self.assertEqual(result["status"], 201)

    def test_seat_conflict_is_final_and_old_state_untouched(self):
        self.add_route("R1", 1, [("A", None, T("07:00")), ("B", T("07:45"), None)])
        self.add_route("R2", 1, [("B", None, T("16:00")), ("A", T("16:45"), None)])

        class GrabSeat:
            """Books the only seat between the plan fetch and the group book."""

            def __init__(self, inner, svc):
                self.inner, self.svc = inner, svc
                self.done = False

            def __getattr__(self, name):
                return getattr(self.inner, name)

            def group_book(self, payload):
                if not self.done:
                    self.done = True
                    self.svc.create_booking(
                        {"op_id": "race", "route_id": "R1",
                         "from_seq": 0, "to_seq": 1})
                return self.inner.group_book(payload)

        self.cp.itinerary.transit = GrabSeat(self.transit, self.transit_svc)
        with self.assertRaises(Conflict) as ctx:
            self.cp.itinerary.publish(self.simple_request())
        self.assertEqual(ctx.exception.payload["code"], "SEAT_CONFLICT")
        # replaying the op reports the recorded conflict
        with self.assertRaises(Conflict) as ctx:
            self.cp.itinerary.publish(self.simple_request())
        self.assertEqual(ctx.exception.payload["code"], "SEAT_CONFLICT")
        # the ordinary booking stands; no group seats leaked
        active = self.transit_svc.list_bookings(status="booked")["bookings"]
        self.assertEqual(len(active), 1)
        self.assertIsNone(active[0]["grp"])


class TestReplan(ServiceBase):
    def publish_first(self):
        self.morning_routes()
        result = self.cp.itinerary.publish(self.simple_request())
        return result["body"]

    def test_booking_ids_follow_submission_order(self):
        # teachers submitted in non-alphabetical order: booking ids must still
        # land on the right legs (transit legs are submitted in request order)
        self.add_route("R1", 2, [("A", None, T("07:00")), ("B", T("07:45"), None)])
        self.add_route("R2", 2, [("B", None, T("16:00")), ("A", T("16:45"), None)])
        body = {
            "op_id": "ord-1", "date": DAY,
            "teachers": [
                IF.teacher_entry("T2", "A", T("06:30"), "A", T("18:00"),
                                 classes=[("B", T("08:30"), T("10:00"))]),
                IF.teacher_entry("T1", "A", T("06:30"), "A", T("18:00"),
                                 classes=[("B", T("08:30"), T("10:00"))]),
            ],
        }
        result = self.cp.itinerary.publish(body)
        self.assertEqual(result["status"], 201)
        plan = result["body"]
        transit_bookings = self.transit_svc.list_bookings(
            status="booked")["bookings"]
        by_id = {b["booking_id"]: b for b in transit_bookings}
        for teacher in plan["teachers"]:
            for leg in teacher["legs"]:
                self.assertEqual(by_id[leg["booking_id"]]["passenger"],
                                 teacher["teacher"])

    def test_zero_ride_plan_needs_no_transit_call(self):
        # the only class is at the teacher's origin school: no bus at all
        body = {
            "op_id": "zero-1", "date": DAY,
            "teachers": [IF.teacher_entry(
                "T1", "A", T("06:30"), "A", T("18:00"),
                classes=[("A", T("08:30"), T("10:00"))])],
        }
        result = self.cp.itinerary.publish(body)
        self.assertEqual(result["status"], 201)
        self.assertEqual(result["body"]["teachers"][0]["legs"], [])
        self.assertEqual(
            self.transit_svc.list_bookings(status="booked")["bookings"], [])
        # re-planning away from a zero-seat plan must not trip the transit
        # side over the never-created booking group
        self.morning_routes()
        replan = {
            "op_id": "zero-2", "date": DAY,
            "base_plan_id": result["body"]["plan_id"],
            "teachers": [IF.teacher_entry(
                "T1", "A", T("06:30"), "A", T("18:00"),
                classes=[("B", T("08:30"), T("10:00"))])],
        }
        result2 = self.cp.itinerary.replan(replan)
        self.assertEqual(result2["status"], 201)
        self.assertEqual(len(result2["body"]["teachers"][0]["legs"]), 2)

    def test_replan_to_zero_ride_plan_releases_old_seats(self):
        old = self.publish_first()
        body = {
            "op_id": "re-zero", "date": DAY, "base_plan_id": old["plan_id"],
            "teachers": [IF.teacher_entry(
                "T1", "A", T("06:30"), "A", T("18:00"),
                classes=[("A", T("08:30"), T("10:00"))])],
        }
        result = self.cp.itinerary.replan(body)
        self.assertEqual(result["status"], 201)
        self.assertEqual(result["body"]["teachers"][0]["legs"], [])
        # every seat of the old group was released
        self.assertEqual(
            self.transit_svc.list_bookings(status="booked")["bookings"], [])
        self.assertEqual(self.cp.itinerary.get_plan(old["plan_id"])["status"],
                         "superseded")

    def test_replan_swaps_plan_and_seats(self):
        old = self.publish_first()
        # new schedule: class at C instead of B
        self.add_route("R3", 2, [("A", None, T("07:10")), ("C", T("07:55"), None)])
        self.add_route("R4", 2, [("C", None, T("16:10")), ("A", T("17:00"), None)])
        body = {
            "op_id": "re-1", "date": DAY, "base_plan_id": old["plan_id"],
            "teachers": [IF.teacher_entry(
                "T1", "A", T("06:30"), "A", T("18:00"),
                classes=[("C", T("08:30"), T("10:00"))])],
        }
        result = self.cp.itinerary.replan(body)
        self.assertEqual(result["status"], 201)
        new = result["body"]
        self.assertEqual(new["base_plan_id"], old["plan_id"])
        self.assertEqual([l["route"] for l in new["teachers"][0]["legs"]],
                         ["R3", "R4"])
        # only the new group's seats remain booked
        active = self.transit_svc.list_bookings(status="booked")["bookings"]
        self.assertEqual({b["grp"] for b in active}, {new["group_id"]})
        self.assertEqual(len(active), 2)
        # the old plan is superseded; the day view shows the new plan
        self.assertEqual(self.cp.itinerary.get_plan(old["plan_id"])["status"],
                         "superseded")
        day = self.cp.itinerary.day_view(DAY)
        self.assertEqual(day["current_plan"]["plan_id"], new["plan_id"])

    def test_replan_reuses_old_plan_seats(self):
        # one seat only; the old plan uses it, and the new plan needs it too
        self.add_route("R1", 1, [("A", None, T("07:00")), ("B", T("07:45"), None)])
        self.add_route("R2", 1, [("B", None, T("16:00")), ("A", T("16:45"), None)])
        old = self.cp.itinerary.publish(self.simple_request())["body"]
        body = {
            "op_id": "re-1", "date": DAY, "base_plan_id": old["plan_id"],
            "teachers": [IF.teacher_entry(
                "T2", "A", T("06:30"), "A", T("18:00"),
                classes=[("B", T("10:30"), T("12:00"))])],
        }
        result = self.cp.itinerary.replan(body)
        self.assertEqual(result["status"], 201)
        self.assertEqual(result["body"]["teachers"][0]["teacher"], "T2")

    def test_replan_requires_current_base_plan(self):
        old = self.publish_first()
        body = {
            "op_id": "re-1", "date": DAY, "base_plan_id": "PL-9999",
            "teachers": [IF.teacher_entry("T1", "A", T("06:30"), "A", T("18:00"))],
        }
        with self.assertRaises(Conflict) as ctx:
            self.cp.itinerary.replan(body)
        self.assertEqual(ctx.exception.payload["code"], "BASE_PLAN_MISMATCH")
        self.assertEqual(ctx.exception.payload["current_plan_id"], old["plan_id"])

    def test_replan_without_published_plan_rejected(self):
        body = {
            "op_id": "re-1", "date": DAY, "base_plan_id": "PL-0001",
            "teachers": [IF.teacher_entry("T1", "A", T("06:30"), "A", T("18:00"))],
        }
        with self.assertRaises(Conflict) as ctx:
            self.cp.itinerary.replan(body)
        self.assertEqual(ctx.exception.payload["code"], "NO_BASE_PLAN")

    def test_failed_replan_keeps_old_plan_rideable(self):
        old = self.publish_first()
        # new schedule cannot be served: no route reaches D at all
        body = {
            "op_id": "re-1", "date": DAY, "base_plan_id": old["plan_id"],
            "teachers": [IF.teacher_entry(
                "T1", "A", T("06:30"), "A", T("18:00"),
                classes=[("C", T("08:30"), T("10:00"))])],
        }
        with self.assertRaises(NoFeasibleItinerary):
            self.cp.itinerary.replan(body)
        # the old plan is still published and its seats are still booked
        day = self.cp.itinerary.day_view(DAY)
        self.assertEqual(day["status"], "published")
        self.assertEqual(day["current_plan"]["plan_id"], old["plan_id"])
        active = self.transit_svc.list_bookings(status="booked")["bookings"]
        self.assertEqual({b["grp"] for b in active}, {old["group_id"]})


if __name__ == "__main__":
    unittest.main()
