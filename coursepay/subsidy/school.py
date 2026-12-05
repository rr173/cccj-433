"""School finance workstation: a fully offline project ledger.

Each :class:`SchoolNode` represents one school's laptop.  Per project it opens
a standalone SQLite file (``<node-dir>/<project>__<school>.db``) containing
only that school's own books for that project.  Once the county project
package has been imported, every operation below works without any network
contact with the county or with other schools:

* receive an appropriation or an inbound transfer voucher once (idempotent,
  and only the designated payee may book it);
* reimburse an eligible closed course-pay slip in instalments;
* transfer a chosen amount to another school, or return it to the county -
  the money leaves the local spendable balance immediately, without waiting
  for any receipt;
* export the vouchers the county still needs to see.

Idempotency: every caller-supplied operation carries an ``op_id``.  Repeating
the same op_id with the same request returns the original result; reusing it
with different content is a conflict.  All writes run under
``BEGIN IMMEDIATE``, so concurrent calls on one ledger serialise and can
neither double-spend nor double-receive.
"""

from __future__ import annotations

import json
import os

from . import vouchers as V
from .db import LedgerDB
from .errors import Conflict, NotFound, SubsidyError, WrongRecipient

_HERE = os.path.dirname(os.path.abspath(__file__))
SCHOOL_SCHEMA = os.path.join(_HERE, "schema_school.sql")


