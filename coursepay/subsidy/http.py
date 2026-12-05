"""JSON HTTP entry points for the subsidy simulation.

Two independent servers are provided alongside the unchanged course-pay API:

* :func:`county_server` wraps a :class:`~coursepay.subsidy.county.CountyService`;
* :func:`school_server` wraps a :class:`~coursepay.subsidy.school.SchoolNode`.

They share the stdlib-only style of :mod:`coursepay.http` but keep their own
route table, so mounting them never alters the existing endpoints.
"""

from __future__ import annotations

import json
import re
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .errors import Conflict, NotFound, SubsidyError, VoucherRejected, WrongRecipient

ROUTES = []


def route(method, pattern):
    regex = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern) + "$")

    def deco(fn):
        ROUTES.append((method, regex, fn))
        return fn

    return deco


class _Handler(BaseHTTPRequestHandler):
    service = None
    server_version = "CoursePaySubsidy/1.0"

    def log_message(self, fmt, *args):
        pass

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except json.JSONDecodeError as e:
            raise SubsidyError(f"invalid JSON body: {e}")

    def _send(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _dispatch(self, method):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        for m, rx, fn in ROUTES:
            match = rx.match(path)
            if match and m == method:
                try:
                    body = self._body() if method != "GET" else {}
                    result = fn(self.service, body, **match.groupdict())
                    status = 200
                    if isinstance(result, tuple):
                        status, result = result
                    self._send(status, result if result is not None else {})
                except WrongRecipient as e:
                    self._send(e.status, {"error": str(e), "code": e.code})
                except VoucherRejected as e:
                    self._send(e.status, {"error": str(e), "code": e.reason})
                except Conflict as e:
                    self._send(e.status, {"error": str(e), "code": e.code})
                except NotFound as e:
                    self._send(e.status, {"error": str(e), "code": e.code})
                except SubsidyError as e:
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


def make_handler(service):
    return type("BoundHandler", (_Handler,), {"service": service})


def county_server(host: str, port: int, service) -> ThreadingHTTPServer:
    _load_county_routes()
    return ThreadingHTTPServer((host, port), make_handler(service))


def school_server(host: str, port: int, node) -> ThreadingHTTPServer:
    _load_school_routes()
    return ThreadingHTTPServer((host, port), make_handler(node))


# ------------------------------------------------------------------ county
_county_loaded = False


def _load_county_routes():
    global _county_loaded
    if _county_loaded:
        return
    _county_loaded = True

    @route("POST", "/county/projects")
    def open_project(svc, body):
        return 201, svc.open_project(body)

    @route("GET", "/county/projects/{project_id}/package")
    def package(svc, body, project_id):
        return 200, svc.project_package(project_id)

    @route("POST", "/county/projects/{project_id}/appropriate")
    def appropriate(svc, body, project_id):
        body = dict(body)
        body["project_id"] = project_id
        return 201, svc.appropriate(body)

    @route("POST", "/county/vouchers")
    def submit(svc, body):
        return 200, svc.submit_bundle(body)

    @route("POST", "/county/vouchers/receipt")
    def receipt(svc, body):
        return 200, svc.receive_transfer(body)

    @route("GET", "/county/projects/{project_id}")
    def view(svc, body, project_id):
        return 200, svc.project_view(project_id)

    @route("GET", "/county/projects/{project_id}/vouchers")
    def vouchers(svc, body, project_id):
        return 200, {"vouchers": svc.list_vouchers(project_id)}

    @route("GET", "/county/appropriations/{appropriation_id}/trace")
    def trace(svc, body, appropriation_id):
        return 200, svc.trace_appropriation(appropriation_id)


# ------------------------------------------------------------------ school
_school_loaded = False


def _load_school_routes():
    global _school_loaded
    if _school_loaded:
        return
    _school_loaded = True

    @route("POST", "/school/projects")
    def import_project(node, body):
        return 201, node.import_project(body)

    @route("GET", "/school/projects")
    def projects(node, body):
        return 200, {"projects": node.projects()}

    @route("POST", "/school/vouchers/receive")
    def receive(node, body):
        return 200, node.receive_voucher(body)

    @route("POST", "/school/projects/{project_id}/reimburse")
    def reimburse(node, body, project_id):
        body = dict(body)
        body["project_id"] = project_id
        return 201, node.reimburse(body)

    @route("POST", "/school/projects/{project_id}/transfer")
    def transfer(node, body, project_id):
        body = dict(body)
        body["project_id"] = project_id
        return 201, node.transfer(body)

    @route("POST", "/school/projects/{project_id}/return")
    def return_funds(node, body, project_id):
        body = dict(body)
        body["project_id"] = project_id
        return 201, node.return_funds(body)

    @route("GET", "/school/projects/{project_id}/balance")
    def balance(node, body, project_id):
        return 200, node.balance(project_id)

    @route("GET", "/school/projects/{project_id}/vouchers")
    def vouchers(node, body, project_id):
        return 200, {"vouchers": node.list_vouchers(project_id)}

    @route("GET", "/school/projects/{project_id}/vouchers/{voucher_id}")
    def voucher(node, body, project_id, voucher_id):
        return 200, node.get_voucher(project_id, voucher_id)

    @route("GET", "/school/projects/{project_id}/export")
    def export(node, body, project_id):
        return 200, node.export_bundle(project_id)

    @route("GET", "/school/projects/{project_id}/export-receipts")
    def export_receipts(node, body, project_id):
        return 200, node.export_receipt_bundle(project_id)
