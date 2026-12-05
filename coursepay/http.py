"""Stdlib JSON HTTP server for the settlement service."""

from __future__ import annotations

import inspect
import json
import re
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import timeutil as tu
from .service import Service, SettlementError, NotFound, Conflict, now


ROUTES = []


def route(method, pattern):
    regex = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern) + "$")

    def deco(fn):
        ROUTES.append((method, regex, fn))
        return fn

    return deco


class Handler(BaseHTTPRequestHandler):
    service: Service = None
    server_version = "CoursePay/1.0"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except json.JSONDecodeError as e:
            raise SettlementError(f"invalid JSON body: {e}")

    def _send(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _dispatch(self, method):
        raw_path = self.path
        if "?" in raw_path:
            path, qs = raw_path.split("?", 1)
            from urllib.parse import parse_qs
            query = {k: v[-1] for k, v in parse_qs(qs).items()}
        else:
            path, query = raw_path, {}
        path = path.rstrip("/") or "/"
        for m, rx, fn in ROUTES:
            match = rx.match(path)
            if match and m == method:
                try:
                    body = self._body() if method != "GET" else {}
                    kwargs = match.groupdict()
                    if "query" in inspect.signature(fn).parameters:
                        kwargs["query"] = query
                    result = fn(self.service, body, **kwargs)
                    if result is None:
                        result = {}
                    status = 200
                    if "status" in result and result["status"] in (200, 201, 202):
                        status = result["status"]
                        result = result.get("body", result)
                    self._send(status, result)
                except NotFound as e:
                    self._send(404, {"error": str(e)})
                except Conflict as e:
                    payload = getattr(e, "payload", None)
                    self._send(409, payload if payload is not None else {"error": str(e)})
                except SettlementError as e:
                    payload = {"error": str(e)}
                    code = getattr(e, "code", None)
                    if code:
                        payload["code"] = code
                    self._send(getattr(e, "status", 400), payload)
                except ValueError as e:
                    self._send(400, {"error": str(e)})
                except Exception:
                    traceback.print_exc()
                    self._send(500, {"error": "internal error"})
                return
        if any(rx.match(path) for _, rx, _ in ROUTES):
            self._send(405, {"error": "method not allowed"})
        else:
            self._send(404, {"error": "no such endpoint"})

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")


def make_server(host, port, service: Service):
    from . import clearing_http, itinerary_http  # noqa: F401  (register routes)
    handler = type("BoundHandler", (Handler,), {"service": service})
    httpd = ThreadingHTTPServer((host, port), handler)
    return httpd


# ---------------------------------------------------------------- input API
def _require(body, *fields):
    missing = [f for f in fields if body.get(f) in (None, "")]
    if missing:
        raise SettlementError("missing: " + ", ".join(missing))


@route("POST", "/schools")
def create_school(svc, body):
    _require(body, "id", "name")
    with svc.db.write() as conn:
        conn.execute("INSERT INTO schools (id,name) VALUES (?,?)", (body["id"], body["name"]))
    return {"school": body["id"]}


@route("GET", "/schools")
def list_schools(svc, body):
    with svc.db.read() as conn:
        rows = conn.execute("SELECT * FROM schools ORDER BY id").fetchall()
    return {"schools": [dict(r) for r in rows]}


@route("POST", "/teachers")
def create_teacher(svc, body):
    _require(body, "id", "name", "home_school")
    with svc.db.write() as conn:
        if not conn.execute("SELECT 1 FROM schools WHERE id=?", (body["home_school"],)).fetchone():
            raise NotFound(f"school {body['home_school']} not found")
        conn.execute("INSERT INTO teachers (id,name,home_school) VALUES (?,?,?)",
                     (body["id"], body["name"], body["home_school"]))
    return {"teacher": body["id"]}


@route("POST", "/lessons")
def create_lesson(svc, body):
    _require(body, "id", "school", "teacher", "start", "end")
    a, b = tu.interval(body["start"], body["end"])
    if b <= a:
        raise SettlementError("empty lesson interval")
    with svc.db.write() as conn:
        conn.execute("INSERT INTO lessons (id,school,teacher,start_ts,end_ts) VALUES (?,?,?,?,?)",
                     (body["id"], body["school"], body["teacher"], body["start"], body["end"]))
    return {"lesson": body["id"]}


@route("POST", "/loans")
def create_loan(svc, body):
    _require(body, "id", "teacher", "from_school", "to_school", "period_start", "period_end")
    a, b = tu.interval(body["period_start"], body["period_end"])
    if b <= a:
        raise SettlementError("empty loan period")
    if body["from_school"] == body["to_school"]:
        raise SettlementError("a loan must be between two schools")
    with svc.db.write() as conn:
        conn.execute(
            "INSERT INTO loans (id,teacher,from_school,to_school,period_start,period_end,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (body["id"], body["teacher"], body["from_school"], body["to_school"],
             body["period_start"], body["period_end"], now()),
        )
    return {"loan": body["id"]}


