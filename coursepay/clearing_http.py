"""JSON HTTP routes for remittances and multi-school offset clearing.

Kept in its own module so the original course-pay endpoints in
:mod:`coursepay.http` stay untouched apart from one import.  Every mutating
route requires an ``op_id``; read routes take no body.
"""

from __future__ import annotations

from .http import route


# ---------------------------------------------------------------- remittances
@route("POST", "/remittances")
def post_remittance(svc, body, query):
    return {"status": 201, "body": svc.clearing.register_remittance(body)}


@route("POST", "/remittances/receipts")
def post_receipt(svc, body, query):
    return svc.clearing.register_receipt(body)


@route("GET", "/remittances")
def list_remittances(svc, body, query):
    return svc.clearing.list_remittances(query.get("slip_id"))


@route("GET", "/remittances/{remittance_id}")
def get_remittance(svc, body, query, remittance_id):
    return svc.clearing.get_remittance(remittance_id)


# -------------------------------------------------------------- offset plans
@route("POST", "/offset-plans")
def post_plan(svc, body, query):
    return {"status": 201, "body": svc.clearing.create_plan(body)}


@route("POST", "/offset-plans/{plan_id}/confirm")
def confirm_plan(svc, body, query, plan_id):
    return svc.clearing.confirm_plan(plan_id, body)


@route("POST", "/offset-plans/{plan_id}/post")
def post_offset(svc, body, query, plan_id):
    return svc.clearing.post_plan(plan_id, body)


@route("GET", "/offset-plans")
def list_plans(svc, body, query):
    return svc.clearing.list_plans()


@route("GET", "/offset-plans/{plan_id}")
def get_plan(svc, body, query, plan_id):
    return svc.clearing.get_plan(plan_id)


# ----------------------------------------------------------------- balances
@route("GET", "/clearing/balances")
def get_balances(svc, body, query):
    return svc.clearing.balances()


@route("GET", "/clearing/slips/{slip_id}/balance")
def get_slip_balance(svc, body, query, slip_id):
    return svc.clearing.slip_balance(slip_id)
