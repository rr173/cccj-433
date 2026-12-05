"""Command line interface for offline subsidy ledgers.

Two entry points share this implementation:

    python -m coursepay.subsidy.county_cli ...
    python -m coursepay.subsidy.school_cli ...

Vouchers and project packages travel as JSON files on a USB stick (or any
out-of-band channel), so a school laptop never needs a network connection to
the county or to another school while it does its books.
"""

from __future__ import annotations

import argparse
import json
import sys

from .county import CountyService
from .errors import SubsidyError
from .school import SchoolNode


def _load(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _dump(path: str, payload) -> None:
    if path == "-":
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def _print(payload) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


# --------------------------------------------------------------------- county
def build_county_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="county_cli",
                                description="County subsidy reconciler")
    p.add_argument("--db", required=True, help="county ledger sqlite path")
    p.add_argument("--coursepay-db", help="existing course-pay database (for "
                                          "validating closed slips at opening)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("open-project", help="open a subsidy project")
    sp.add_argument("--op-id", required=True)
    sp.add_argument("--project-id", required=True)
    sp.add_argument("--total-cents", type=int, required=True)
    sp.add_argument("--slip", action="append", required=True,
                    help="closed course-pay slip id (repeatable)")
    sp.add_argument("--out", help="write the school import package here")

    sp = sub.add_parser("package", help="export a project import package")
    sp.add_argument("--project-id", required=True)
    sp.add_argument("--out", default="-")

    sp = sub.add_parser("appropriate", help="appropriate budget to a school")
    sp.add_argument("--op-id", required=True)
    sp.add_argument("--project-id", required=True)
    sp.add_argument("--school", required=True)
    sp.add_argument("--amount-cents", type=int, required=True)
    sp.add_argument("--out", help="write the appropriation voucher here")

    sp = sub.add_parser("submit", help="reconcile a school voucher bundle/file")
    sp.add_argument("--file", required=True)

    sp = sub.add_parser("view", help="county reconciliation view")
    sp.add_argument("--project-id", required=True)

    sp = sub.add_parser("trace", help="trace one appropriation's verified flow")
    sp.add_argument("--appropriation-id", required=True)

    sp = sub.add_parser("vouchers", help="list known vouchers")
    sp.add_argument("--project-id", required=True)
    sp.add_argument("--status", choices=("pending", "verified", "rejected"))
    return p


def run_county(argv) -> int:
    args = build_county_parser().parse_args(argv)
    svc = CountyService(args.db, args.coursepay_db)
    if args.cmd == "open-project":
        result = svc.open_project({
            "op_id": args.op_id, "project_id": args.project_id,
            "total_cents": args.total_cents, "slips": args.slip,
        })
        _print({"project_id": result["project_id"]})
        if args.out:
            _dump(args.out, result["package"])
    elif args.cmd == "package":
        _dump(args.out, svc.project_package(args.project_id))
    elif args.cmd == "appropriate":
        result = svc.appropriate({
            "op_id": args.op_id, "project_id": args.project_id,
            "school": args.school, "amount_cents": args.amount_cents,
        })
        _print({"voucher_id": result["voucher"]["id"]})
        if args.out:
            _dump(args.out, result["voucher"])
    elif args.cmd == "submit":
        bundle = _load(args.file)
        if isinstance(bundle, dict) and "vouchers" in bundle:
            _print(svc.submit_bundle(bundle))
        else:
            _print(svc.submit_bundle({"vouchers": [bundle]}))
    elif args.cmd == "view":
        _print(svc.project_view(args.project_id))
    elif args.cmd == "trace":
        _print(svc.trace_appropriation(args.appropriation_id))
    elif args.cmd == "vouchers":
        _print({"vouchers": svc.list_vouchers(args.project_id, args.status)})
    return 0


# --------------------------------------------------------------------- school
def build_school_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="school_cli",
                                description="School finance workstation")
    p.add_argument("--dir", required=True, help="node directory holding one "
                                                 "sqlite ledger per project")
    p.add_argument("--school", required=True)
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("import-project", help="import a county project package")
    sp.add_argument("--file", required=True)

    sp = sub.add_parser("projects")

    sp = sub.add_parser("receive", help="book an inbound voucher file")
    sp.add_argument("--file", required=True)

    sp = sub.add_parser("reimburse")
    sp.add_argument("--op-id", required=True)
    sp.add_argument("--project-id", required=True)
    sp.add_argument("--slip-id", required=True)
    sp.add_argument("--amount-cents", type=int, required=True)
    sp.add_argument("--out", help="write the reimbursement voucher here")

    sp = sub.add_parser("transfer")
    sp.add_argument("--op-id", required=True)
    sp.add_argument("--project-id", required=True)
    sp.add_argument("--to-school", required=True)
    sp.add_argument("--amount-cents", type=int, required=True)
    sp.add_argument("--out", help="write the transfer voucher here")

    sp = sub.add_parser("return")
    sp.add_argument("--op-id", required=True)
    sp.add_argument("--project-id", required=True)
    sp.add_argument("--amount-cents", type=int, required=True)
    sp.add_argument("--out", help="write the return voucher here")

    sp = sub.add_parser("balance")
    sp.add_argument("--project-id", required=True)

    sp = sub.add_parser("vouchers")
    sp.add_argument("--project-id", required=True)
    sp.add_argument("--direction", choices=("in", "out"))

    sp = sub.add_parser("export", help="export outbound voucher bundle")
    sp.add_argument("--project-id", required=True)
    sp.add_argument("--out", default="-")
    sp.add_argument("--receipts", action="store_true",
                    help="export inbound transfer bookings as county receipts")
    return p


