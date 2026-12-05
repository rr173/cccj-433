"""县教务整日行程服务：为巡回教师排整日行程并在交通端订座后发布。

教务提交已有教师、各人的出发/返回地点及时间限制、以及按学校和时间排好的
课堂。本模块为全部教师找到能准时到课的整日行程（可候车、同校换乘，乘车不
占用授课时间），在交通端**原子订到所有座位**后发布；无法满足时报告无可行
行程，座位被并发抢占时报告订座冲突。

恢复模型（两端都可能重启、交通端可能已办妥而答复丢失）：

* 每个发布/换程操作带 ``op_id``，落库状态机为
  ``booking → published | failed``；``booking`` 即「处理中」。
* 行程方案（每位教师的乘车段）在呼叫交通端**之前**落库，交通端操作号由
  教务操作号确定性派生。崩溃后用原 ``op_id`` 重试：若方案已定，用**同一份
  方案**重发同一个交通端操作号——交通端幂等返回原结果，教务据此完成本次
  发布/换程；若方案尚未落库，则重新规划（此刻交通端不可能已订座）。
* 某日存在「处理中」操作时，当日行程查询显示处理中，并暂停当日其他发布或
  换程（409 ``PLAN_PENDING``）。
* 换程通过交通端的原子 supersede 完成：原方案座位计入本次换程可用余位，
  成功后只保留新行程座位，确定失败时原行程仍可乘坐，任何区段都不超售。

课表是已排定的输入：本功能不生成借调、上课事实或课酬单。
"""

from __future__ import annotations

import json
import re

from . import timeutil as tu
from .clearing import fingerprint
from .service import Conflict, NotFound, SettlementError, now
from .transit_client import TransitClient, TransitDown, TransitErrorResponse

# ------------------------------------------------------------------ errors
class NoFeasibleItinerary(SettlementError):
    status = 422
    code = "NO_FEASIBLE_ITINERARY"


class TransitUnavailable(SettlementError):
    status = 503
    code = "TRANSIT_UNAVAILABLE"


def _conflict(code, message, **extra):
    payload = {"error": message, "code": code}
    payload.update(extra)
    err = Conflict(message)
    err.payload = payload
    return err


# --------------------------------------------------------------- constants
MAX_LEGS_PER_JOURNEY = 6        # 每段行程最多换乘段数
JOURNEY_CANDIDATES = 12         # 每段行程保留的候选路径数
JOURNEY_EXPANSIONS = 4000       # 每段行程搜索扩展上限
TEACHER_ASSIGNMENTS = 30        # 每位教师保留的整日方案数
GLOBAL_EXPANSIONS = 20000       # 全组搜索扩展上限

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# =================================================================== planner
class _Network:
    """Ride options indexed by boarding school, over the remaining seats."""

    def __init__(self, routes, remaining):
        self.routes = {r["id"]: r for r in routes}
        self.remaining = remaining
        self.boardings = {}
        for r in routes:
            for stop in r["stops"][:-1]:  # cannot board at the final stop
                self.boardings.setdefault(stop["school"], []).append(
                    (stop["depart"], r["id"], stop["seq"]))
        for lst in self.boardings.values():
            lst.sort()

    def ride_options(self, school, t, blocked, visited):
        """Rides boarding at ``school`` no earlier than ``t``, best first.

        ``blocked`` are the teacher's class intervals (rides may not overlap
        teaching time); ``visited`` are schools already on the path (alighting
        there again would be a useless loop — waiting dominates it).
        """
        out = []
        for depart, rid, seq in self.boardings.get(school, ()):
            if depart < t:
                continue
            stops = self.routes[rid]["stops"]
            for j in range(seq + 1, len(stops)):
                arrive = stops[j]["arrive"]
                if any(self.remaining.get((rid, s), 0) <= 0
                       for s in range(seq, j)):
                    break  # longer rides only add segments
                if any(depart < b1 and b0 < arrive for b0, b1 in blocked):
                    break  # longer rides overlap the class even more
                if stops[j]["school"] in visited:
                    continue
                out.append((arrive, {
                    "route": rid, "from_seq": seq, "to_seq": j,
                    "from_school": school, "to_school": stops[j]["school"],
                    "depart": depart, "arrive": arrive,
                }))
        out.sort(key=lambda x: (x[0], x[1]["route"], x[1]["to_seq"]))
        return out


