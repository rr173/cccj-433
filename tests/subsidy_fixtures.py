"""Fixtures for subsidy tests: closed course-pay slips and independent ledgers."""

from __future__ import annotations

import os
import tempfile

from coursepay.db import Database
from coursepay.service import Service

from coursepay.subsidy.county import CountyService
from coursepay.subsidy.school import SchoolNode


def make_closed_slip(svc: Service, slip_id: str, payee: str, payer: str,
                     amount: int) -> None:
    """Insert a positive, closed original course-pay statement slip."""
    with svc.db.write() as c:
        for sid in (payee, payer):
            c.execute("INSERT OR IGNORE INTO schools (id,name) VALUES (?,?)",
                      (sid, sid))
        c.execute(
            "INSERT INTO slips (id,kind,payee_school,payer_school,window_start,"
            "window_end,status,created_at,confirmed_at,closed_at,total_cents) "
            "VALUES (?,?,?,?,?,?, 'closed','t','t','t',?)",
            (slip_id, "statement", payee, payer,
             "2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z", amount),
        )


class SubsidyWorld:
    """A self-contained county + several school workstations in a temp dir."""

    def __init__(self, total_cents: int = 10000, schools=("A", "B", "C")):
        self.root = tempfile.mkdtemp()
        self.coursepay_db = os.path.join(self.root, "coursepay.db")
        self.county_db = os.path.join(self.root, "county.db")
        self.node_dir = os.path.join(self.root, "nodes")
        self.cp = Service(Database(self.coursepay_db))
        self.county = CountyService(self.county_db, self.coursepay_db)
        self.nodes = {s: SchoolNode(self.node_dir, s) for s in schools}
        self._slip_seq = 0

    def slip(self, payee: str, payer: str, amount: int) -> str:
        self._slip_seq += 1
        sid = f"SL-{self._slip_seq:03d}"
        make_closed_slip(self.cp, sid, payee, payer, amount)
        return sid

    def open_project(self, project_id: str, total_cents: int, slip_ids: list[str],
                     op_id: str = "open-1") -> dict:
        return self.county.open_project({
            "op_id": op_id, "project_id": project_id,
            "total_cents": total_cents, "slips": slip_ids,
        })["package"]

    def appropriate(self, project_id: str, school: str, amount: int,
                    op_id: str | None = None) -> dict:
        op_id = op_id or f"ap-{project_id}-{school}-{amount}"
        return self.county.appropriate({
            "op_id": op_id, "project_id": project_id,
            "school": school, "amount_cents": amount,
        })["voucher"]

    def import_all(self, package: dict) -> None:
        for node in self.nodes.values():
            node.import_project(package)
