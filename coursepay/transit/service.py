"""Transit (班车) business logic: routes, ordinary bookings, atomic groups.

Capacity is accounted per **segment**: a route with stops ``0..n-1`` has
segments ``(0,1)..(n-2,n-1)`` and a ride from stop ``i`` to stop ``j`` occupies
one (or ``seats``) seat on segments ``i..j-1``.  Seats are reusable on disjoint
segments, so a passenger getting off frees the seat for the next segment.

Group bookings are atomic: either every leg is booked or none is.  A group may
``supersede`` an earlier group — the old group's seats count as freed while
checking the new legs, and on success the old group is cancelled in the same
transaction.  This is what lets the education office re-plan a whole day
atomically: on success only the new seats remain booked, on refusal the old
itinerary stays fully usable, and no segment is ever oversold.

Every mutation carries a caller ``op_id``; an exact resend returns the stored
result and the same op_id with different content is rejected.  Refused
operations are not logged, so a failed op_id may be reused after retry.
"""

from __future__ import annotations

import json
import re

from .. import timeutil as tu
from ..clearing import fingerprint
from ..service import now


class TransitError(Exception):
    status = 400
    code = "BAD_REQUEST"

    def __init__(self, message, payload=None):
        super().__init__(message)
        self.payload = payload


class NotFound(TransitError):
    status = 404
    code = "NOT_FOUND"


class Conflict(TransitError):
    status = 409
    code = "CONFLICT"


def conflict(code, message, **extra):
    payload = {"error": message, "code": code}
    payload.update(extra)
    return Conflict(message, payload)


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _require(body, *fields):
    missing = [f for f in fields if body.get(f) in (None, "")]
    if missing:
        raise TransitError("missing: " + ", ".join(missing))


def _positive_int(value, field):
    if isinstance(value, bool) or not isinstance(value, int):
        raise TransitError(f"{field} must be an integer")
    if value <= 0:
        raise TransitError(f"{field} must be a positive integer")
    return value


def _day_window(date):
    if not isinstance(date, str) or not _DATE_RE.match(date):
        raise TransitError("date must be YYYY-MM-DD")
    try:
        start = tu.minute_of(date + "T00:00")
    except ValueError:
        raise TransitError(f"invalid date: {date}") from None
    return start, start + 24 * 60