@route("POST", "/re-loans")
def create_re_loan(svc, body):
    _require(body, "id", "loan_id", "to_school", "granted_from", "granted_to")
    a, b = tu.interval(body["granted_from"], body["granted_to"])
    if b <= a:
        raise SettlementError("empty grant interval")
    with svc.db.write() as conn:
        loan = conn.execute("SELECT * FROM loans WHERE id=?", (body["loan_id"],)).fetchone()
        if not loan:
            raise NotFound(f"loan {body['loan_id']} not found")
        l0, l1 = tu.interval(loan["period_start"], loan["period_end"])
        if not (l0 <= a and b <= l1):
            raise SettlementError("re-loan must lie inside the parent loan period")
        conn.execute(
            "INSERT INTO re_loans (id,loan_id,to_school,granted_from,granted_to,created_at) "
            "VALUES (?,?,?,?,?,?)",
            (body["id"], body["loan_id"], body["to_school"], body["granted_from"],
             body["granted_to"], now()),
        )
    return {"re_loan": body["id"]}


@route("POST", "/approvals")
def create_approval(svc, body):
    _require(body, "subject", "subject_id", "school")
    if body["subject"] not in ("re_loan", "recall"):
        raise SettlementError("subject must be re_loan or recall")
    from .service import now
    with svc.db.write() as conn:
        if not conn.execute("SELECT 1 FROM schools WHERE id=?", (body["school"],)).fetchone():
            raise NotFound(f"school {body['school']} not found")
        existing = conn.execute(
            "SELECT 1 FROM approvals WHERE subject=? AND subject_id=? AND school=?",
            (body["subject"], body["subject_id"], body["school"]),
        ).fetchone()
        if existing:
            return {"approved": True, "already_recorded": True}
        table = "loans" if body["subject"] == "re_loan" else "recalls"
        if body["subject"] == "recall":
            table = "recalls"
        else:
            # re_loan approval targets a re_loans row
            table = "re_loans"
        if not conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (body["subject_id"],)).fetchone():
            raise NotFound(f"{body['subject']} {body['subject_id']} not found")
        conn.execute(
            "INSERT INTO approvals (subject,subject_id,school,created_at) VALUES (?,?,?,?)",
            (body["subject"], body["subject_id"], body["school"], now()),
        )
    return {"approved": True}


@route("POST", "/recalls")
def create_recall(svc, body):
    _require(body, "id", "target_type", "target_id", "start", "end", "requested_by")
    if body["target_type"] not in ("loan", "re_loan"):
        raise SettlementError("target_type must be loan or re_loan")
    a, b = tu.interval(body["start"], body["end"])
    if b <= a:
        raise SettlementError("empty recall interval")
    with svc.db.write() as conn:
        table = "loans" if body["target_type"] == "loan" else "re_loans"
        if not conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (body["target_id"],)).fetchone():
            raise NotFound(f"{body['target_type']} {body['target_id']} not found")
        conn.execute(
            "INSERT INTO recalls (id,target_type,target_id,start_ts,end_ts,requested_by,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (body["id"], body["target_type"], body["target_id"], body["start"], body["end"],
             body["requested_by"], now()),
        )
    return {"recall": body["id"]}


@route("POST", "/sessions")
def create_session(svc, body):
    _require(body, "id", "school", "teacher", "start", "end", "recorded_by")
    a, b = tu.interval(body["start"], body["end"])
    if b <= a:
        raise SettlementError("empty session interval")
    with svc.db.write() as conn:
        conn.execute(
            "INSERT INTO sessions (id,school,teacher,start_ts,end_ts,recorded_by,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (body["id"], body["school"], body["teacher"], body["start"], body["end"],
             body["recorded_by"], body.get("created_at") or now()),
        )
    return {"session": body["id"]}


