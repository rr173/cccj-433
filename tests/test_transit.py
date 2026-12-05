"""Unit tests for the independent transit (班车) seat-booking service."""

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
from coursepay.transit.db import TransitDB
from coursepay.transit.service import Conflict, NotFound, TransitError, TransitService

DAY = IF.DAY


def stops_abc():
    """Route A→B→C, one hour legs."""
    return [("A", None, f"{DAY}T07:00"),
            ("B", f"{DAY}T08:00", f"{DAY}T08:05"),
            ("C", f"{DAY}T09:00", None)]


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "transit.db")
        self.svc = TransitService(TransitDB(self.path))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def add_route(self, rid="R1", seats=2, stops=None, date=DAY):
        status, body = self.svc.create_route(
            IF.route_body(rid, seats, stops or stops_abc(), date=date))
        self.assertEqual(status, 201)
        return body


class TestRoutes(Base):
    def test_create_and_get_route(self):
        self.add_route()
        route = self.svc.get_route("R1")
        self.assertEqual(route["seats"], 2)
        self.assertEqual([s["school"] for s in route["stops"]], ["A", "B", "C"])
        # first stop: arrive defaults to depart; last stop: depart = arrive
        self.assertEqual(route["stops"][0]["arrive_ts"], f"{DAY}T07:00")
        self.assertEqual(route["stops"][2]["depart_ts"], f"{DAY}T09:00")
        self.assertEqual(len(route["segments"]), 2)
        self.assertEqual(route["segments"][0]["free_seats"], 2)

    def test_route_validation(self):
        with self.assertRaises(TransitError):
            self.svc.create_route(IF.route_body("RX", 0, stops_abc()))
        with self.assertRaises(TransitError):
            self.svc.create_route(IF.route_body("RX", 2, [("A", None, "x")]))
        # times must be non-decreasing along the route
        bad = [("A", None, f"{DAY}T09:00"), ("B", f"{DAY}T08:00", None)]
        with self.assertRaises(TransitError):
            self.svc.create_route(IF.route_body("RX", 2, bad))
        # times must lie on the service day
        off = [("A", None, "2026-12-09T01:00"), ("B", "2026-12-09T02:00", None)]
        with self.assertRaises(TransitError):
            self.svc.create_route(IF.route_body("RX", 2, off))

    def test_duplicate_route_rejected(self):
        self.add_route()
        with self.assertRaises(Conflict):
            self.add_route()

    def test_list_routes_filters_by_date(self):
        self.add_route("R1")
        self.add_route("R2", stops=[("A", None, "2026-12-09T07:00"),
                                    ("B", "2026-12-09T08:00", None)],
                       date="2026-12-09")
        self.assertEqual(len(self.svc.list_routes()["routes"]), 2)
        day = self.svc.list_routes(date=DAY)["routes"]
        self.assertEqual([r["route_id"] for r in day], ["R1"])