class TransitService:
    def __init__(self, db):
        self.db = db

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _begin_op(conn, op_id, log_body):
        if not op_id:
            raise TransitError("op_id is required for every mutation")
        request_hash = fingerprint(log_body)
        row = conn.execute("SELECT * FROM op_log WHERE op_id=?", (op_id,)).fetchone()
        if row:
            if row["request_hash"] != request_hash:
                raise conflict("OP_ID_REUSED",
                               f"op_id {op_id} was already used with different content")
            stored = json.loads(row["result"])
            return stored["status"], stored["body"]
        conn.execute(
            "INSERT INTO op_log (op_id,request_hash,status,result,created_at) "
            "VALUES (?,?,0,'',?)", (op_id, request_hash, now()),
        )
        return None

    @staticmethod
    def _finish_op(conn, op_id, status, body):
        conn.execute(
            "UPDATE op_log SET status=?, result=? WHERE op_id=?",
            (status, json.dumps({"status": status, "body": body},
                                ensure_ascii=False, sort_keys=True), op_id),
        )

    def _next_id(self, conn, table, prefix):
        n = conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"] + 1
        new_id = f"{prefix}-{n:04d}"
        while conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (new_id,)).fetchone():
            n += 1
            new_id = f"{prefix}-{n:04d}"
        return new_id

    def _route_row(self, conn, route_id):
        row = conn.execute("SELECT * FROM routes WHERE id=?", (route_id,)).fetchone()
        if not row:
            raise NotFound(f"route {route_id} not found")
        return row

    def _stops(self, conn, route_id):
        rows = conn.execute(
            "SELECT seq, school, arrive_ts, depart_ts FROM route_stops "
            "WHERE route_id=? ORDER BY seq", (route_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _active_bookings(self, conn, route_id=None, grp=None, date=None):
        sql = ("SELECT b.* FROM bookings b JOIN routes r ON r.id = b.route_id "
               "WHERE b.status='booked'")
        args = []
        if route_id is not None:
            sql += " AND b.route_id=?"
            args.append(route_id)
        if grp is not None:
            sql += " AND b.grp=?"
            args.append(grp)
        if date is not None:
            sql += " AND r.date=?"
            args.append(date)
        sql += " ORDER BY b.created_at, b.id"
        return [dict(r) for r in conn.execute(sql, args).fetchall()]

    @staticmethod
    def _segment_loads(route, bookings, exclude_grp=None):
        """Current per-segment occupancy, optionally ignoring one group."""
        n_seg = len(route["stops"]) - 1
        loads = [0] * n_seg
        for b in bookings:
            if exclude_grp is not None and b["grp"] == exclude_grp:
                continue
            for seg in range(b["from_seq"], b["to_seq"]):
                loads[seg] += b["seats"]
        return loads

    # --------------------------------------------------------------- routes
    def create_route(self, body):
        _require(body, "route_id", "date", "seats", "stops")
        route_id = str(body["route_id"])
        date = body["date"]
        day0, day1 = _day_window(date)
        seats = _positive_int(body.get("seats"), "seats")
        stops_in = body["stops"]
        if not isinstance(stops_in, list) or len(stops_in) < 2:
            raise TransitError("stops must be a list of at least two stops")
        stops = []
        for i, raw in enumerate(stops_in):
            if not isinstance(raw, dict) or not raw.get("school"):
                raise TransitError(f"stop {i} needs a school")
            arrive = raw.get("arrive") or raw.get("depart")
            depart = raw.get("depart") or raw.get("arrive")
            if not arrive or not depart:
                raise TransitError(f"stop {i} needs arrive/depart times")
            try:
                a, d = tu.minute_of(arrive), tu.minute_of(depart)
            except ValueError as e:
                raise TransitError(str(e)) from None
            if a > d:
                raise TransitError(f"stop {i}: arrival is after departure")
            if not (day0 <= a <= day1 and day0 <= d <= day1):
                raise TransitError(f"stop {i} times must lie on {date}")
            stops.append({"seq": i, "school": str(raw["school"]),
                          "arrive_ts": tu.iso(a), "depart_ts": tu.iso(d)})
        for prev, cur in zip(stops, stops[1:]):
            if cur["arrive_ts"] < prev["depart_ts"]:
                raise TransitError("stop times must be non-decreasing along the route")
        with self.db.write() as conn:
            if conn.execute("SELECT 1 FROM routes WHERE id=?", (route_id,)).fetchone():
                raise conflict("ROUTE_EXISTS", f"route {route_id} already exists")
            conn.execute(
                "INSERT INTO routes (id,date,seats,created_at) VALUES (?,?,?,?)",
                (route_id, date, seats, now()),
            )
            for s in stops:
                conn.execute(
                    "INSERT INTO route_stops (route_id,seq,school,arrive_ts,depart_ts) "
                    "VALUES (?,?,?,?,?)",
                    (route_id, s["seq"], s["school"], s["arrive_ts"], s["depart_ts"]),
                )
        return 201, {"route_id": route_id, "date": date, "seats": seats, "stops": stops}

    def list_routes(self, date=None):
        with self.db.read() as conn:
            sql = "SELECT * FROM routes"
            args = []
            if date:
                sql += " WHERE date=?"
                args.append(date)
            sql += " ORDER BY id"
            rows = conn.execute(sql, args).fetchall()
            return {"routes": [self._route_payload(conn, r, with_bookings=False)
                               for r in rows]}

    def get_route(self, route_id):
        with self.db.read() as conn:
            row = self._route_row(conn, route_id)
            return self._route_payload(conn, row, with_bookings=True)

    def _route_payload(self, conn, row, with_bookings):
        stops = self._stops(conn, row["id"])
        payload = {
            "route_id": row["id"], "date": row["date"], "seats": row["seats"],
            "stops": stops,
        }
        if with_bookings:
            bookings = self._active_bookings(conn, route_id=row["id"])
            loads = self._segment_loads({"stops": stops}, bookings)
            payload["segments"] = [
                {"seq": i, "from_school": stops[i]["school"],
                 "to_school": stops[i + 1]["school"],
                 "depart": stops[i]["depart_ts"], "arrive": stops[i + 1]["arrive_ts"],
                 "booked_seats": loads[i], "free_seats": row["seats"] - loads[i]}
                for i in range(len(stops) - 1)
            ]
            payload["bookings"] = [self._booking_payload(b) for b in bookings]
        return payload

    # ------------------------------------------------------------- bookings
    @staticmethod
    def _booking_payload(b):
        return {
            "booking_id": b["id"], "grp": b["grp"], "route_id": b["route_id"],
            "from_seq": b["from_seq"], "to_seq": b["to_seq"], "seats": b["seats"],
            "passenger": b["passenger"], "status": b["status"],
            "created_at": b["created_at"], "cancelled_at": b["cancelled_at"],
        }

    def _resolve_stop(self, stops, body, seq_field, school_field):
        seq = body.get(seq_field)
        if seq is not None:
            if isinstance(seq, bool) or not isinstance(seq, int):
                raise TransitError(f"{seq_field} must be an integer stop index")
            if not 0 <= seq < len(stops):
                raise TransitError(f"{seq_field} {seq} out of range")
            return seq
        school = body.get(school_field)
        if school:
            hits = [s["seq"] for s in stops if s["school"] == school]
            if not hits:
                raise TransitError(f"route does not stop at {school}")
            if len(hits) > 1:
                raise TransitError(
                    f"{school} appears more than once on this route; use {seq_field}")
            return hits[0]
        raise TransitError(f"either {seq_field} or {school_field} is required")

    def create_booking(self, body):
        _require(body, "route_id")
        op_id = body.get("op_id")
        route_id = str(body["route_id"])
        seats = _positive_int(body.get("seats", 1), "seats")
        passenger = str(body.get("passenger", ""))
        with self.db.write() as conn:
            route = self._route_row(conn, route_id)
            stops = self._stops(conn, route_id)
            from_seq = self._resolve_stop(stops, body, "from_seq", "from_school")
            to_seq = self._resolve_stop(stops, body, "to_seq", "to_school")
            if from_seq >= to_seq:
                raise TransitError("to stop must come after from stop on the route")
            log_body = {"op": "book", "route_id": route_id, "from_seq": from_seq,
                        "to_seq": to_seq, "seats": seats, "passenger": passenger}
            prior = self._begin_op(conn, op_id, log_body)
            if prior is not None:
                return prior
            bookings = self._active_bookings(conn, route_id=route_id)
            loads = self._segment_loads({"stops": stops}, bookings)
            self._check_capacity(route, stops, loads,
                                 [{"from_seq": from_seq, "to_seq": to_seq,
                                   "seats": seats}])
            bid = self._next_id(conn, "bookings", "BK")
            conn.execute(
                "INSERT INTO bookings (id,grp,route_id,from_seq,to_seq,seats,"
                "passenger,status,created_at) VALUES (?,NULL,?,?,?,?,?,'booked',?)",
                (bid, route_id, from_seq, to_seq, seats, passenger, now()),
            )
            row = conn.execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
            result = {"booking": self._booking_payload(dict(row))}
            self._finish_op(conn, op_id, 201, result)
            return 201, result

    def cancel_booking(self, booking_id, body):
        op_id = body.get("op_id")
        with self.db.write() as conn:
            prior = self._begin_op(conn, op_id, {"op": "cancel_booking",
                                                 "booking_id": booking_id})
            if prior is not None:
                return prior
            row = conn.execute("SELECT * FROM bookings WHERE id=?",
                               (booking_id,)).fetchone()
            if not row:
                raise NotFound(f"booking {booking_id} not found")
            if row["grp"]:
                raise conflict("GROUP_BOOKING",
                               f"booking {booking_id} belongs to group {row['grp']}; "
                               "cancel the whole group instead")
            if row["status"] == "cancelled":
                raise conflict("ALREADY_CANCELLED",
                               f"booking {booking_id} is already cancelled")
            conn.execute(
                "UPDATE bookings SET status='cancelled', cancelled_at=? WHERE id=?",
                (now(), booking_id),
            )
            row = conn.execute("SELECT * FROM bookings WHERE id=?",
                               (booking_id,)).fetchone()
            result = {"booking": self._booking_payload(dict(row))}
            self._finish_op(conn, op_id, 200, result)
            return 200, result

    def get_booking(self, booking_id):
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM bookings WHERE id=?",
                               (booking_id,)).fetchone()
            if not row:
                raise NotFound(f"booking {booking_id} not found")
            return {"booking": self._booking_payload(dict(row))}

    def list_bookings(self, route_id=None, grp=None, status=None, date=None):
        with self.db.read() as conn:
            sql = ("SELECT b.* FROM bookings b JOIN routes r ON r.id = b.route_id "
                   "WHERE 1=1")
            args = []
            if route_id:
                sql += " AND b.route_id=?"
                args.append(route_id)
            if grp:
                sql += " AND b.grp=?"
                args.append(grp)
            if status:
                sql += " AND b.status=?"
                args.append(status)
            if date:
                sql += " AND r.date=?"
                args.append(date)
            sql += " ORDER BY b.created_at, b.id"
            rows = conn.execute(sql, args).fetchall()
            return {"bookings": [self._booking_payload(dict(r)) for r in rows]}

    # -------------------------------------------------------- group bookings
    @staticmethod
    def _check_capacity(route, stops, loads, new_legs):
        """Raise NO_SEAT if adding ``new_legs`` would oversell any segment."""
        seats = route["seats"]
        overflow = []
        for leg in new_legs:
            for seg in range(leg["from_seq"], leg["to_seq"]):
                loads[seg] += leg["seats"]
                if loads[seg] > seats:
                    overflow.append({
                        "route_id": route["id"], "segment": seg,
                        "from_school": stops[seg]["school"],
                        "to_school": stops[seg + 1]["school"],
                        "seats": seats, "needed": loads[seg],
                    })
        if overflow:
            raise conflict(
                "NO_SEAT",
                f"route {route['id']} does not have enough free seats on "
                f"{len(overflow)} segment(s)",
                segments=overflow,
            )

    def create_group_booking(self, body):
        _require(body, "group", "legs")
        op_id = body.get("op_id")
        group = str(body["group"])
        supersedes = body.get("supersedes")
        legs_in = body["legs"]
        if not isinstance(legs_in, list) or not legs_in:
            raise TransitError("legs must be a non-empty list")
        legs = []
        for i, raw in enumerate(legs_in):
            if not isinstance(raw, dict) or not raw.get("route_id"):
                raise TransitError(f"leg {i} needs a route_id")
            from_seq = raw.get("from_seq")
            to_seq = raw.get("to_seq")
            for name, value in (("from_seq", from_seq), ("to_seq", to_seq)):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise TransitError(f"leg {i}: {name} must be an integer stop index")
            seats = _positive_int(raw.get("seats", 1), f"leg {i} seats")
            legs.append({"route_id": str(raw["route_id"]), "from_seq": from_seq,
                         "to_seq": to_seq, "seats": seats,
                         "passenger": str(raw.get("passenger", ""))})
        log_body = {"op": "group_book", "group": group, "supersedes": supersedes,
                    "legs": legs}
        with self.db.write() as conn:
            prior = self._begin_op(conn, op_id, log_body)
            if prior is not None:
                return prior
            routes = {}
            for leg in legs:
                rid = leg["route_id"]
                if rid not in routes:
                    route = self._route_row(conn, rid)
                    routes[rid] = {"row": route, "stops": self._stops(conn, rid)}
                stops = routes[rid]["stops"]
                if not (0 <= leg["from_seq"] < leg["to_seq"] < len(stops)):
                    raise TransitError(
                        f"leg on route {rid} has out-of-range stop indexes")
            if supersedes is not None:
                known = conn.execute(
                    "SELECT 1 FROM bookings WHERE grp=? LIMIT 1", (supersedes,),
                ).fetchone()
                if not known:
                    raise NotFound(f"group {supersedes} not found")
            # Capacity: existing active bookings minus the superseded group,
            # plus the new legs, must fit every segment of every route.
            per_route_legs = {}
            for leg in legs:
                per_route_legs.setdefault(leg["route_id"], []).append(leg)
            for rid, route_legs in per_route_legs.items():
                route = routes[rid]
                bookings = self._active_bookings(conn, route_id=rid)
                loads = self._segment_loads(
                    {"stops": route["stops"]}, bookings, exclude_grp=supersedes)
                self._check_capacity(route["row"], route["stops"], loads, route_legs)
            cancelled = 0
            if supersedes is not None:
                cur = conn.execute(
                    "UPDATE bookings SET status='cancelled', cancelled_at=? "
                    "WHERE grp=? AND status='booked'", (now(), supersedes),
                )
                cancelled = cur.rowcount
            made = []
            for leg in legs:
                bid = self._next_id(conn, "bookings", "BK")
                conn.execute(
                    "INSERT INTO bookings (id,grp,route_id,from_seq,to_seq,seats,"
                    "passenger,status,created_at) VALUES (?,?,?,?,?,?,?,'booked',?)",
                    (bid, group, leg["route_id"], leg["from_seq"], leg["to_seq"],
                     leg["seats"], leg["passenger"], now()),
                )
                row = conn.execute("SELECT * FROM bookings WHERE id=?",
                                   (bid,)).fetchone()
                made.append(self._booking_payload(dict(row)))
            result = {
                "group": group,
                "bookings": made,
                "superseded": ({"group": supersedes, "cancelled_bookings": cancelled}
                               if supersedes is not None else None),
            }
            self._finish_op(conn, op_id, 201, result)
            return 201, result

    def cancel_group(self, group, body):
        op_id = body.get("op_id")
        with self.db.write() as conn:
            prior = self._begin_op(conn, op_id, {"op": "cancel_group",
                                                 "group": group})
            if prior is not None:
                return prior
            known = conn.execute("SELECT 1 FROM bookings WHERE grp=? LIMIT 1",
                                 (group,)).fetchone()
            if not known:
                raise NotFound(f"group {group} not found")
            active = conn.execute(
                "SELECT 1 FROM bookings WHERE grp=? AND status='booked' LIMIT 1",
                (group,)).fetchone()
            if not active:
                raise conflict("ALREADY_CANCELLED",
                               f"group {group} has no active bookings")
            cur = conn.execute(
                "UPDATE bookings SET status='cancelled', cancelled_at=? "
                "WHERE grp=? AND status='booked'", (now(), group),
            )
            result = {"group": group, "cancelled_bookings": cur.rowcount}
            self._finish_op(conn, op_id, 200, result)
            return 200, result

    def get_group(self, group):
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM bookings WHERE grp=? ORDER BY created_at, id",
                (group,),
            ).fetchall()
            if not rows:
                raise NotFound(f"group {group} not found")
            return {"group": group,
                    "bookings": [self._booking_payload(dict(r)) for r in rows]}
