"""Fixtures for the transit + itinerary tests."""

from __future__ import annotations

DAY = "2026-12-08"


def route_body(route_id, seats, stops, date=DAY):
    """stops: list of (school, arrive, depart); first/last may omit one side."""
    return {
        "route_id": route_id,
        "date": date,
        "seats": seats,
        "stops": [
            {"school": school,
             **({"arrive": arrive} if arrive else {}),
             **({"depart": depart} if depart else {})}
            for school, arrive, depart in stops
        ],
    }


def teacher_entry(tid, origin, ready_at, destination, latest_arrival, classes=()):
    """classes: list of (school, start, end) ISO triples."""
    return {
        "teacher": tid,
        "origin": {"school": origin, "ready_at": ready_at},
        "destination": {"school": destination, "latest_arrival": latest_arrival},
        "classes": [{"school": s, "start": a, "end": b} for s, a, b in classes],
    }


def minute_routes(routes):
    """Convert transit-client route payloads to planner minute form."""
    from coursepay import timeutil as tu
    return [{
        "id": r["route_id"], "seats": r["seats"],
        "stops": [{"seq": s["seq"], "school": s["school"],
                   "arrive": tu.minute_of(s["arrive_ts"]),
                   "depart": tu.minute_of(s["depart_ts"])}
                  for s in r["stops"]],
    } for r in routes]


def minute_teacher(entry):
    """Convert a publish-request teacher entry to planner minute form."""
    from coursepay import timeutil as tu
    return {
        "teacher": entry["teacher"],
        "origin": {"school": entry["origin"]["school"],
                   "ready": tu.minute_of(entry["origin"]["ready_at"])},
        "destination": {"school": entry["destination"]["school"],
                        "latest": tu.minute_of(entry["destination"]["latest_arrival"])},
        "classes": [{"school": c["school"], "start": tu.minute_of(c["start"]),
                     "end": tu.minute_of(c["end"])} for c in entry["classes"]],
    }
