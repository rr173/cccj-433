"""JSON HTTP entry point for the transit (班车) service.

Own route table and handler in the same stdlib style as
:mod:`coursepay.http`, so the transit side runs as a fully independent
process with its own SQLite database.
"""

from __future__ import annotations

import json
import re
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from .service import Conflict, NotFound, TransitError

ROUTES = []


def route(method, pattern):
    regex = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern) + "$")

    def deco(fn):
        ROUTES.append((method, regex, fn))
        return fn

    return deco


class _Handler(BaseHTTPRequestHandler):
    service = None
    server_version = "CoursePayTransit/1.0"

    def log_message(self, fmt, *args):
        pass

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except json.JSONDecodeError as e:
            raise TransitError(f"invalid JSON body: {e}")

    def _send(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _dispatch(self, method):
        raw = self.path
        if "?" in raw:
            path, qs = raw.split("?", 1)
            query = {k: v[-1] for k, v in parse_qs(qs).items()}
        else:
            path, query = raw, {}
        path = path.rstrip("/") or "/"
        for m, rx, fn in ROUTES:
            match = rx.match(path)
            if match and m == method:
                try:
                    body = self._body() if method != "GET" else {}
                    status, result = fn(self.service, body, query,
                                        **match.groupdict())
                    self._send(status, result if result is not None else {})
                except Conflict as e:
                    self._send(e.status, getattr(e, "payload", None)
                               or {"error": str(e), "code": e.code})
                except NotFound as e:
                    self._send(e.status, {"error": str(e), "code": e.code})
                except TransitError as e:
                    self._send(getattr(e, "status", 400),
                               {"error": str(e), "code": e.code})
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


def make_server(host, port, service):
    handler = type("BoundHandler", (_Handler,), {"service": service})
    return ThreadingHTTPServer((host, port), handler)


# ------------------------------------------------------------------- routes
@route("POST", "/routes")
def post_route(svc, body, query):
    return svc.create_route(body)


@route("GET", "/routes")
def list_routes(svc, body, query):
    return 200, svc.list_routes(query.get("date"))


@route("GET", "/routes/{route_id}")
def get_route(svc, body, query, route_id):
    return 200, svc.get_route(route_id)


@route("POST", "/bookings")
def post_booking(svc, body, query):
    return svc.create_booking(body)


@route("GET", "/bookings")
def list_bookings(svc, body, query):
    return 200, svc.list_bookings(route_id=query.get("route_id"),
                                  grp=query.get("grp"),
                                  status=query.get("status"),
                                  date=query.get("date"))


@route("GET", "/bookings/{booking_id}")
def get_booking(svc, body, query, booking_id):
    return 200, svc.get_booking(booking_id)


@route("POST", "/bookings/{booking_id}/cancel")
def cancel_booking(svc, body, query, booking_id):
    return svc.cancel_booking(booking_id, body)


@route("POST", "/group-bookings")
def post_group(svc, body, query):
    return svc.create_group_booking(body)


@route("GET", "/group-bookings/{group}")
def get_group(svc, body, query, group):
    return 200, svc.get_group(group)


@route("POST", "/group-bookings/{group}/cancel")
def cancel_group(svc, body, query, group):
    return svc.cancel_group(group, body)