@route("POST", "/handoffs")
def create_handoff(svc, body):
    _require(body, "id", "session_id", "boundary", "teacher")
    with svc.db.write() as conn:
        if not conn.execute("SELECT 1 FROM sessions WHERE id=?", (body["session_id"],)).fetchone():
            raise NotFound(f"session {body['session_id']} not found")
            conn.execute(
            "INSERT INTO handoffs (id,session_id,boundary_ts,teacher,created_at) VALUES (?,?,?,?,?)",
            (body["id"], body["session_id"], body["boundary"], body["teacher"], now()),
        )
    return {"handoff": body["id"]}


@route("POST", "/substitutions")
def create_substitution(svc, body):
    _require(body, "id", "session_id", "start", "end", "teacher")
    a, b = tu.interval(body["start"], body["end"])
    if b <= a:
        raise SettlementError("empty substitution interval")
    with svc.db.write() as conn:
        if not conn.execute("SELECT 1 FROM sessions WHERE id=?", (body["session_id"],)).fetchone():
            raise NotFound(f"session {body['session_id']} not found")
        conn.execute(
            "INSERT INTO substitutions (id,session_id,start_ts,end_ts,teacher,reason,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (body["id"], body["session_id"], body["start"], body["end"], body["teacher"],
             body.get("reason", ""), now()),
        )
    return {"substitution": body["id"]}


@route("POST", "/corrections")
def create_correction(svc, body):
    _require(body, "target_type", "target_id", "field", "new_value")
    if body["target_type"] not in ("session", "handoff", "substitution"):
        raise SettlementError("unsupported target_type")
    with svc.db.write() as conn:
        conn.execute(
            "INSERT INTO corrections (target_type,target_id,field,old_value,new_value,created_at) "
            "VALUES (?,?,?,?,?,?)",
            (body["target_type"], body["target_id"], body["field"],
             str(body.get("old_value", "")), body["new_value"], now()),
        )
    return {"correction": True}


@route("POST", "/price-tables")
def create_price(svc, body):
    _require(body, "school", "valid_from", "valid_to", "cents_per_minute")
    a, b = tu.interval(body["valid_from"], body["valid_to"])
    if b <= a:
        raise SettlementError("empty price window")
    try:
        rate = int(body["cents_per_minute"])
    except (TypeError, ValueError):
        raise SettlementError("cents_per_minute must be an integer")
    if rate < 0:
        raise SettlementError("cents_per_minute must be non-negative")
    with svc.db.write() as conn:
        conn.execute(
            "INSERT INTO price_tables (school,valid_from,valid_to,cents_per_minute) VALUES (?,?,?,?)",
            (body["school"], body["valid_from"], body["valid_to"], rate),
        )
    return {"price_table": True}


# --------------------------------------------------------------- output API
@route("GET", "/facts")
def get_facts(svc, body):
    return svc.facts()


@route("GET", "/disputes")
def get_disputes(svc, body):
    return svc.disputes()


@route("GET", "/schools/{school}")
def get_school(svc, body, school):
    if school not in {s["id"] for s in _school_rows(svc)}:
        raise NotFound(f"school {school} not found")
    return svc.school_view(school)


def _school_rows(svc):
    with svc.db.read() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM schools")]


@route("POST", "/slips/statements")
def post_statement(svc, body):
    return {"status": 201, "body": svc.create_statement(body)}


@route("POST", "/slips/{slip_id}/refresh")
def post_refresh(svc, body, slip_id):
    return svc.refresh(slip_id)


@route("POST", "/slips/{slip_id}/confirm")
def post_confirm(svc, body, slip_id):
    return svc.confirm(slip_id, body)


@route("POST", "/slips/{slip_id}/close")
def post_close(svc, body, slip_id):
    return svc.close(slip_id)


@route("POST", "/slips/{slip_id}/adjust")
def post_adjust(svc, body, slip_id):
    return {"status": 201, "body": svc.create_adjustment(slip_id, body)}


@route("POST", "/adjustments")
def post_adjust2(svc, body):
    slip_id = body.get("slip_id")
    if not slip_id:
        raise SettlementError("slip_id is required")
    return {"status": 201, "body": svc.create_adjustment(slip_id, body)}


@route("GET", "/slips")
def get_slips(svc, body):
    return {"slips": svc.list_slips()}


@route("GET", "/slips/{slip_id}")
def get_slip(svc, body, slip_id):
    return svc.get_slip(slip_id)