def _journey_candidates(net, start_school, release, target_school, deadline,
                        blocked):
    """Up to JOURNEY_CANDIDATES paths from (start, release) to (target, <=deadline).

    Same-school journeys need no bus at all: the teacher waits in place and an
    arrival exactly at the deadline connects (「到站和下一项开始时间相等可以衔接」).
    """
    if start_school == target_school:
        return [[]] if release <= deadline else []
    results = []
    expansions = [0]

    def dfs(school, t, path, visited):
        if len(results) >= JOURNEY_CANDIDATES or expansions[0] >= JOURNEY_EXPANSIONS:
            return
        for arrive, leg in net.ride_options(school, t, blocked, visited):
            if arrive > deadline:
                break  # options are sorted by arrival time
            expansions[0] += 1
            new_path = path + [leg]
            if leg["to_school"] == target_school:
                results.append(new_path)
                if len(results) >= JOURNEY_CANDIDATES:
                    return
            elif len(new_path) < MAX_LEGS_PER_JOURNEY:
                dfs(leg["to_school"], arrive, new_path, visited | {leg["to_school"]})

    dfs(start_school, release, [], {start_school})
    results.sort(key=lambda p: (p[-1]["arrive"], len(p),
                                [(l["route"], l["from_seq"], l["to_seq"]) for l in p]))
    return results


def _teacher_journeys(teacher):
    """Anchor chain: origin → class₁ → … → classₙ → destination.

    Each journey is (start school, release time, target school, deadline):
    the teacher may leave once released (ready time or class end) and must be
    at the target by the deadline (class start or latest return time).
    """
    anchors = [(teacher["origin"]["school"], teacher["origin"]["ready"], None)]
    for c in teacher["classes"]:
        anchors.append((c["school"], c["start"], c["end"]))
    anchors.append((teacher["destination"]["school"],
                    teacher["destination"]["latest"], None))
    journeys = []
    for (school, at, end), (next_school, deadline, _2) in zip(anchors, anchors[1:]):
        release = end if end is not None else at
        journeys.append((school, release, next_school, deadline))
    return journeys


def _teacher_assignments(net, teacher, loads, budget):
    """Yield complete day assignments (lists of legs) for one teacher."""
    journeys = _teacher_journeys(teacher)
    blocked = [(c["start"], c["end"]) for c in teacher["classes"]]
    cand_lists = []
    for start, release, target, deadline in journeys:
        cands = _journey_candidates(net, start, release, target, deadline, blocked)
        if not cands:
            return
        cand_lists.append(cands)
    yielded = [0]

    def fits(cand):
        return all(loads.get((l["route"], s), 0) > 0
                   for l in cand for s in range(l["from_seq"], l["to_seq"]))

    def place(cand, delta):
        for l in cand:
            for s in range(l["from_seq"], l["to_seq"]):
                loads[(l["route"], s)] = loads.get((l["route"], s), 0) + delta

    def rec(ji, placed):
        if ji == len(cand_lists):
            yielded[0] += 1
            yield list(placed)
            return
        for cand in cand_lists[ji]:
            if yielded[0] >= TEACHER_ASSIGNMENTS or budget[0] <= 0:
                return
            if not fits(cand):
                continue
            place(cand, -1)
            budget[0] -= 1
            yield from rec(ji + 1, placed + cand)
            place(cand, +1)

    yield from rec(0, [])


def plan_day(routes, bookings, teachers, exclude_group=None):
    """Find one feasible seat assignment covering every submitted teacher.

    ``routes``/``bookings`` come from the transit side (minute-converted);
    ``exclude_group`` seats count as free (the superseded plan of a re-plan).
    Returns ``{teacher_id: [legs]}`` or ``None`` when no feasible itinerary
    exists under the remaining seats shared with all other bookings.
    """
    remaining = {}
    for r in routes:
        for seg in range(len(r["stops"]) - 1):
            remaining[(r["id"], seg)] = r["seats"]
    for b in bookings:
        if b.get("status", "booked") != "booked":
            continue
        if exclude_group is not None and b.get("grp") == exclude_group:
            continue
        for s in range(b["from_seq"], b["to_seq"]):
            remaining[(b["route_id"], s)] = \
                remaining.get((b["route_id"], s), 0) - b["seats"]
    net = _Network(routes, remaining)
    loads = dict(remaining)
    budget = [GLOBAL_EXPANSIONS]
    solution = {}

    def rec(ti):
        if ti == len(teachers):
            return True
        teacher = teachers[ti]
        for assignment in _teacher_assignments(net, teacher, loads, budget):
            if budget[0] <= 0:
                return False
            solution[teacher["teacher"]] = assignment
            if rec(ti + 1):
                return True
            solution.pop(teacher["teacher"], None)
        return False

    if not rec(0):
        return None
    return solution


