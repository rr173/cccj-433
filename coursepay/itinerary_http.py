"""JSON HTTP routes for the county day-trip itinerary service (教务端).

Mounted into the main course-pay server alongside the settlement and clearing
routes; the itinerary service itself talks to the independent transit process
over HTTP.  Every mutation requires an ``op_id``.
"""

from __future__ import annotations

from .http import route


@route("POST", "/itinerary/plans")
def post_publish(svc, body):
    """Publish a whole-day itinerary for the submitted teachers."""
    return svc.itinerary.publish(body)


@route("POST", "/itinerary/replans")
def post_replan(svc, body):
    """Replace the currently published plan with a new same-day schedule."""
    return svc.itinerary.replan(body)


@route("GET", "/itinerary/days/{date}")
def get_day(svc, body, date):
    return svc.itinerary.day_view(date)


@route("GET", "/itinerary/plans/{plan_id}")
def get_plan(svc, body, plan_id):
    return svc.itinerary.get_plan(plan_id)


@route("GET", "/itinerary/ops/{op_id}")
def get_op(svc, body, op_id):
    return svc.itinerary.get_op(op_id)