class TestOrdinaryBookings(Base):
    def test_segment_capacity_and_seat_reuse(self):
        self.add_route(seats=1)
        # A→B occupies segment 0 only
        status, b1 = self.svc.create_booking({
            "op_id": "b1", "route_id": "R1", "from_school": "A", "to_school": "B"})
        self.assertEqual(status, 201)
        # same segment again: full
        with self.assertRaises(Conflict) as ctx:
            self.svc.create_booking({
                "op_id": "b2", "route_id": "R1", "from_school": "A", "to_school": "B"})
        self.assertEqual(ctx.exception.payload["code"], "NO_SEAT")
        # but B→C reuses the freed seat on segment 1
        status, b3 = self.svc.create_booking({
            "op_id": "b3", "route_id": "R1", "from_school": "B", "to_school": "C"})
        self.assertEqual(status, 201)
        # A→C needs both segments: segment 0 is full
        with self.assertRaises(Conflict):
            self.svc.create_booking({
                "op_id": "b4", "route_id": "R1", "from_school": "A", "to_school": "C"})
        route = self.svc.get_route("R1")
        self.assertEqual([s["booked_seats"] for s in route["segments"]], [1, 1])

    def test_cancel_frees_seat_and_is_idempotent(self):
        self.add_route(seats=1)
        _, b1 = self.svc.create_booking({
            "op_id": "b1", "route_id": "R1", "from_seq": 0, "to_seq": 2})
        bid = b1["booking"]["booking_id"]
        status, cancelled = self.svc.cancel_booking(bid, {"op_id": "c1"})
        self.assertEqual((status, cancelled["booking"]["status"]), (200, "cancelled"))
        # replaying the cancel op returns the stored result
        status, again = self.svc.cancel_booking(bid, {"op_id": "c1"})
        self.assertEqual(again, cancelled)
        # the seat is free again
        status, _ = self.svc.create_booking({
            "op_id": "b2", "route_id": "R1", "from_seq": 0, "to_seq": 2})
        self.assertEqual(status, 201)
        # a fresh op cancelling the same booking conflicts
        with self.assertRaises(Conflict) as ctx:
            self.svc.cancel_booking(bid, {"op_id": "c2"})
        self.assertEqual(ctx.exception.payload["code"], "ALREADY_CANCELLED")

    def test_op_id_reuse_with_different_content_rejected(self):
        self.add_route()
        self.svc.create_booking({
            "op_id": "b1", "route_id": "R1", "from_seq": 0, "to_seq": 1})
        with self.assertRaises(Conflict) as ctx:
            self.svc.create_booking({
                "op_id": "b1", "route_id": "R1", "from_seq": 0, "to_seq": 2})
        self.assertEqual(ctx.exception.payload["code"], "OP_ID_REUSED")

    def test_failed_op_id_can_be_reused_after_retry(self):
        self.add_route(seats=1)
        self.svc.create_booking({
            "op_id": "taken", "route_id": "R1", "from_seq": 0, "to_seq": 2})
        with self.assertRaises(Conflict):
            self.svc.create_booking({
                "op_id": "retry", "route_id": "R1", "from_seq": 0, "to_seq": 2})
        self.svc.cancel_booking("BK-0001", {"op_id": "cancel"})
        # the failed op was never logged; the same op_id now succeeds
        status, _ = self.svc.create_booking({
            "op_id": "retry", "route_id": "R1", "from_seq": 0, "to_seq": 2})
        self.assertEqual(status, 201)