# =================================================================== service
class ItineraryService:
    def __init__(self, db, transit_url=None, transit_client=None):
        self.db = db
        if transit_client is not None:
            self.transit = transit_client
        elif transit_url:
            self.transit = TransitClient(transit_url)
        else:
            self.transit = None

    # --------------------------------------------------------- validation
    def _validate(self, kind, body):
        if not isinstance(body, dict):
            raise SettlementError("request body must be a JSON object")
        op_id = body.get("op_id")
        if not op_id:
            raise SettlementError("op_id is required for every mutation")
        date = body.get("date")
        if not isinstance(date, str) or not _DATE_RE.match(date):
            raise SettlementError("date must be YYYY-MM-DD")
        try:
            day0 = tu.minute_of(date + "T00:00")
        except ValueError:
            raise SettlementError(f"invalid date: {date}") from None
        day1 = day0 + 24 * 60
        base_plan_id = None
        if kind == "replan":
            base_plan_id = body.get("base_plan_id")
            if not base_plan_id:
                raise SettlementError("base_plan_id is required for a re-plan")
        teachers_in = body.get("teachers")
        if not isinstance(teachers_in, list) or not teachers_in:
            raise SettlementError("teachers must be a non-empty list")

        def ts(value, field):
            if not isinstance(value, str) or not value:
                raise SettlementError(f"{field} must be an ISO-8601 timestamp")
            try:
                minute = tu.minute_of(value)
            except ValueError as e:
                raise SettlementError(str(e)) from None
            if not (day0 <= minute <= day1):
                raise SettlementError(
                    f"{field} must lie on {date}: only same-day business is handled")
            return minute

        with self.db.read() as conn:
            known_teachers = {r["id"] for r in conn.execute("SELECT id FROM teachers")}
            known_schools = {r["id"] for r in conn.execute("SELECT id FROM schools")}

        teachers, seen = [], set()
        for i, entry in enumerate(teachers_in):
            if not isinstance(entry, dict):
                raise SettlementError(f"teacher entry {i} must be an object")
            tid = entry.get("teacher")
            if not tid:
                raise SettlementError(f"teacher entry {i} needs a teacher id")
            if tid in seen:
                raise SettlementError(f"teacher {tid} is listed more than once")
            seen.add(tid)
            if tid not in known_teachers:
                raise SettlementError(f"teacher {tid} is not registered")
            origin = entry.get("origin") or {}
            destination = entry.get("destination") or {}
            for label, node, time_field in (
                    ("origin", origin, "ready_at"),
                    ("destination", destination, "latest_arrival")):
                if not node.get("school"):
                    raise SettlementError(f"teacher {tid}: {label} needs a school")
                if node["school"] not in known_schools:
                    raise SettlementError(
                        f"teacher {tid}: unknown {label} school {node['school']}")
                if not node.get(time_field):
                    raise SettlementError(f"teacher {tid}: {label} needs {time_field}")
            ready = ts(origin["ready_at"], f"teacher {tid} origin.ready_at")
            latest = ts(destination["latest_arrival"],
                        f"teacher {tid} destination.latest_arrival")
            if ready > latest:
                raise SettlementError(
                    f"teacher {tid}: ready_at is after latest_arrival")
            classes = []
            for c in entry.get("classes") or []:
                school = c.get("school")
                if school not in known_schools:
                    raise SettlementError(
                        f"teacher {tid}: unknown class school {school}")
                start = ts(c.get("start"), f"teacher {tid} class start")
                end = ts(c.get("end"), f"teacher {tid} class end")
                if end <= start:
                    raise SettlementError(f"teacher {tid}: empty class interval")
                classes.append({"school": school, "start": start, "end": end})
            classes.sort(key=lambda c: (c["start"], c["end"], c["school"]))
            for prev, cur in zip(classes, classes[1:]):
                if cur["start"] < prev["end"]:
                    raise SettlementError(
                        f"teacher {tid}: classes overlap each other")
            teachers.append({
                "teacher": tid,
                "origin": {"school": origin["school"], "ready": ready},
                "destination": {"school": destination["school"], "latest": latest},
                "classes": classes,
            })
        return {"op_id": str(op_id), "kind": kind, "date": date,
                "base_plan_id": base_plan_id, "teachers": teachers}

    # ------------------------------------------------------------- op rows
    @staticmethod
    def _op_row(conn, op_id):
        row = conn.execute("SELECT * FROM itinerary_ops WHERE op_id=?",
                           (op_id,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _request_hash(request):
        return fingerprint({k: v for k, v in request.items() if k != "op_id"})

    def _gate(self, conn, request):
        """Day-level admission control for a fresh publish/re-plan."""
        date = request["date"]
        pending = [r["op_id"] for r in conn.execute(
            "SELECT op_id FROM itinerary_ops WHERE date=? AND status='booking' "
            "ORDER BY created_at, op_id", (date,))]
        if pending:
            raise _conflict(
                "PLAN_PENDING",
                f"another itinerary operation is still processing for {date}; "
                "retry it with its original op_id before starting a new one",
                pending_ops=pending)
        published = conn.execute(
            "SELECT id, group_id FROM itinerary_plans "
            "WHERE date=? AND status='published'", (date,)).fetchone()
        if request["kind"] == "publish":
            if published:
                raise _conflict(
                    "ALREADY_PUBLISHED",
                    f"a plan is already published for {date}; "
                    "submit a re-plan against it instead",
                    current_plan_id=published["id"])
        else:
            if not published:
                raise _conflict(
                    "NO_BASE_PLAN",
                    f"no published plan exists for {date} to re-plan from")
            if published["id"] != request["base_plan_id"]:
                raise _conflict(
                    "BASE_PLAN_MISMATCH",
                    f"plan {request['base_plan_id']} is not the currently "
                    f"published plan for {date}",
                    current_plan_id=published["id"])

    def _new_plan_id(self, conn):
        n = conn.execute("SELECT COUNT(*) c FROM itinerary_plans").fetchone()["c"] + 1
        plan_id = f"PL-{n:04d}"
        while conn.execute("SELECT 1 FROM itinerary_plans WHERE id=?",
                           (plan_id,)).fetchone():
            n += 1
            plan_id = f"PL-{n:04d}"
        return plan_id

    # -------------------------------------------------------------- phases
    def _require_transit(self):
        if self.transit is None:
            raise TransitUnavailable(
                "transit service is not configured on this coursepay process")
        return self.transit

    def _compute_plan(self, request):
        """Fetch transit state and solve the day; raises NoFeasibleItinerary."""
        transit = self._require_transit()
        date = request["date"]
        try:
            routes_raw = transit.get_routes(date)
            bookings = transit.get_bookings(date)
        except TransitDown as e:
            raise TransitUnavailable(
                f"cannot reach the transit service to plan {date}: {e}") from None
        except TransitErrorResponse as e:
            raise _conflict("TRANSIT_REJECTED",
                            f"transit refused the availability query: {e}")
        exclude_group = None
        if request["kind"] == "replan":
            with self.db.read() as conn:
                published = conn.execute(
                    "SELECT group_id FROM itinerary_plans "
                    "WHERE date=? AND status='published'", (date,)).fetchone()
            exclude_group = published["group_id"] if published else None
        routes = [{
            "id": r["route_id"], "seats": r["seats"],
            "stops": [{"seq": s["seq"], "school": s["school"],
                       "arrive": tu.minute_of(s["arrive_ts"]),
                       "depart": tu.minute_of(s["depart_ts"])}
                      for s in r["stops"]],
        } for r in routes_raw]
        solution = plan_day(routes, bookings, request["teachers"],
                            exclude_group=exclude_group)
        if solution is None:
            raise NoFeasibleItinerary(
                f"no feasible itinerary covers all {len(request['teachers'])} "
                f"teacher(s) on {date} with the remaining transit seats")
        return solution

    @staticmethod
    def _plan_teachers(request, solution, booking_ids=None):
        """Render the per-teacher plan payload (ISO times, class schedule)."""
        out = []
        idx = 0
        for t in request["teachers"]:
            legs = []
            for leg in solution[t["teacher"]]:
                entry = {
                    "route": leg["route"],
                    "from_school": leg["from_school"],
                    "to_school": leg["to_school"],
                    "board_seq": leg["from_seq"],
                    "alight_seq": leg["to_seq"],
                    "depart": tu.iso(leg["depart"]),
                    "arrive": tu.iso(leg["arrive"]),
                }
                if booking_ids is not None:
                    entry["booking_id"] = booking_ids[idx]
                idx += 1
                legs.append(entry)
            out.append({
                "teacher": t["teacher"],
                "origin": {"school": t["origin"]["school"],
                           "ready_at": tu.iso(t["origin"]["ready"])},
                "destination": {"school": t["destination"]["school"],
                                "latest_arrival": tu.iso(t["destination"]["latest"])},
                "classes": [{"school": c["school"], "start": tu.iso(c["start"]),
                             "end": tu.iso(c["end"])} for c in t["classes"]],
                "legs": legs,
            })
        return out

    def _store_solution(self, conn, op, request, solution):
        """Persist the computed plan before any transit call (crash point)."""
        plan_id = self._new_plan_id(conn)
        group_id = f"GRP-{plan_id}"
        supersedes_group = None
        base_plan_id = None
        if request["kind"] == "replan":
            published = conn.execute(
                "SELECT id, group_id, plan_json FROM itinerary_plans "
                "WHERE date=? AND status='published'", (request["date"],)).fetchone()
            base_plan_id = published["id"]
            old_doc = json.loads(published["plan_json"])
            old_legs = sum(len(t["legs"]) for t in old_doc["teachers"])
            if old_legs > 0:
                # the old plan actually holds transit seats to swap out
                supersedes_group = published["group_id"]
        plan_teachers = self._plan_teachers(request, solution)
        plan_doc = {
            "plan_id": plan_id, "date": request["date"], "kind": request["kind"],
            "op_id": op["op_id"], "group_id": group_id,
            "base_plan_id": base_plan_id,
            "teachers": plan_teachers,
        }
        conn.execute(
            "INSERT INTO itinerary_plans (id,date,op_id,kind,status,base_plan_id,"
            "group_id,plan_json,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (plan_id, request["date"], op["op_id"], request["kind"], "booking",
             base_plan_id, group_id,
             json.dumps(plan_doc, ensure_ascii=False, sort_keys=True), now()),
        )
        conn.execute(
            "UPDATE itinerary_ops SET plan_id=?, group_id=?, transit_op_id=?, "
            "supersedes_group=?, legs_json=?, updated_at=? WHERE op_id=?",
            (plan_id, group_id, f"cp-itinerary-{op['op_id']}", supersedes_group,
             json.dumps(solution, ensure_ascii=False, sort_keys=True), now(),
             op["op_id"]),
        )
        return plan_id

    def _finalize_failure(self, op_id, code, payload):
        with self.db.write() as conn:
            op = self._op_row(conn, op_id)
            if not op or op["status"] != "booking":
                return  # a concurrent driver already finished this op
            conn.execute(
                "UPDATE itinerary_ops SET status='failed', error_code=?, "
                "error_json=?, updated_at=? WHERE op_id=?",
                (code, json.dumps(payload, ensure_ascii=False, sort_keys=True),
                 now(), op_id),
            )
            if op["plan_id"]:
                conn.execute(
                    "UPDATE itinerary_plans SET status='failed' WHERE id=? "
                    "AND status='booking'", (op["plan_id"],),
                )

    def _finalize_success(self, op_id, transit_resp):
        with self.db.write() as conn:
            op = self._op_row(conn, op_id)
            if not op or op["status"] != "booking":
                return self._op_result(self._op_row(conn, op_id))
            request = json.loads(op["request_json"])
            solution = json.loads(op["legs_json"])
            booking_ids = [b["booking_id"] for b in transit_resp["bookings"]]
            plan_teachers = self._plan_teachers(request, solution,
                                                booking_ids=booking_ids)
            plan_doc = {
                "plan_id": op["plan_id"], "date": op["date"], "kind": op["kind"],
                "op_id": op_id, "group_id": op["group_id"],
                "base_plan_id": None, "teachers": plan_teachers,
            }
            if op["kind"] == "replan":
                base = conn.execute(
                    "SELECT id FROM itinerary_plans WHERE date=? AND "
                    "status='published'", (op["date"],)).fetchone()
                plan_doc["base_plan_id"] = base["id"] if base else None
                conn.execute(
                    "UPDATE itinerary_plans SET status='superseded', superseded_at=? "
                    "WHERE date=? AND status='published'", (now(), op["date"]),
                )
            conn.execute(
                "UPDATE itinerary_plans SET status='published', published_at=?, "
                "plan_json=? WHERE id=?",
                (now(), json.dumps(plan_doc, ensure_ascii=False, sort_keys=True),
                 op["plan_id"]),
            )
            result = dict(plan_doc)
            result["status"] = "published"
            result["transit"] = {
                "group": transit_resp["group"],
                "bookings": [b["booking_id"] for b in transit_resp["bookings"]],
                "superseded": transit_resp.get("superseded"),
            }
            conn.execute(
                "UPDATE itinerary_ops SET status='published', result_json=?, "
                "updated_at=? WHERE op_id=?",
                (json.dumps(result, ensure_ascii=False, sort_keys=True), now(), op_id),
            )
            return {"status": 201, "body": result}

    def _drive(self, op):
        """Issue the stored transit group booking and record the outcome."""
        transit = self._require_transit()
        request = json.loads(op["request_json"])
        solution = json.loads(op["legs_json"])
        legs = []
        for teacher in request["teachers"]:  # request order = booking-id order
            for leg in solution[teacher["teacher"]]:
                legs.append({"route_id": leg["route"], "from_seq": leg["from_seq"],
                             "to_seq": leg["to_seq"], "seats": 1,
                             "passenger": teacher["teacher"]})
        if not legs and not op["supersedes_group"]:
            # nobody needs a bus and nothing has to be released: the plan
            # holds zero seats, so there is nothing to call transit about
            return self._finalize_success(
                op["op_id"], {"group": op["group_id"], "bookings": [],
                              "superseded": None})
        try:
            if legs:
                payload = {"op_id": op["transit_op_id"], "group": op["group_id"],
                           "legs": legs}
                if op["supersedes_group"]:
                    payload["supersedes"] = op["supersedes_group"]
                resp = transit.group_book(payload)
            else:
                # zero-ride re-plan: only the old group's seats must be freed
                cancelled = transit.cancel_group(
                    op["supersedes_group"], {"op_id": op["transit_op_id"]})
                resp = {"group": op["group_id"], "bookings": [],
                        "superseded": {"group": op["supersedes_group"],
                                       "cancelled_bookings":
                                           cancelled["cancelled_bookings"]}}
        except TransitDown as e:
            raise TransitUnavailable(
                f"the transit reply for operation {op['op_id']} is unknown "
                f"({e}); the operation stays processing — retry with the same "
                "op_id to learn and finish it") from None
        except TransitErrorResponse as e:
            if e.status == 409 and e.code == "NO_SEAT":
                payload_out = {
                    "error": f"the chosen itinerary's seats were taken by a "
                             f"concurrent booking: {e.payload.get('error', e)}",
                    "code": "SEAT_CONFLICT",
                    "segments": e.payload.get("segments", []),
                }
                self._finalize_failure(op["op_id"], "SEAT_CONFLICT", payload_out)
                raise _conflict("SEAT_CONFLICT", payload_out["error"],
                                segments=payload_out["segments"]) from None
            payload_out = {"error": f"transit rejected the booking: "
                                    f"{e.payload.get('error', e)}",
                           "code": "TRANSIT_REJECTED"}
            self._finalize_failure(op["op_id"], "TRANSIT_REJECTED", payload_out)
            raise _conflict("TRANSIT_REJECTED", payload_out["error"]) from None
        return self._finalize_success(op["op_id"], resp)

    def _op_result(self, op):
        """Replay the recorded final outcome of an operation."""
        if op["status"] == "published":
            return {"status": 201, "body": json.loads(op["result_json"])}
        payload = json.loads(op["error_json"]) if op["error_json"] else {}
        code = op["error_code"] or "FAILED"
        if code == "NO_FEASIBLE_ITINERARY":
            raise NoFeasibleItinerary(payload.get("error", "no feasible itinerary"))
        err = Conflict(payload.get("error", f"operation failed: {code}"))
        err.payload = payload or {"error": str(err), "code": code}
        raise err

    # ------------------------------------------------------------- execute
    def _execute(self, kind, body):
        request = self._validate(kind, body)
        op_id = request["op_id"]
        req_hash = self._request_hash(request)
        with self.db.write() as conn:
            op = self._op_row(conn, op_id)
            if op:
                if op["request_hash"] != req_hash:
                    raise _conflict(
                        "OP_ID_REUSED",
                        f"op_id {op_id} was already used with different content")
                if op["status"] in ("published", "failed"):
                    return self._op_result(op)
            else:
                self._gate(conn, request)
                conn.execute(
                    "INSERT INTO itinerary_ops (op_id,date,kind,request_hash,"
                    "request_json,status,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,'booking',?,?)",
                    (op_id, request["date"], kind, req_hash,
                     json.dumps(request, ensure_ascii=False, sort_keys=True),
                     now(), now()),
                )
                op = self._op_row(conn, op_id)
        return self._progress(op, request)

    def _progress(self, op, request):
        """Move a booking-state operation forward: plan (if needed) → book."""
        if op["legs_json"] is None:
            # Nothing was ever sent to the transit side for this op: safe to
            # (re)compute the plan from the current transit state.
            try:
                solution = self._compute_plan(request)
            except NoFeasibleItinerary as e:
                self._finalize_failure(
                    op["op_id"], "NO_FEASIBLE_ITINERARY",
                    {"error": str(e), "code": "NO_FEASIBLE_ITINERARY"})
                raise
            except Conflict as e:
                # a definitive transit answer (never a connectivity issue):
                # record the failure so the day is not paused forever
                payload = getattr(e, "payload", None) or {}
                self._finalize_failure(op["op_id"], payload.get("code", "FAILED"),
                                       payload or {"error": str(e),
                                                   "code": "FAILED"})
                raise
            with self.db.write() as conn:
                fresh = self._op_row(conn, op["op_id"])
                if fresh["status"] != "booking":
                    return self._op_result(fresh)
                if fresh["legs_json"] is None:
                    self._store_solution(conn, fresh, request, solution)
                op = self._op_row(conn, op["op_id"])
        return self._drive(op)

    def publish(self, body):
        return self._execute("publish", body)

    def replan(self, body):
        return self._execute("replan", body)

    # ---------------------------------------------------------------- reads
    def get_op(self, op_id):
        with self.db.read() as conn:
            op = self._op_row(conn, op_id)
            if not op:
                raise NotFound(f"itinerary operation {op_id} not found")
            out = {
                "op_id": op["op_id"], "date": op["date"], "kind": op["kind"],
                "status": op["status"], "plan_id": op["plan_id"],
                "group_id": op["group_id"], "error_code": op["error_code"],
                "created_at": op["created_at"], "updated_at": op["updated_at"],
            }
            if op["status"] == "published":
                out["result"] = json.loads(op["result_json"])
            elif op["status"] == "failed" and op["error_json"]:
                out["error"] = json.loads(op["error_json"])
            return out

    def get_plan(self, plan_id):
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM itinerary_plans WHERE id=?",
                               (plan_id,)).fetchone()
            if not row:
                raise NotFound(f"itinerary plan {plan_id} not found")
            return self._plan_payload(row)

    @staticmethod
    def _plan_payload(row):
        doc = json.loads(row["plan_json"])
        doc.update({
            "status": row["status"], "created_at": row["created_at"],
            "published_at": row["published_at"],
            "superseded_at": row["superseded_at"],
        })
        return doc

    def day_view(self, date):
        if not isinstance(date, str) or not _DATE_RE.match(date):
            raise SettlementError("date must be YYYY-MM-DD")
        with self.db.read() as conn:
            ops = conn.execute(
                "SELECT * FROM itinerary_ops WHERE date=? "
                "ORDER BY created_at, op_id", (date,)).fetchall()
            plans = conn.execute(
                "SELECT * FROM itinerary_plans WHERE date=? "
                "ORDER BY created_at, id", (date,)).fetchall()
        processing = [dict(o) for o in ops if o["status"] == "booking"]
        current = next((dict(p) for p in plans if p["status"] == "published"), None)
        if processing:
            status = "processing"
        elif current:
            status = "published"
        else:
            status = "none"
        return {
            "date": date,
            "status": status,
            "processing_ops": [
                {"op_id": o["op_id"], "kind": o["kind"], "plan_id": o["plan_id"],
                 "created_at": o["created_at"]} for o in processing
            ],
            "current_plan": self._plan_payload(current) if current else None,
            "plans": [self._plan_payload(dict(p)) for p in plans],
            "ops": [
                {"op_id": o["op_id"], "kind": o["kind"], "status": o["status"],
                 "plan_id": o["plan_id"], "error_code": o["error_code"],
                 "created_at": o["created_at"]} for o in (dict(x) for x in ops)
            ],
        }