class SchoolNode:
    def __init__(self, node_dir: str, school: str):
        self.node_dir = node_dir
        self.school = school

    # ------------------------------------------------------------- ledger io
    def _db(self, project_id: str) -> LedgerDB:
        return LedgerDB(
            LedgerDB.school_ledger_path(self.node_dir, project_id, self.school),
            SCHOOL_SCHEMA,
        )

    def projects(self) -> list[dict]:
        if not os.path.isdir(self.node_dir):
            return []
        out = []
        suffix = f"__{self.school}.db"
        for name in sorted(os.listdir(self.node_dir)):
            if not name.endswith(suffix):
                continue
            db = LedgerDB(os.path.join(self.node_dir, name), SCHOOL_SCHEMA)
            with db.read() as conn:
                row = conn.execute("SELECT * FROM project_meta").fetchone()
                if row:
                    out.append(dict(row))
        return out

    # ----------------------------------------------------- project registry
    def import_project(self, package: dict) -> dict:
        """Import (or idempotently re-import) a county project package."""
        self._check_package(package)
        project_id = package["project_id"]
        db = self._db(project_id)
        with db.write() as conn:
            row = conn.execute(
                "SELECT * FROM project_meta WHERE project_id=?", (project_id,)
            ).fetchone()
            if row:
                if row["package_hash"] != package["hash"]:
                    raise Conflict(
                        f"project {project_id} already imported with different content"
                    )
                return {
                    "project_id": project_id,
                    "already_imported": True,
                    "eligible_slips": self._my_slips(conn),
                }
            conn.execute(
                "INSERT INTO project_meta (project_id,total_cents,package_hash,imported_at) "
                "VALUES (?,?,?,?)",
                (project_id, package["total_cents"], package["hash"], V.now()),
            )
            for entry in package["slips"]:
                if entry["payer_school"] != self.school:
                    continue  # registry is shared; only own slips can be claimed
                conn.execute(
                    "INSERT INTO eligible_slips (slip_id,payer_school,cap_cents,used_cents) "
                    "VALUES (?,?,?,0)",
                    (entry["slip_id"], entry["payer_school"], entry["cap_cents"]),
                )
            return {
                "project_id": project_id,
                "already_imported": False,
                "eligible_slips": self._my_slips(conn),
            }

    @staticmethod
    def _check_package(package: dict) -> None:
        for f in ("project_id", "total_cents", "slips", "hash", "schema_version"):
            if f not in package:
                raise SubsidyError(f"project package missing field: {f}")
        if package["schema_version"] != V.SCHEMA_VERSION:
            raise SubsidyError("unsupported project package schema_version")
        if not V.hash_matches(package):
            raise SubsidyError("project package hash does not match its content")
        V.positive_int(package["total_cents"], "total_cents")
        for entry in package["slips"]:
            V.positive_int(entry["cap_cents"], "cap_cents")
            if not entry.get("slip_id") or not entry.get("payer_school"):
                raise SubsidyError("eligible slip needs slip_id and payer_school")

    @staticmethod
    def _my_slips(conn) -> list[dict]:
        rows = conn.execute(
            "SELECT slip_id,payer_school,cap_cents,used_cents FROM eligible_slips "
            "ORDER BY slip_id"
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ op helpers
    def _begin_op(self, conn, op_id: str, request: dict) -> dict | None:
        """Idempotency gate.  Returns stored result for an exact replay."""
        if not op_id:
            raise SubsidyError("op_id is required for every mutation")
        request_hash = V.fingerprint(request)
        row = conn.execute(
            "SELECT * FROM op_log WHERE op_id=?", (op_id,)
        ).fetchone()
        if row:
            if row["request_hash"] != request_hash:
                raise Conflict(
                    f"op_id {op_id} was already used with different content"
                )
            return json.loads(row["result"])
        conn.execute(
            "INSERT INTO op_log (op_id,request_hash,result,voucher_id,created_at) "
            "VALUES (?,?,?,?,?)",
            (op_id, request_hash, "", None, V.now()),
        )
        return None

    @staticmethod
    def _finish_op(conn, op_id: str, result: dict, voucher_id: str) -> None:
        conn.execute(
            "UPDATE op_log SET result=?, voucher_id=? WHERE op_id=?",
            (json.dumps(result, ensure_ascii=False, sort_keys=True),
             voucher_id, op_id),
        )

    def _project(self, conn, project_id: str):
        row = conn.execute(
            "SELECT * FROM project_meta WHERE project_id=?", (project_id,)
        ).fetchone()
        if not row:
            raise NotFound(
                f"project {project_id} has not been imported on this ledger"
            )
        return row

    def _next_voucher_id(self, conn, kind: str, project_id: str) -> str:
        # School-issued ids embed both the school and the project so vouchers
        # minted on independent, never-connected ledgers (one file per project
        # per school, each with its own sequence) cannot collide when they
        # meet at the county.
        prefix = V.PREFIX[kind]
        like = f"{prefix}-{self.school}-{project_id}-%"
        n = conn.execute(
            "SELECT COUNT(*) c FROM vouchers WHERE id LIKE ?", (like,)
        ).fetchone()["c"] + 1
        vid = f"{prefix}-{self.school}-{project_id}-{n:06d}"
        while conn.execute(
            "SELECT 1 FROM vouchers WHERE id=?", (vid,)
        ).fetchone():
            n += 1
            vid = f"{prefix}-{self.school}-{project_id}-{n:06d}"
        return vid

    def _available_lots(self, conn) -> list:
        rows = conn.execute(
            "SELECT * FROM lots WHERE amount_cents - used_cents > 0 "
            "ORDER BY created_at, lot_id"
        ).fetchall()
        return [dict(r) for r in rows]

    def _allot(self, conn, amount: int, sources: list[dict] | None) -> list[dict]:
        """Resolve the requested amount to (lot_id, amount) uses.

        ``sources=None`` draws FIFO across every fund lot; explicit sources
        must name lots this ledger holds and stay within their remainders.
        """
        if sources is None:
            picks, remaining = [], amount
            for lot in self._available_lots(conn):
                if remaining == 0:
                    break
                take = min(remaining, lot["amount_cents"] - lot["used_cents"])
                picks.append({"lot_id": lot["lot_id"], "amount_cents": take})
                remaining -= take
            if remaining:
                raise SubsidyError(
                    f"insufficient spendable balance: short by {remaining} cents"
                )
            return picks
        picks = []
        total = 0
        seen = set()
        for s in sources:
            lot_id, part = s.get("lot_id"), s.get("amount_cents")
            if not lot_id or part is None:
                raise SubsidyError("each source needs lot_id and amount_cents")
            V.positive_int(part, "source amount_cents")
            if lot_id in seen:
                raise SubsidyError(f"lot {lot_id} listed more than once")
            seen.add(lot_id)
            lot = conn.execute(
                "SELECT * FROM lots WHERE lot_id=?", (lot_id,)
            ).fetchone()
            if not lot:
                raise NotFound(f"lot {lot_id} not found on this ledger")
            if part > lot["amount_cents"] - lot["used_cents"]:
                raise SubsidyError(
                    f"lot {lot_id} cannot supply {part} cents"
                )
            picks.append({"lot_id": lot_id, "amount_cents": part})
            total += part
        if total != amount:
            raise SubsidyError(
                f"sources total {total} cents but the operation needs {amount}"
            )
        return picks

    def _book_outbound(self, conn, voucher: dict, picks: list[dict]) -> None:
        self._insert_voucher(conn, voucher, "out")
        for p in picks:
            conn.execute(
                "INSERT INTO voucher_uses (voucher_id,lot_id,amount_cents) "
                "VALUES (?,?,?)",
                (voucher["id"], p["lot_id"], p["amount_cents"]),
            )
            conn.execute(
                "UPDATE lots SET used_cents = used_cents + ? WHERE lot_id=?",
                (p["amount_cents"], p["lot_id"]),
            )

    @staticmethod
    def _insert_voucher(conn, voucher: dict, direction: str) -> None:
        conn.execute(
            "INSERT INTO vouchers (id,kind,direction,project_id,amount_cents,payer,"
            "payee,predecessor,slip_id,hash,payload,issued_at,booked_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (voucher["id"], voucher["kind"], direction, voucher["project_id"],
             voucher["amount_cents"], voucher.get("payer"), voucher.get("payee"),
             voucher.get("predecessor"), voucher.get("slip_id"), voucher["hash"],
             json.dumps(voucher, ensure_ascii=False, sort_keys=True),
             voucher["issued_at"], V.now()),
        )

    # -------------------------------------------------------------- receiving
    def receive_voucher(self, voucher: dict) -> dict:
        """Book an inbound appropriation or transfer voucher.

        Rules: only the designated payee may book it; a voucher books at most
        once; an exact resend returns the original outcome; the same identity
        with changed content is rejected while the first record is kept.
        """
        self._validate_voucher_shape(voucher)
        if voucher["payee"] != self.school:
            raise WrongRecipient(
                f"voucher {voucher['id']} is payable to {voucher['payee']}, "
                f"not {self.school}"
            )
        if voucher["kind"] not in (V.APPROPRIATION, V.TRANSFER):
            raise SubsidyError(
                f"a school can only receive {V.APPROPRIATION} or {V.TRANSFER} vouchers"
            )
        db = self._db(voucher["project_id"])
        with db.write() as conn:
            self._project(conn, voucher["project_id"])
            existing = conn.execute(
                "SELECT * FROM vouchers WHERE id=?", (voucher["id"],)
            ).fetchone()
            if existing:
                if existing["hash"] != voucher["hash"]:
                    raise Conflict(
                        f"voucher {voucher['id']} already booked with different content"
                    )
                return {"voucher_id": voucher["id"], "already_booked": True}
            # An inbound transfer may arrive before this laptop ever saw the
            # sender's matching outbound record: the sealed voucher itself is
            # authoritative, so missing local paperwork never blocks booking.
            self._insert_voucher(conn, voucher, "in")
            conn.execute(
                "INSERT INTO lots (lot_id,source_voucher,amount_cents,used_cents,created_at) "
                "VALUES (?,?,?,0,?)",
                (voucher["id"], voucher["id"], voucher["amount_cents"], V.now()),
            )
            return {"voucher_id": voucher["id"], "already_booked": False,
                    "lot_id": voucher["id"], "amount_cents": voucher["amount_cents"]}

    @staticmethod
    def _validate_voucher_shape(voucher: dict) -> None:
        for f in ("id", "kind", "project_id", "amount_cents", "payee", "hash",
                  "issued_at", "schema_version"):
            if f not in voucher:
                raise SubsidyError(f"voucher missing field: {f}")
        if voucher["schema_version"] != V.SCHEMA_VERSION:
            raise SubsidyError("unsupported voucher schema_version")
        if voucher["kind"] not in V.VOUCHER_TYPES:
            raise SubsidyError(f"unknown voucher kind: {voucher['kind']}")
        if not V.hash_matches(voucher):
            raise SubsidyError(
                f"voucher {voucher.get('id')} hash does not match its content"
            )
        V.positive_int(voucher["amount_cents"], "amount_cents")

    # ------------------------------------------------------------- outbound
    def reimburse(self, request: dict) -> dict:
        op_id = request.get("op_id")
        project_id = request.get("project_id")
        slip_id = request.get("slip_id")
        amount = request.get("amount_cents")
        sources = request.get("sources")
        if not project_id or not slip_id:
            raise SubsidyError("project_id and slip_id are required")
        V.positive_int(amount, "amount_cents")
        body = {"op": "reimburse", "project_id": project_id, "slip_id": slip_id,
                "amount_cents": amount, "sources": sources}
        db = self._db(project_id)
        with db.write() as conn:
            prior = self._begin_op(conn, op_id, body)
            if prior is not None:
                return prior
            self._project(conn, project_id)
            slip = conn.execute(
                "SELECT * FROM eligible_slips WHERE slip_id=?", (slip_id,)
            ).fetchone()
            if not slip:
                raise NotFound(
                    f"slip {slip_id} is not eligible for this school on project "
                    f"{project_id}"
                )
            if slip["used_cents"] + amount > slip["cap_cents"]:
                raise SubsidyError(
                    f"reimbursing {amount} would exceed slip {slip_id} cap "
                    f"{slip['cap_cents']} (already used {slip['used_cents']})"
                )
            picks = self._allot(conn, amount, sources)
            vid = self._next_voucher_id(conn, V.REIMBURSEMENT, project_id)
            voucher = V.seal({
                "schema_version": V.SCHEMA_VERSION,
                "id": vid,
                "kind": V.REIMBURSEMENT,
                "project_id": project_id,
                "amount_cents": amount,
                "payer": self.school,
                "payee": slip["payer_school"],
                "slip_id": slip_id,
                "sources": picks,
                "issued_at": V.now(),
            })
            self._book_outbound(conn, voucher, picks)
            conn.execute(
                "UPDATE eligible_slips SET used_cents = used_cents + ? WHERE slip_id=?",
                (amount, slip_id),
            )
            result = {"voucher": voucher, "uses": picks}
            self._finish_op(conn, op_id, result, vid)
            return result

    def transfer(self, request: dict) -> dict:
        return self._move(request, V.TRANSFER)

    def return_funds(self, request: dict) -> dict:
        return self._move(request, V.RETURN)

    def _move(self, request: dict, kind: str) -> dict:
        op_id = request.get("op_id")
        project_id = request.get("project_id")
        amount = request.get("amount_cents")
        sources = request.get("sources")
        to_school = request.get("to_school")
        if not project_id:
            raise SubsidyError("project_id is required")
        V.positive_int(amount, "amount_cents")
        if kind == V.TRANSFER:
            if not to_school or to_school == self.school:
                raise SubsidyError(
                    "to_school must name a different receiving school"
                )
            payee = to_school
        else:
            payee, to_school = V.COUNTY_ID, V.COUNTY_ID
        body = {"op": kind, "project_id": project_id, "amount_cents": amount,
                "to_school": to_school, "sources": sources}
        db = self._db(project_id)
        with db.write() as conn:
            prior = self._begin_op(conn, op_id, body)
            if prior is not None:
                return prior
            self._project(conn, project_id)
            picks = self._allot(conn, amount, sources)
            vid = self._next_voucher_id(conn, kind, project_id)
            voucher = V.seal({
                "schema_version": V.SCHEMA_VERSION,
                "id": vid,
                "kind": kind,
                "project_id": project_id,
                "amount_cents": amount,
                "payer": self.school,
                "payee": payee,
                # Each spent lot is itself an inbound voucher; listing them
                # lets the county prove the origin without a shared database.
                "sources": picks,
                "issued_at": V.now(),
            })
            self._book_outbound(conn, voucher, picks)
            result = {"voucher": voucher, "uses": picks}
            self._finish_op(conn, op_id, result, vid)
            return result

    # --------------------------------------------------------------- views
    def balance(self, project_id: str) -> dict:
        db = self._db(project_id)
        with db.read() as conn:
            self._project(conn, project_id)
            received = conn.execute(
                "SELECT COALESCE(SUM(amount_cents),0) s FROM vouchers WHERE direction='in'"
            ).fetchone()["s"]
            reimbursed = conn.execute(
                "SELECT COALESCE(SUM(amount_cents),0) s FROM vouchers "
                "WHERE kind='reimbursement' AND direction='out'"
            ).fetchone()["s"]
            transferred = conn.execute(
                "SELECT COALESCE(SUM(amount_cents),0) s FROM vouchers "
                "WHERE kind='transfer' AND direction='out'"
            ).fetchone()["s"]
            returned = conn.execute(
                "SELECT COALESCE(SUM(amount_cents),0) s FROM vouchers "
                "WHERE kind='return' AND direction='out'"
            ).fetchone()["s"]
            available = sum(
                max(0, r["amount_cents"] - r["used_cents"])
                for r in conn.execute("SELECT * FROM lots")
            )
            lots = [dict(r) for r in conn.execute(
                "SELECT lot_id,source_voucher,amount_cents,used_cents,"
                "amount_cents-used_cents AS remaining_cents FROM lots "
                "ORDER BY created_at, lot_id"
            )]
            slips = self._my_slips(conn)
            return {
                "school": self.school,
                "project_id": project_id,
                "received_cents": received,
                "reimbursed_cents": reimbursed,
                "transferred_out_cents": transferred,
                "returned_cents": returned,
                "available_cents": available,
                "lots": lots,
                "eligible_slips": slips,
            }

    def list_vouchers(self, project_id: str, direction: str | None = None) -> list[dict]:
        db = self._db(project_id)
        with db.read() as conn:
            self._project(conn, project_id)
            sql = "SELECT id FROM vouchers"
            params = []
            if direction:
                sql += " WHERE direction=?"
                params.append(direction)
            sql += " ORDER BY booked_at, id"
            ids = [r["id"] for r in conn.execute(sql, params)]
            return [self.get_voucher(project_id, vid) for vid in ids]

    def get_voucher(self, project_id: str, voucher_id: str) -> dict:
        db = self._db(project_id)
        with db.read() as conn:
            row = conn.execute(
                "SELECT * FROM vouchers WHERE id=?", (voucher_id,)
            ).fetchone()
            if not row:
                raise NotFound(f"voucher {voucher_id} not found on this ledger")
            return self._stored_voucher(conn, row)

    @staticmethod
    def _stored_voucher(conn, row) -> dict:
        # Round-trip the exact sealed document that was handed over, then
        # verify its stored fingerprint still matches the bytes we keep.
        voucher = json.loads(row["payload"])
        if voucher.get("hash") != row["hash"] or not V.hash_matches(voucher):
            raise SubsidyError(f"stored voucher {row['id']} fails integrity check")
        return voucher

    # ------------------------------------------------------------- handover
    def export_bundle(self, project_id: str, voucher_ids: list[str] | None = None,
                      direction: str = "out") -> dict:
        """Export vouchers for handover.

        ``direction='out'`` (default) yields every voucher this school
        originated - the paperwork the county reconciles.  ``direction='in'``
        yields the inbound transfer vouchers this school has booked, which the
        county treats as receiver receipts that confirm in-transit lots.
        """
        if voucher_ids is None:
            vouchers = self.list_vouchers(project_id, direction)
        else:
            vouchers = [self.get_voucher(project_id, vid) for vid in voucher_ids]
        return {
            "schema_version": V.SCHEMA_VERSION,
            "project_id": project_id,
            "from_school": self.school,
            "direction": direction,
            "vouchers": vouchers,
            "exported_at": V.now(),
        }

    def export_receipt_bundle(self, project_id: str) -> dict:
        """Inbound transfer bookings wrapped as county receipt envelopes."""
        inbound = [
            v for v in self.list_vouchers(project_id, "in")
            if v["kind"] == V.TRANSFER
        ]
        return {
            "schema_version": V.SCHEMA_VERSION,
            "project_id": project_id,
            "from_school": self.school,
            "vouchers": [{"voucher": v, "as": "receipt"} for v in inbound],
            "exported_at": V.now(),
        }