def run_school(argv) -> int:
    args = build_school_parser().parse_args(argv)
    node = SchoolNode(args.dir, args.school)
    if args.cmd == "import-project":
        _print(node.import_project(_load(args.file)))
    elif args.cmd == "projects":
        _print({"projects": node.projects()})
    elif args.cmd == "receive":
        _print(node.receive_voucher(_load(args.file)))
    elif args.cmd == "reimburse":
        result = node.reimburse({
            "op_id": args.op_id, "project_id": args.project_id,
            "slip_id": args.slip_id, "amount_cents": args.amount_cents,
        })
        _print({"voucher_id": result["voucher"]["id"]})
        if args.out:
            _dump(args.out, result["voucher"])
    elif args.cmd == "transfer":
        result = node.transfer({
            "op_id": args.op_id, "project_id": args.project_id,
            "to_school": args.to_school, "amount_cents": args.amount_cents,
        })
        _print({"voucher_id": result["voucher"]["id"]})
        if args.out:
            _dump(args.out, result["voucher"])
    elif args.cmd == "return":
        result = node.return_funds({
            "op_id": args.op_id, "project_id": args.project_id,
            "amount_cents": args.amount_cents,
        })
        _print({"voucher_id": result["voucher"]["id"]})
        if args.out:
            _dump(args.out, result["voucher"])
    elif args.cmd == "balance":
        _print(node.balance(args.project_id))
    elif args.cmd == "vouchers":
        _print({"vouchers": node.list_vouchers(
            args.project_id, args.direction)})
    elif args.cmd == "export":
        if args.receipts:
            _dump(args.out, node.export_receipt_bundle(args.project_id))
        else:
            _dump(args.out, node.export_bundle(args.project_id))
    return 0


def main(kind: str, argv) -> int:
    try:
        return run_county(argv) if kind == "county" else run_school(argv)
    except SubsidyError as e:
        sys.stderr.write(f"error ({getattr(e, 'code', 'BAD_REQUEST')}): {e}\n")
        return 2
    except FileNotFoundError as e:
        sys.stderr.write(f"error: file not found: {e}\n")
        return 2