class TestGroupBookings(Base):
    def legs(self):
        return [
            {"route_id": "R1", "from_seq": 0, "to_seq": 1, "passenger": "T1"},
            {"route_id": "R1", "from_seq": 1, "to_seq": 2, "passenger": "T2"},
        ]

    def test_group_booking_is_atomic(self):
        self.add_route(seats=1)
        legs = self.legs() + [{"route_id": "R1", "from_seq": 0, "to_seq": 1,
                               "passenger": "T3"}]  # segment 0 would need 2 seats
        with self.assertRaises(Conflict) as ctx:
            self.svc.create_group_booking(
                {"op_id": "g1", "group": "G1", "legs": legs})
        self.assertEqual(ctx.exception.payload["code"], "NO_SEAT")
        # nothing was booked
        self.assertEqual(self.svc.list_bookings(status="booked")["bookings"], [])

    def test_group_booking_and_replay(self):
        self.add_route(seats=1)
        status, body = self.svc.create_group_booking(
            {"op_id": "g1", "group": "G1", "legs": self.legs()})
        self.assertEqual(status, 201)
        self.assertEqual(len(body["bookings"]), 2)
        # exact replay returns the stored result without double booking
        status2, body2 = self.svc.create_group_booking(
            {"op_id": "g1", "group": "G1", "legs": self.legs()})
        self.assertEqual((status2, body2), (status, body))
        self.assertEqual(len(self.svc.list_bookings(status="booked")["bookings"]), 2)
        # same op_id, different content
        with self.assertRaises(Conflict):
            self.svc.create_group_booking(
                {"op_id": "g1", "group": "G2", "legs": self.legs()})

    def test_supersede_swaps_atomically(self):
        self.add_route(seats=1)
        self.svc.create_group_booking(
            {"op_id": "g1", "group": "G1",
             "legs": [{"route_id": "R1", "from_seq": 0, "to_seq": 1}]})
        # G2 needs segment 0 too: it fits only because G1's seat is freed
        status, body = self.svc.create_group_booking(
            {"op_id": "g2", "group": "G2", "supersedes": "G1",
             "legs": [{"route_id": "R1", "from_seq": 0, "to_seq": 2}]})
        self.assertEqual(status, 201)
        self.assertEqual(body["superseded"],
                         {"group": "G1", "cancelled_bookings": 1})
        active = self.svc.list_bookings(status="booked")["bookings"]
        self.assertEqual({b["grp"] for b in active}, {"G2"})
        route = self.svc.get_route("R1")
        self.assertEqual([s["booked_seats"] for s in route["segments"]], [1, 1])

    def test_failed_supersede_keeps_old_group(self):
        self.add_route(seats=1)
        self.svc.create_group_booking(
            {"op_id": "g1", "group": "G1",
             "legs": [{"route_id": "R1", "from_seq": 0, "to_seq": 1}]})
        # an ordinary booking takes segment 1
        self.svc.create_booking(
            {"op_id": "p1", "route_id": "R1", "from_seq": 1, "to_seq": 2})
        # G2 wants both segments: segment 1 is full even with G1 freed
        with self.assertRaises(Conflict) as ctx:
            self.svc.create_group_booking(
                {"op_id": "g2", "group": "G2", "supersedes": "G1",
                 "legs": [{"route_id": "R1", "from_seq": 0, "to_seq": 2}]})
        self.assertEqual(ctx.exception.payload["code"], "NO_SEAT")
        # G1 remains fully booked
        active = self.svc.list_bookings(status="booked")["bookings"]
        self.assertEqual({b["grp"] for b in active}, {"G1", None})

    def test_supersede_unknown_group_404(self):
        self.add_route()
        with self.assertRaises(NotFound):
            self.svc.create_group_booking(
                {"op_id": "g2", "group": "G2", "supersedes": "GONE",
                 "legs": [{"route_id": "R1", "from_seq": 0, "to_seq": 1}]})

    def test_cancel_group(self):
        self.add_route()
        self.svc.create_group_booking(
            {"op_id": "g1", "group": "G1", "legs": self.legs()})
        status, body = self.svc.cancel_group("G1", {"op_id": "cg"})
        self.assertEqual((status, body["cancelled_bookings"]), (200, 2))
        self.assertEqual(self.svc.list_bookings(status="booked")["bookings"], [])
        # the group is fully cancelled: a fresh cancel op conflicts
        with self.assertRaises(Conflict) as ctx:
            self.svc.cancel_group("G1", {"op_id": "cg2"})
        self.assertEqual(ctx.exception.payload["code"], "ALREADY_CANCELLED")
        # an unknown group is a 404
        with self.assertRaises(NotFound):
            self.svc.cancel_group("GONE", {"op_id": "cg3"})

    def test_grouped_booking_not_cancellable_individually(self):
        self.add_route()
        _, body = self.svc.create_group_booking(
            {"op_id": "g1", "group": "G1", "legs": self.legs()})
        bid = body["bookings"][0]["booking_id"]
        with self.assertRaises(Conflict) as ctx:
            self.svc.cancel_booking(bid, {"op_id": "c1"})
        self.assertEqual(ctx.exception.payload["code"], "GROUP_BOOKING")


class TestPersistence(Base):
    def test_state_and_op_log_survive_restart(self):
        self.add_route(seats=1)
        _, body = self.svc.create_group_booking(
            {"op_id": "g1", "group": "G1", "legs": [
                {"route_id": "R1", "from_seq": 0, "to_seq": 2}]})
        # simulate a process restart on the same database file
        reopened = TransitService(TransitDB(self.path))
        route = reopened.get_route("R1")
        self.assertEqual([s["booked_seats"] for s in route["segments"]], [1, 1])
        # the op log survived: replaying the group booking returns the original
        _, body2 = reopened.create_group_booking(
            {"op_id": "g1", "group": "G1", "legs": [
                {"route_id": "R1", "from_seq": 0, "to_seq": 2}]})
        self.assertEqual(body2, body)
        self.assertEqual(
            len(reopened.list_bookings(status="booked")["bookings"]), 1)


class TestConcurrency(Base):
    def test_parallel_bookings_never_oversell(self):
        self.add_route(seats=1)
        results = []

        def book(i):
            try:
                self.svc.create_booking({
                    "op_id": f"c{i}", "route_id": "R1", "from_seq": 0, "to_seq": 2})
                results.append(("ok", i))
            except Conflict:
                results.append(("conflict", i))

        threads = [threading.Thread(target=book, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([r[0] for r in results].count("ok"), 1)
        route = self.svc.get_route("R1")
        self.assertEqual([s["booked_seats"] for s in route["segments"]], [1, 1])


if __name__ == "__main__":
    unittest.main()
