"""County finance office: project opening, appropriations and reconciliation.

The county keeps its own SQLite ledger, independent of every school ledger.
Its distinctive job is *out-of-order reconciliation*:

* a school voucher may arrive before the upstream voucher it draws on; such a
  voucher is stored as ``pending`` and retried automatically whenever more
  paperwork lands, so a later delivery unblocks the chain;
* a voucher whose predecessors are present but whose content is illegal
  (over cap, over balance, wrong school, reused identity with another body)
  is ``rejected`` and stays rejected, and the earlier accepted record is
  preserved;
* only verified, already-deducted returns flow back into the budget that may
  be re-appropriated - a quiet school never loses its money by itself.

Verification is pure ledger reasoning over the sealed vouchers: the county
uses no shared database with the schools and no shared clock.  The original
course-pay database is read only to validate the eligibility registry when a
project is opened.
"""

from __future__ import annotations

import json
import os
import sqlite3

from . import vouchers as V
from .db import LedgerDB
from .errors import Conflict, NotFound, SubsidyError, VoucherRejected

_HERE = os.path.dirname(os.path.abspath(__file__))
COUNTY_SCHEMA = os.path.join(_HERE, "schema_county.sql")


class CountyService:
    def __init__(self, db_path: str, coursepay_db_path: str | None = None):
        self.db = LedgerDB(db_path, COUNTY_SCHEMA)
        self.coursepay_db_path = coursepay_db_path

    # ---------------------------------------------------------- course-pay io
    def _load_closed_slip(self, slip_id: str) -> dict:
        if not self.coursepay_db_path:
            raise SubsidyError(
                "county service needs coursepay_db_path to validate slips"
            )
        uri = "file:" + os.path.abspath(self.coursepay_db_path) + "?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=15)
        except sqlite3.OperationalError as e:
            raise SubsidyError(
                f"cannot open course-pay database {self.coursepay_db_path}: {e}"
            )
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT id,payee_school,payer_school,status,total_cents "
                "FROM slips WHERE id=?", (slip_id,)
            ).fetchone()
        except sqlite3.OperationalError as e:
            raise SubsidyError(
                f"course-pay database {self.coursepay_db_path} is not a valid "
                f"course-pay ledger: {e}"
            )
        finally:
            conn.close()
        if not row:
            raise NotFound(f"course-pay slip {slip_id} does not exist")
        if row["status"] != "closed":
            raise SubsidyError(f"slip {slip_id} is not closed")
        if row["total_cents"] <= 0:
            raise SubsidyError(f"slip {slip_id} has no positive amount")
        return dict(row)

    # ------------------------------------------------------------- projects
    def open_project(self, request: dict) -> dict:
        op_id = request.get("op_id")
        total = request.get("total_cents")
        slips = request.get("slips")
        project_id = request.get("project_id")
        if not op_id:
            raise SubsidyError("op_id is required for every mutation")
        if not project_id:
            raise SubsidyError("project_id is required")
        V.positive_int(total, "total_cents")
        if not isinstance(slips, list) or not slips:
            raise SubsidyError("slips must be a non-empty list of slip ids")
        body = {"op": "open_project", "project_id": project_id,
                "total_cents": total, "slips": sorted(slips)}
        with self.db.write() as conn:
            prior = self._begin_op(conn, op_id, body)
            if prior is not None:
                return prior
            if conn.execute(
                "SELECT 1 FROM projects WHERE project_id=?", (project_id,)
            ).fetchone():
                raise Conflict(f"project {project_id} already exists")
            registry = []
            seen = set()
            for slip_id in slips:
                if slip_id in seen:
                    raise SubsidyError(f"slip {slip_id} listed twice")
                seen.add(slip_id)
                other = conn.execute(
                    "SELECT project_id FROM project_slips WHERE slip_id=?",
                    (slip_id,),
                ).fetchone()
                if other:
                    raise Conflict(
                        f"slip {slip_id} already belongs to project "
                        f"{other['project_id']}"
                    )
                slip = self._load_closed_slip(slip_id)
                # Cap is the amount carried at opening; later adjustment
                # slips never change it.
                registry.append({
                    "slip_id": slip_id,
                    "payer_school": slip["payee_school"],
                    "cap_cents": slip["total_cents"],
                })
            registry.sort(key=lambda e: e["slip_id"])
            package = self._build_package(project_id, total, registry)
            conn.execute(
                "INSERT INTO projects (project_id,total_cents,package_hash,created_at) "
                "VALUES (?,?,?,?)",
                (project_id, total, package["hash"], V.now()),
            )
            for e in registry:
                conn.execute(
                    "INSERT INTO project_slips (project_id,slip_id,payer_school,cap_cents) "
                    "VALUES (?,?,?,?)",
                    (project_id, e["slip_id"], e["payer_school"], e["cap_cents"]),
                )
            result = {"project_id": project_id, "package": package}
            self._finish_op(conn, op_id, result, None)
            return result

    @staticmethod
    def _build_package(project_id: str, total: int, registry: list[dict]) -> dict:
        package = {
            "schema_version": V.SCHEMA_VERSION,
            "project_id": project_id,
            "total_cents": total,
            "slips": registry,
            "created_at": V.now(),
        }
        return V.seal(package)

    def project_package(self, project_id: str) -> dict:
        with self.db.read() as conn:
            project = self._project(conn, project_id)
            registry = [dict(r) for r in conn.execute(
                "SELECT slip_id,payer_school,cap_cents FROM project_slips "
                "WHERE project_id=? ORDER BY slip_id", (project_id,)
            )]
        package = self._build_package(
            project_id, project["total_cents"], registry
        )
        if package["hash"] != project["package_hash"]:
            # Registry is immutable; a different hash means local damage.
            raise SubsidyError(
                f"project {project_id} registry no longer matches its sealed package"
            )
        return package

    # -------------------------------------------------------- appropriations
    def appropriate(self, request: dict) -> dict:
        op_id = request.get("op_id")
        project_id = request.get("project_id")
        school = request.get("school")
        amount = request.get("amount_cents")
        if not op_id:
            raise SubsidyError("op_id is required for every mutation")
        if not project_id or not school:
            raise SubsidyError("project_id and school are required")
        V.positive_int(amount, "amount_cents")
        body = {"op": "appropriate", "project_id": project_id, "school": school,
                "amount_cents": amount}
        with self.db.write() as conn:
            prior = self._begin_op(conn, op_id, body)
            if prior is not None:
                return prior
            self._project(conn, project_id)
            available = self._available_cents(conn, project_id)
            if amount > available:
                raise SubsidyError(
                    f"cannot appropriate {amount}: only {available} cents free "
                    f"(unallocated budget plus verified returns)"
                )
            vid = self._next_voucher_id(conn, V.APPROPRIATION)
            voucher = V.seal({
                "schema_version": V.SCHEMA_VERSION,
                "id": vid,
                "kind": V.APPROPRIATION,
                "project_id": project_id,
                "amount_cents": amount,
                "payer": V.COUNTY_ID,
                "payee": school,
                "issued_at": V.now(),
            })
            self._insert_voucher(conn, voucher, "verified")
            conn.execute(
                "INSERT INTO lots (lot_id,project_id,school,source_voucher,"
                "amount_cents,used_cents,confirmed) VALUES (?,?,?,?,?,0,1)",
                (vid, project_id, school, vid, amount),
            )
            result = {"voucher": voucher}
            self._finish_op(conn, op_id, result, vid)
            return result

    # ------------------------------------------------------------ intake
    def submit_voucher(self, voucher: dict) -> dict:
        """Strict single-item intake; raises on rejected content."""
        outcome = self.submit_bundle({"vouchers": [voucher]})["results"][0]
        if outcome["status"] == "rejected":
            reason = outcome.get("reason")
            if reason is None:
                # An exact resend of an already-rejected identity: recover
                # the stored rejection reason rather than the duplicate flag.
                with self.db.read() as conn:
                    row = conn.execute(
                        "SELECT reject_reason FROM vouchers WHERE id=?",
                        (voucher.get("id"),),
                    ).fetchone()
                reason = (row["reject_reason"].partition(":")[0]
                          if row and row["reject_reason"] else "REJECTED")
            raise VoucherRejected(reason, voucher.get("id", "?"))
        return outcome

    def submit_bundle(self, bundle: dict) -> dict:
        """Accept a batch of school vouchers.

        Never raises for business-level rejection: every voucher gets an
        individual outcome (accepted for verification/pending, duplicate,
        conflict, or rejected with a reason).  A fixed-point pass after intake
        promotes anything whose predecessors have now arrived.
        """
        results = []
        vouchers = bundle.get("vouchers")
        if not isinstance(vouchers, list):
            raise SubsidyError("bundle needs a vouchers list")
        project_id = None
        with self.db.write() as conn:
            for entry in vouchers:
                # Entries are either a bare voucher or an envelope
                # {"voucher": ..., "as": "receipt"}.  The envelope labels the
                # receiver's booking of an inbound transfer without mutating
                # the sealed document (mutating it would change its hash).
                if isinstance(entry, dict) and "voucher" in entry and \
                        set(entry) <= {"voucher", "as"}:
                    voucher, as_role = entry["voucher"], entry.get("as")
                else:
                    voucher, as_role = entry, None
                if isinstance(voucher, dict):
                    project_id = voucher.get("project_id", project_id)
                if as_role == "receipt":
                    results.append(self._intake_receipt(conn, voucher))
                else:
                    results.append(self._intake_one(conn, voucher))
            self._settle_pending(conn, project_id)
            # The fixed-point pass may have promoted or rejected vouchers
            # whose intake result was "pending"; report their final status.
            for result in results:
                vid = result.get("voucher_id")
                if result.get("status") == "pending" and vid:
                    row = conn.execute(
                        "SELECT status,reject_reason FROM vouchers WHERE id=?",
                        (vid,),
                    ).fetchone()
                    if row and row["status"] != "pending":
                        result["status"] = row["status"]
                        result.pop("accepted", None)
                        if row["status"] == "rejected":
                            reason, _, detail = row["reject_reason"].partition(": ")
                            result["reason"] = reason
                            result["detail"] = detail
        return {"results": results}

    def receive_transfer(self, voucher: dict) -> dict:
        """Record a receiving school's booking of an inbound transfer."""
        with self.db.write() as conn:
            outcome = self._intake_receipt(conn, voucher)
            self._settle_pending(conn, voucher.get("project_id"))
        return outcome

    def _intake_receipt(self, conn, voucher: dict) -> dict:
        if not isinstance(voucher, dict):
            return {"voucher_id": None, "status": "rejected",
                    "reason": "NOT_A_VOUCHER", "detail": "entry is not an object"}
        vid = voucher.get("id", "?")
        try:
            self._validate_shape(voucher)
        except SubsidyError as e:
            return {"voucher_id": vid, "status": "rejected",
                    "reason": "MALFORMED", "detail": str(e)}
        if voucher["kind"] != V.TRANSFER:
            return {"voucher_id": vid, "status": "rejected",
                    "reason": "NOT_A_TRANSFER",
                    "detail": "inbound receipts only apply to transfer vouchers"}
        existing = conn.execute(
            "SELECT * FROM voucher_receipts WHERE voucher_id=?", (vid,)
        ).fetchone()
        if existing:
            return {"voucher_id": vid, "status": "receipt_recorded",
                    "already_recorded": True}
        transfer = conn.execute(
            "SELECT * FROM vouchers WHERE id=?", (vid,)
        ).fetchone()
        if not transfer:
            # The sender's transfer voucher has not arrived yet; keep the
            # receipt so the transfer can confirm automatically later.
            conn.execute(
                "INSERT INTO voucher_receipts (voucher_id,receiver,received_at) "
                "VALUES (?,?,?)", (vid, voucher["payee"], V.now())
            )
            return {"voucher_id": vid, "status": "receipt_held",
                    "detail": "transfer voucher itself not yet received"}
        if transfer["hash"] != voucher["hash"]:
            conn.execute(
                "INSERT INTO voucher_conflicts (voucher_id,received_hash,accepted_hash,"
                "detail,received_at) VALUES (?,?,?,?,?)",
                (vid, voucher["hash"], transfer["hash"],
                 "receipt content conflicts with the accepted transfer voucher",
                 V.now()),
            )
            return {"voucher_id": vid, "status": "conflict",
                    "reason": "IDENTITY_CONTENT_CONFLICT",
                    "detail": "original accepted record retained"}
        if transfer["payee"] != voucher["payee"]:
            return {"voucher_id": vid, "status": "rejected",
                    "reason": "WRONG_RECIPIENT",
                    "detail": f"transfer {vid} is payable to {transfer['payee']}"}
        conn.execute(
            "INSERT OR IGNORE INTO voucher_receipts (voucher_id,receiver,received_at) "
            "VALUES (?,?,?)", (vid, voucher["payee"], V.now())
        )
        if transfer["status"] == "verified":
            conn.execute(
                "UPDATE lots SET confirmed=1 WHERE lot_id=? AND confirmed=0", (vid,)
            )
        return {"voucher_id": vid, "status": "receipt_recorded"}

    def _intake_one(self, conn, voucher: dict) -> dict:
        if not isinstance(voucher, dict):
            return {"voucher_id": None, "status": "rejected",
                    "reason": "NOT_A_VOUCHER", "detail": "entry is not an object"}
        vid = voucher.get("id", "?")
        try:
            self._validate_shape(voucher)
        except SubsidyError as e:
            return {"voucher_id": vid, "status": "rejected",
                    "reason": "MALFORMED", "detail": str(e)}
        existing = conn.execute(
            "SELECT * FROM vouchers WHERE id=?", (voucher["id"],)
        ).fetchone()
        if existing:
            if existing["hash"] == voucher["hash"]:
                return {"voucher_id": vid, "status": existing["status"],
                        "already_recorded": True}
            return self._record_conflict(conn, vid, voucher["hash"],
                                         existing["hash"],
                                         "same identity with conflicting content; "
                                         "original record kept")
        # A conflicting variant may already have been quarantined while the
        # genuine document was still in transit: the first accepted identity
        # always wins, so only an exact replay of either already-seen body is
        # idempotent; any new body is another conflict.
        prior_conflict = conn.execute(
            "SELECT * FROM voucher_conflicts WHERE voucher_id=? ORDER BY id LIMIT 1",
            (vid,),
        ).fetchone()
        if prior_conflict:
            known = {prior_conflict["received_hash"], prior_conflict["accepted_hash"]}
            if voucher["hash"] in known:
                return {"voucher_id": vid, "status": "conflict",
                        "already_recorded": True,
                        "reason": "IDENTITY_CONTENT_CONFLICT",
                        "detail": "this variant was recorded earlier; original retained"}
            return self._record_conflict(
                conn, vid, voucher["hash"], prior_conflict["accepted_hash"],
                "another conflicting body for an already contested identity"
            )
        if not conn.execute(
            "SELECT 1 FROM projects WHERE project_id=?", (voucher["project_id"],)
        ).fetchone():
            return self._store_rejected(
                conn, voucher, "UNKNOWN_PROJECT",
                f"project {voucher['project_id']} is not open at the county"
            )
        if voucher["kind"] == V.APPROPRIATION:
            # Appropriations are issued by the county itself; an unseen one
            # cannot be a legitimate school submission.
            return self._store_rejected(
                conn, voucher, "UNKNOWN_APPROPRIATION",
                "county never issued this appropriation voucher"
            )
        self._insert_voucher(conn, voucher, "pending")
        return {"voucher_id": vid, "status": "pending", "accepted": True}

    @staticmethod
    def _record_conflict(conn, vid: str, received_hash: str,
                         accepted_hash: str, detail: str) -> dict:
        conn.execute(
            "INSERT INTO voucher_conflicts (voucher_id,received_hash,accepted_hash,"
            "detail,received_at) VALUES (?,?,?,?,?)",
            (vid, received_hash, accepted_hash, detail, V.now()),
        )
        return {"voucher_id": vid, "status": "conflict",
                "reason": "IDENTITY_CONTENT_CONFLICT",
                "detail": "original accepted record retained"}

    @staticmethod
    def _store_rejected(conn, voucher: dict, reason: str, detail: str) -> dict:
        conn.execute(
            "INSERT INTO vouchers (id,kind,project_id,amount_cents,payer,payee,"
            "predecessor,slip_id,hash,payload,issued_at,received_at,status,reject_reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (voucher["id"], voucher["kind"], voucher["project_id"],
             voucher["amount_cents"], voucher.get("payer"), voucher.get("payee"),
             voucher.get("predecessor"), voucher.get("slip_id"), voucher["hash"],
             json.dumps(voucher, ensure_ascii=False, sort_keys=True),
             voucher["issued_at"], V.now(), "rejected", f"{reason}: {detail}"),
        )
        return {"voucher_id": voucher["id"], "status": "rejected",
                "reason": reason, "detail": detail}

    @staticmethod
    def _validate_shape(voucher: dict) -> None:
        for f in ("id", "kind", "project_id", "amount_cents", "payer", "payee",
                  "hash", "issued_at", "schema_version"):
            if f not in voucher:
                raise SubsidyError(f"voucher missing field: {f}")
        if voucher["schema_version"] != V.SCHEMA_VERSION:
            raise SubsidyError("unsupported voucher schema_version")
        if voucher["kind"] not in V.VOUCHER_TYPES:
            raise SubsidyError(f"unknown voucher kind: {voucher['kind']}")
        if not V.hash_matches(voucher):
            raise SubsidyError("voucher hash does not match its content")
        V.positive_int(voucher["amount_cents"], "amount_cents")
        if voucher["kind"] in (V.TRANSFER, V.RETURN, V.REIMBURSEMENT):
            sources = voucher.get("sources")
            if not isinstance(sources, list) or not sources:
                raise SubsidyError(
                    f"{voucher['kind']} voucher must list its funding sources"
                )
            total = 0
            for s in sources:
                V.positive_int(s.get("amount_cents"), "source amount_cents")
                if not s.get("lot_id"):
                    raise SubsidyError("each source needs a lot_id")
                total += s["amount_cents"]
            if total != voucher["amount_cents"]:
                raise SubsidyError(
                    "voucher sources do not sum to its amount_cents"
                )

    # --------------------------------------------------- fixed-point checking
    def _settle_pending(self, conn, project_id: str | None) -> None:
        """Re-check pending vouchers until no further progress is possible.

        Each pass promotes every voucher whose predecessors are now verified
        and whose content is legal; rejected vouchers are removed from the
        queue.  The remaining pending set is exactly the paperwork whose
        necessary antecedents have not arrived yet.
        """
        while True:
            rows = conn.execute(
                "SELECT * FROM vouchers WHERE status='pending'"
                + (" AND project_id=?" if project_id else ""),
                (project_id,) if project_id else (),
            ).fetchall()
            if not rows:
                return
            progressed = False
            for row in rows:
                verdict = self._verify_one(conn, dict(row))
                if verdict == "verified":
                    progressed = True
                elif verdict == "rejected":
                    progressed = True
                # "pending": still missing antecedents, try again next pass
            if not progressed:
                return

    def _verify_one(self, conn, voucher: dict) -> str:
        kind = voucher["kind"]
        payload = json.loads(voucher["payload"])
        sources = payload.get("sources", [])
        # All source lots must exist at the payer school and be confirmed by
        # a verified inbound voucher; otherwise a prerequisite is missing.
        picks = []
        for s in sources:
            lot = conn.execute(
                "SELECT * FROM lots WHERE lot_id=? AND school=? AND project_id=?",
                (s["lot_id"], voucher["payer"], voucher["project_id"]),
            ).fetchone()
            if not lot:
                return "pending"  # upstream handover voucher missing
            if lot["confirmed"] != 1:
                return "pending"
            if s["amount_cents"] > lot["amount_cents"] - lot["used_cents"]:
                return self._reject(
                    conn, voucher, "INSUFFICIENT_BALANCE",
                    f"lot {lot['lot_id']} cannot supply {s['amount_cents']} cents"
                )
            picks.append((dict(lot), s["amount_cents"]))
        if kind == V.TRANSFER:
            if voucher["payee"] in (V.COUNTY_ID, voucher["payer"]):
                return self._reject(conn, voucher, "BAD_PAYEE",
                                    "transfer needs another school as payee")
        elif kind == V.RETURN:
            if voucher["payee"] != V.COUNTY_ID:
                return self._reject(conn, voucher, "BAD_PAYEE",
                                    "return voucher must name the county")
        elif kind == V.REIMBURSEMENT:
            slip_row = conn.execute(
                "SELECT * FROM project_slips WHERE project_id=? AND slip_id=?",
                (voucher["project_id"], voucher["slip_id"]),
            ).fetchone()
            if not slip_row:
                return self._reject(
                    conn, voucher, "INELIGIBLE_SLIP",
                    f"slip {voucher['slip_id']} is not registered on this project"
                )
            if slip_row["payer_school"] != voucher["payer"]:
                return self._reject(
                    conn, voucher, "WRONG_SCHOOL",
                    f"only {slip_row['payer_school']} may claim slip "
                    f"{voucher['slip_id']}"
                )
            already = conn.execute(
                "SELECT COALESCE(SUM(amount_cents),0) s FROM vouchers "
                "WHERE slip_id=? AND project_id=? AND status='verified' "
                "AND kind='reimbursement'",
                (voucher["slip_id"], voucher["project_id"]),
            ).fetchone()["s"]
            if already + voucher["amount_cents"] > slip_row["cap_cents"]:
                return self._reject(
                    conn, voucher, "CAP_EXCEEDED",
                    f"slip {voucher['slip_id']} cap {slip_row['cap_cents']} "
                    f"would be exceeded (already {already})"
                )
        # Legal and complete: apply the money movement atomically.
        self._apply_verified(conn, voucher, picks)
        return "verified"

    def _apply_verified(self, conn, voucher: dict, picks: list) -> None:
        for lot, amount in picks:
            conn.execute(
                "UPDATE lots SET used_cents = used_cents + ? WHERE lot_id=?",
                (amount, lot["lot_id"]),
            )
            conn.execute(
                "INSERT INTO voucher_uses (voucher_id,lot_id,amount_cents) "
                "VALUES (?,?,?)", (voucher["id"], lot["lot_id"], amount)
            )
        if voucher["kind"] == V.TRANSFER:
            # The sender's money is already deducted via the picks above.
            # The receiving lot stays unconfirmed (in transit) until the
            # receiver's booking receipt arrives; a receipt that landed first
            # confirms it immediately.
            receipt = conn.execute(
                "SELECT 1 FROM voucher_receipts WHERE voucher_id=?",
                (voucher["id"],),
            ).fetchone()
            conn.execute(
                "INSERT INTO lots (lot_id,project_id,school,source_voucher,"
                "amount_cents,used_cents,confirmed) VALUES (?,?,?,?,?,0,?)",
                (voucher["id"], voucher["project_id"], voucher["payee"],
                 voucher["id"], voucher["amount_cents"], 1 if receipt else 0),
            )
        elif voucher["kind"] == V.RETURN:
            # Nothing new is spendable anywhere; the return restores the
            # county's re-appropriable pool via _available_cents.
            pass
        elif voucher["kind"] == V.REIMBURSEMENT:
            conn.execute(
                "UPDATE project_slips SET used_cents = used_cents + ? "
                "WHERE project_id=? AND slip_id=?",
                (voucher["amount_cents"], voucher["project_id"],
                 voucher["slip_id"]),
            )
        conn.execute(
            "UPDATE vouchers SET status='verified', reject_reason='' WHERE id=?",
            (voucher["id"],),
        )

    @staticmethod
    def _reject(conn, voucher: dict, reason: str, detail: str) -> str:
        conn.execute(
            "UPDATE vouchers SET status='rejected', reject_reason=? WHERE id=?",
            (f"{reason}: {detail}", voucher["id"]),
        )
        return "rejected"

    # -------------------------------------------------------------- views
    def _available_cents(self, conn, project_id: str) -> int:
        total = conn.execute(
            "SELECT total_cents FROM projects WHERE project_id=?", (project_id,)
        ).fetchone()["total_cents"]
        appropriated = conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) s FROM vouchers "
            "WHERE project_id=? AND kind='appropriation'", (project_id,)
        ).fetchone()["s"]
        returned = conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) s FROM vouchers "
            "WHERE project_id=? AND kind='return' AND status='verified'",
            (project_id,),
        ).fetchone()["s"]
        return total - appropriated + returned

    def project_view(self, project_id: str) -> dict:
        with self.db.read() as conn:
            project = self._project(conn, project_id)
            total = project["total_cents"]
            appropriated = conn.execute(
                "SELECT COALESCE(SUM(amount_cents),0) s FROM vouchers "
                "WHERE project_id=? AND kind='appropriation'", (project_id,)
            ).fetchone()["s"]
            returned = conn.execute(
                "SELECT COALESCE(SUM(amount_cents),0) s FROM vouchers "
                "WHERE project_id=? AND kind='return' AND status='verified'",
                (project_id,),
            ).fetchone()["s"]
            reimbursed = conn.execute(
                "SELECT COALESCE(SUM(amount_cents),0) s FROM vouchers "
                "WHERE project_id=? AND kind='reimbursement' AND status='verified'",
                (project_id,),
            ).fetchone()["s"]
            available = total - appropriated + returned
            # Outstanding unrecovered: every verified cent the county has
            # paid out minus what has come back and minus what is verified
            # spent on reimbursement.
            outstanding = appropriated - returned - reimbursed
            # Decompose the outstanding amount for the required three-way view.
            spendable = 0
            in_transit = 0
            for lot in conn.execute(
                "SELECT * FROM lots WHERE project_id=?", (project_id,)
            ):
                remaining = lot["amount_cents"] - lot["used_cents"]
                if lot["confirmed"]:
                    spendable += remaining
                else:
                    in_transit += remaining
            pending = [self._voucher_row(conn, r) for r in conn.execute(
                "SELECT * FROM vouchers WHERE project_id=? AND status='pending' "
                "ORDER BY received_at, id", (project_id,)
            )]
            rejected = [self._voucher_row(conn, r) for r in conn.execute(
                "SELECT * FROM vouchers WHERE project_id=? AND status='rejected' "
                "ORDER BY received_at, id", (project_id,)
            )]
            conflicts = [dict(r) for r in conn.execute(
                "SELECT * FROM voucher_conflicts ORDER BY received_at, id"
            )]
            schools = self._per_school(conn, project_id)
            slips = [dict(r) for r in conn.execute(
                "SELECT slip_id,payer_school,cap_cents,used_cents FROM project_slips "
                "WHERE project_id=? ORDER BY slip_id", (project_id,)
            )]
            return {
                "project_id": project_id,
                "total_cents": total,
                "appropriated_cents": appropriated,
                "verified_returned_cents": returned,
                "verified_reimbursed_cents": reimbursed,
                "available_to_appropriate_cents": available,
                "outstanding_unrecovered_cents": outstanding,
                "with_schools_spendable_cents": spendable,
                "in_transit_cents": in_transit,
                "schools": schools,
                "eligible_slips": slips,
                "pending_vouchers": pending,
                "rejected_vouchers": rejected,
                "identity_conflicts": conflicts,
            }

    def _per_school(self, conn, project_id: str) -> list[dict]:
        rows = conn.execute(
            "SELECT school, COALESCE(SUM(amount_cents),0) amt, "
            "COALESCE(SUM(used_cents),0) used FROM lots "
            "WHERE project_id=? AND confirmed=1 GROUP BY school ORDER BY school",
            (project_id,),
        ).fetchall()
        out = []
        for r in rows:
            out.append({
                "school": r["school"],
                "verified_lot_total_cents": r["amt"],
                "verified_spent_or_moved_cents": r["used"],
                "verified_spendable_cents": r["amt"] - r["used"],
            })
        return out

    def trace_appropriation(self, appropriation_id: str) -> dict:
        """Follow one appropriation through the verified transfer/return/spend DAG."""
        with self.db.read() as conn:
            root = conn.execute(
                "SELECT * FROM vouchers WHERE id=? AND kind='appropriation'",
                (appropriation_id,),
            ).fetchone()
            if not root:
                raise NotFound(f"appropriation {appropriation_id} not found")
            children = {}
            # Edges are voucher_uses: a downstream voucher draws on a lot that
            # an upstream voucher created.
            edges = conn.execute(
                "SELECT vu.voucher_id AS child, vu.lot_id AS lot, vu.amount_cents AS amt, "
                "v.kind AS kind, v.status AS status FROM voucher_uses vu "
                "JOIN vouchers v ON v.id = vu.voucher_id "
                "ORDER BY v.received_at, vu.id"
            ).fetchall()
            for e in edges:
                children.setdefault(e["lot"], []).append(dict(e))

            def walk(lot_id: str) -> dict:
                uses = []
                for e in children.get(lot_id, []):
                    node = {
                        "voucher_id": e["child"],
                        "kind": e["kind"],
                        "status": e["status"],
                        "amount_cents": e["amt"],
                    }
                    # Transfers create a new lot and continue the DAG;
                    # returns and reimbursements are terminal leaves.
                    if e["kind"] == V.TRANSFER:
                        node["next"] = walk(e["child"])
                    uses.append(node)
                return {"uses": uses}

            tree = walk(appropriation_id)
            return {
                "appropriation_id": appropriation_id,
                "project_id": root["project_id"],
                "school": root["payee"],
                "amount_cents": root["amount_cents"],
                "status": root["status"],
                "flow": tree,
            }

    def list_vouchers(self, project_id: str, status: str | None = None) -> list[dict]:
        with self.db.read() as conn:
            self._project(conn, project_id)
            sql = "SELECT * FROM vouchers WHERE project_id=?"
            params = [project_id]
            if status:
                sql += " AND status=?"
                params.append(status)
            sql += " ORDER BY received_at, id"
            return [self._voucher_row(conn, r) for r in conn.execute(sql, params)]

    @staticmethod
    def _voucher_row(conn, row) -> dict:
        out = {
            "voucher_id": row["id"],
            "kind": row["kind"],
            "project_id": row["project_id"],
            "amount_cents": row["amount_cents"],
            "payer": row["payer"],
            "payee": row["payee"],
            "status": row["status"],
            "received_at": row["received_at"],
        }
        if row["slip_id"]:
            out["slip_id"] = row["slip_id"]
        if row["status"] == "rejected" and row["reject_reason"]:
            out["reject_reason"] = row["reject_reason"]
        if row["status"] == "pending":
            out["missing"] = CountyService._pending_reason(conn, row)
        return out

    @staticmethod
    def _pending_reason(conn, row) -> list[str]:
        payload = json.loads(row["payload"])
        missing = []
        for s in payload.get("sources", []):
            lot = conn.execute(
                "SELECT 1 FROM lots WHERE lot_id=? AND school=? AND confirmed=1",
                (s["lot_id"], row["payer"]),
            ).fetchone()
            if not lot:
                missing.append(
                    f"antecedent voucher for lot {s['lot_id']} at {row['payer']}"
                )
        return missing

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _project(conn, project_id: str):
        row = conn.execute(
            "SELECT * FROM projects WHERE project_id=?", (project_id,)
        ).fetchone()
        if not row:
            raise NotFound(f"project {project_id} not found at the county")
        return row

    def _begin_op(self, conn, op_id: str, request: dict) -> dict | None:
        if not op_id:
            raise SubsidyError("op_id is required for every mutation")
        request_hash = V.fingerprint(request)
        row = conn.execute("SELECT * FROM op_log WHERE op_id=?", (op_id,)).fetchone()
        if row:
            if row["request_hash"] != request_hash:
                raise Conflict(f"op_id {op_id} was already used with different content")
            return json.loads(row["result"])
        conn.execute(
            "INSERT INTO op_log (op_id,request_hash,result,voucher_id,created_at) "
            "VALUES (?,?,?,?,?)",
            (op_id, request_hash, "", None, V.now()),
        )
        return None

    @staticmethod
    def _finish_op(conn, op_id: str, result: dict, voucher_id: str | None) -> None:
        conn.execute(
            "UPDATE op_log SET result=?, voucher_id=? WHERE op_id=?",
            (json.dumps(result, ensure_ascii=False, sort_keys=True),
             voucher_id, op_id),
        )

    def _next_voucher_id(self, conn, kind: str) -> str:
        prefix = V.PREFIX[kind]
        n = conn.execute(
            "SELECT COUNT(*) c FROM vouchers WHERE id LIKE ?", (prefix + "-%",)
        ).fetchone()["c"] + 1
        vid = f"{prefix}-{n:06d}"
        while conn.execute("SELECT 1 FROM vouchers WHERE id=?", (vid,)).fetchone():
            n += 1
            vid = f"{prefix}-{n:06d}"
        return vid

    @staticmethod
    def _insert_voucher(conn, voucher: dict, status: str) -> None:
        conn.execute(
            "INSERT INTO vouchers (id,kind,project_id,amount_cents,payer,payee,"
            "predecessor,slip_id,hash,payload,issued_at,received_at,status,reject_reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (voucher["id"], voucher["kind"], voucher["project_id"],
             voucher["amount_cents"], voucher.get("payer"), voucher.get("payee"),
             voucher.get("predecessor"), voucher.get("slip_id"), voucher["hash"],
             json.dumps(voucher, ensure_ascii=False, sort_keys=True),
             voucher["issued_at"], V.now(), status, ""),
        )
