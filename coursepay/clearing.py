"""Multi-school offset (netting) and simulated remittance clearing.

Two closed debt slips between the same two schools can point in opposite
directions, and chains of such debts can be settled *without bank transfers*
when every school's offset payable equals its offset receivable.  This module
runs on top of the frozen course-pay ledger:

* a closed, non-zero **statement** or **adjustment** slip is one independent
  debt.  A positive ``total_cents`` is paid by the payer school to the payee
  school; a negative adjustment is repaid by the payee to the payer for the
  absolute amount;
* the finance office registers partial/full remittances in positive integer
  cents.  Each remittance *reserves* its amount (in flight) until its single
  bank receipt arrives; success reduces the slip balance, failure releases it;
* an offset plan proposes per-slip offsets.  A feasible plan keeps every
  school's offset payable equal to its offset receivable, maximises the total
  offset and breaks ties in the submitted slip priority order;
* only schools that actually pay or receive on an offset line may confirm,
  every such school must confirm the same fixed detail, and posting books the
  whole plan atomically or refuses it if any slip can no longer cover it.

All mutations carry a caller ``op_id``: exact resends return the original
stored result, while the same op_id with a different body is rejected.  Every
mutation runs inside one ``BEGIN IMMEDIATE`` transaction, so concurrent
requests serialise and no cent is ever offset twice.
"""

from __future__ import annotations

import hashlib
import json

from .service import Conflict, NotFound, SettlementError, now


class ClearingConflict(Conflict):
    """A 409 that already carries its full structured JSON payload."""

    def __init__(self, payload):
        super().__init__(payload.get("error", "conflict"))
        self.payload = payload


# ---------------------------------------------------------------- canonical
def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def fingerprint(obj) -> str:
    return hashlib.sha256(canonical(obj).encode("utf-8")).hexdigest()


# --------------------------------------------------------- circulation solver
class _Edge:
    """Residual edge.  Original edges come in pairs (cap = residual)."""

    __slots__ = ("u", "v", "cap", "cost", "rev", "ref", "initial")

    def __init__(self, u, v, cap, cost, rev, ref):
        self.u = u
        self.v = v
        self.cap = cap
        self.cost = cost
        self.rev = rev          # index of the reverse edge in adj[v]
        self.ref = ref          # slip index for the forward edge, -1 for reverse
        self.initial = cap      # original residual capacity of the forward edge


def _negative_cycle(adj, n):
    """Bellman-Ford from distance 0 at every node; return one edge cycle.

    Uses the textbook reconstruction: after ``n`` relaxation passes any node
    relaxed on the last pass is reachable from a negative cycle, and walking
    its parent chain back ``n`` edges lands on that cycle.  Returning the
    cycle as an ordered list of edges lets the caller push one bottleneck
    amount around it.
    """
    dist = [0] * n
    parent = [None] * n
    updated = None
    for _ in range(n):
        updated = None
        for u in range(n):
            du = dist[u]
            for e in adj[u]:
                if e.cap > 0 and dist[e.v] > du + e.cost:
                    dist[e.v] = du + e.cost
                    parent[e.v] = e
                    updated = e.v
        if updated is None:
            return None
    # Walk back n edges so `x` is guaranteed to sit on the cycle itself,
    # never on a tail that merely leads into it.
    x = updated
    for _ in range(n):
        x = parent[x].u
    start = x
    cycle = []
    e = parent[x]
    while True:
        cycle.append(e)
        x = e.u
        if x == start:
            break
        e = parent[x]
    return cycle


def solve_offsets(capacities, edges):
    """Maximum balanced offset with lexicographic priority.

    ``edges`` is an ordered list of ``(tail, head, slip_index)`` in the
    submitted priority order; a slip edge goes from the cash *payer* school to
    the cash *payee* school.  ``capacities[i]`` bounds the amount that may be
    offset on slip ``i``.  Returns a list of offset amounts aligned with
    ``edges``.

    The residual graph is a pure circulation over school nodes, so every flow
    keeps per-school inflow equal to outflow (offset receivable = offset
    payable).  The objective is lexicographic with the total offset as its most
    significant term: first maximise ``sum(f)``, then among all maximum-total
    flows maximise ``f_0``, then ``f_1`` and so on.

    Edge ``i`` carries cost ``-B**m - B**(m-1-i)`` with ``B = m*C + 1`` (C the
    largest capacity).  For any residual cycle with ``D`` more forward than
    reverse edges, the uniform term contributes ``-B**m * D`` and the priority
    term's magnitude is strictly below ``B**m``; hence a cycle is negative iff
    it either grows the total (D > 0) or preserves the total while moving flow
    onto an earlier-priority slip (D == 0).  Cancelling negative cycles until
    none remain therefore yields the max-total, lex-optimal circulation.
    """
    m = len(edges)
    if m == 0:
        return []
    max_cap = max(capacities)
    if max_cap == 0:
        return [0] * m
    nodes = sorted({s for t, h, _ in edges for s in (t, h)})
    idx = {s: i for i, s in enumerate(nodes)}
    n = len(nodes)
    base = m * max_cap + 1
    uniform = base ** m
    adj = [[] for _ in range(n)]
    forward = []
    for i, (tail, head, _ref) in enumerate(edges):
        u, v = idx[tail], idx[head]
        weight = -uniform - base ** (m - 1 - i)
        fwd = _Edge(u, v, capacities[i], weight, len(adj[v]), i)
        rev = _Edge(v, u, 0, -weight, len(adj[u]), -1)
        adj[u].append(fwd)
        adj[v].append(rev)
        fwd.rev = len(adj[v]) - 1
        forward.append(fwd)

    while True:
        cycle = _negative_cycle(adj, n)
        if cycle is None:
            break
        push = min(e.cap for e in cycle)
        for e in cycle:
            e.cap -= push
            adj[e.v][e.rev].cap += push

    return [f.initial - f.cap for f in forward]


# ------------------------------------------------------------------ service
class ClearingService:
    def __init__(self, db):
        self.db = db

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _positive_int(body, field):
        value = body.get(field)
        if isinstance(value, bool) or not isinstance(value, int):
            raise SettlementError(f"{field} must be an integer number of cents")
        if value <= 0:
            raise SettlementError(f"{field} must be a positive integer number of cents")
        return value

    @staticmethod
    def _require_op(body):
        op_id = body.get("op_id")
        if not op_id:
            raise SettlementError("op_id is required for every mutation")
        return op_id

    def _begin_op(self, conn, op_id, body):
        request_hash = fingerprint(body)
        row = conn.execute("SELECT * FROM op_log WHERE op_id=?", (op_id,)).fetchone()
        if row:
            if row["request_hash"] != request_hash:
                raise Conflict(f"op_id {op_id} was already used with different content")
            return json.loads(row["result"])
        conn.execute(
            "INSERT INTO op_log (op_id,request_hash,result,created_at) VALUES (?,?,?,?)",
            (op_id, request_hash, "", now()),
        )
        return None

    @staticmethod
    def _finish_op(conn, op_id, result):
        conn.execute("UPDATE op_log SET result=? WHERE op_id=?",
                     (json.dumps(result, ensure_ascii=False, sort_keys=True), op_id))

    @staticmethod
    def _sums(conn, slip_id):
        rem = conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) s FROM remittances "
            "WHERE slip_id=? AND status='succeeded'", (slip_id,),
        ).fetchone()["s"]
        inflight = conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) s FROM remittances "
            "WHERE slip_id=? AND status='in_flight'", (slip_id,),
        ).fetchone()["s"]
        off = conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) s FROM offset_entries "
            "WHERE slip_id=?", (slip_id,),
        ).fetchone()["s"]
        return rem, inflight, off

    def _closed_debt(self, conn, slip_id):
        """Validate a closed, non-zero slip and return its cash direction."""
        row = conn.execute("SELECT * FROM slips WHERE id=?", (slip_id,)).fetchone()
        if not row:
            raise NotFound(f"slip {slip_id} not found")
        if row["status"] != "closed":
            raise Conflict(f"slip {slip_id} is not closed; only closed debts can be cleared")
        if row["total_cents"] == 0:
            raise Conflict(f"slip {slip_id} has zero amount and carries no debt")
        if row["total_cents"] > 0:
            payer, payee = row["payer_school"], row["payee_school"]
        else:
            payer, payee = row["payee_school"], row["payer_school"]
        return {
            "slip_id": slip_id, "kind": row["kind"],
            "recorded_total_cents": row["total_cents"],
            "debt_cents": abs(row["total_cents"]),
            "cash_payer": payer, "cash_payee": payee,
            "recorded_payer_school": row["payer_school"],
            "recorded_payee_school": row["payee_school"],
        }

    def _slip_balances(self, conn, slip_id):
        debt = self._closed_debt(conn, slip_id)
        remitted, in_flight, offset = self._sums(conn, slip_id)
        balance = debt["debt_cents"] - remitted - offset
        available = balance - in_flight
        return debt, {
            "debt_cents": debt["debt_cents"],
            "remitted_cents": remitted,
            "in_flight_cents": in_flight,
            "offset_cents": offset,
            "balance_cents": balance,
            "available_cents": available,
        }

    def _next_id(self, conn, table, prefix):
        n = conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"] + 1
        new_id = f"{prefix}-{n:04d}"
        while conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (new_id,)).fetchone():
            n += 1
            new_id = f"{prefix}-{n:04d}"
        return new_id

    # --------------------------------------------------------- remittances
    def register_remittance(self, body):
        op_id = self._require_op(body)
        slip_id = body.get("slip_id")
        if not slip_id:
            raise SettlementError("slip_id is required")
        amount = self._positive_int(body, "amount_cents")
        log_body = {"op": "register_remittance", "slip_id": slip_id,
                    "amount_cents": amount}
        with self.db.write() as conn:
            prior = self._begin_op(conn, op_id, log_body)
            if prior is not None:
                return prior
            debt = self._closed_debt(conn, slip_id)
            _, bal = self._slip_balances(conn, slip_id)
            if amount > bal["available_cents"]:
                raise Conflict(
                    f"cannot reserve {amount} cents on slip {slip_id}: only "
                    f"{bal['available_cents']} cents available"
                )
            rid = self._next_id(conn, "remittances", "RM")
            conn.execute(
                "INSERT INTO remittances (id,slip_id,amount_cents,status,created_at) "
                "VALUES (?,?,?,'in_flight',?)",
                (rid, slip_id, amount, now()),
            )
            result = {
                "remittance_id": rid, "slip_id": slip_id,
                "amount_cents": amount, "status": "in_flight",
                "cash_payer": debt["cash_payer"], "cash_payee": debt["cash_payee"],
            }
            self._finish_op(conn, op_id, result)
            return result

    def register_receipt(self, body):
        op_id = self._require_op(body)
        rid = body.get("remittance_id")
        result_name = body.get("result")
        if not rid:
            raise SettlementError("remittance_id is required")
        if result_name not in ("succeeded", "failed"):
            raise SettlementError("result must be 'succeeded' or 'failed'")
        detail = str(body.get("detail", ""))
        log_body = {"op": "register_receipt", "remittance_id": rid,
                    "result": result_name, "detail": detail}
        with self.db.write() as conn:
            prior = self._begin_op(conn, op_id, log_body)
            if prior is not None:
                return prior
            row = conn.execute("SELECT * FROM remittances WHERE id=?", (rid,)).fetchone()
            if not row:
                raise NotFound(f"remittance {rid} not found")
            existing = conn.execute(
                "SELECT result FROM remittance_receipts WHERE remittance_id=?", (rid,),
            ).fetchone()
            if existing:
                raise Conflict(
                    f"remittance {rid} already has a final result: {existing['result']}"
                )
            conn.execute(
                "INSERT INTO remittance_receipts (remittance_id,result,detail,created_at) "
                "VALUES (?,?,?,?)", (rid, result_name, detail, now()),
            )
            conn.execute("UPDATE remittances SET status=? WHERE id=?",
                         (result_name, rid))
            result = {
                "remittance_id": rid, "slip_id": row["slip_id"],
                "amount_cents": row["amount_cents"], "status": result_name,
            }
            self._finish_op(conn, op_id, result)
            return result

    def get_remittance(self, rid):
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM remittances WHERE id=?", (rid,)).fetchone()
            if not row:
                raise NotFound(f"remittance {rid} not found")
            receipt = conn.execute(
                "SELECT * FROM remittance_receipts WHERE remittance_id=?", (rid,),
            ).fetchone()
            out = dict(row)
            out["receipt"] = dict(receipt) if receipt else None
            return out

    def list_remittances(self, slip_id=None):
        with self.db.read() as conn:
            if slip_id:
                if not conn.execute("SELECT 1 FROM slips WHERE id=?", (slip_id,)).fetchone():
                    raise NotFound(f"slip {slip_id} not found")
                rows = conn.execute(
                    "SELECT * FROM remittances WHERE slip_id=? ORDER BY created_at, id",
                    (slip_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM remittances ORDER BY created_at, id"
                ).fetchall()
            return {"remittances": [dict(r) for r in rows]}

    # ------------------------------------------------------------- plans
    def create_plan(self, body):
        op_id = self._require_op(body)
        slip_ids = body.get("slip_ids")
        if not isinstance(slip_ids, list) or not slip_ids:
            raise SettlementError("slip_ids must be a non-empty list of slip ids")
        if len(set(slip_ids)) != len(slip_ids):
            raise SettlementError("slip_ids must be ordered by priority and contain no duplicates")
        log_body = {"op": "create_offset_plan", "slip_ids": list(slip_ids)}
        with self.db.write() as conn:
            prior = self._begin_op(conn, op_id, log_body)
            if prior is not None:
                return prior
            debts, caps, edges = [], [], []
            for sid in slip_ids:
                debt = self._closed_debt(conn, sid)
                _, bal = self._slip_balances(conn, sid)
                debts.append(debt)
                caps.append(bal["available_cents"])
                edges.append((debt["cash_payer"], debt["cash_payee"], sid))
            amounts = solve_offsets(caps, edges)
            plan_id = self._next_id(conn, "offset_plans", "OP")
            detail = [{"slip_id": sid, "offset_cents": amt}
                      for sid, amt in zip(slip_ids, amounts)]
            total = sum(amounts)
            detail_hash = fingerprint(detail)
            conn.execute(
                "INSERT INTO offset_plans (id,status,total_cents,detail_hash,created_at) "
                "VALUES (?, 'draft', ?, ?, ?)",
                (plan_id, total, detail_hash, now()),
            )
            for pos, (sid, amt) in enumerate(zip(slip_ids, amounts)):
                conn.execute(
                    "INSERT INTO offset_lines (plan_id,slip_id,position,amount_cents) "
                    "VALUES (?,?,?,?)", (plan_id, sid, pos, amt),
                )
            result = self._plan_payload(conn, plan_id)
            self._finish_op(conn, op_id, result)
            return result

    def confirm_plan(self, plan_id, body):
        op_id = self._require_op(body)
        school = body.get("school")
        if not school:
            raise SettlementError("school is required")
        log_body = {"op": "confirm_offset_plan", "plan_id": plan_id, "school": school}
        with self.db.write() as conn:
            prior = self._begin_op(conn, op_id, log_body)
            if prior is not None:
                return prior
            plan = self._plan_row(conn, plan_id)
            if plan["status"] != "draft":
                raise Conflict(f"plan {plan_id} is already posted and cannot be confirmed")
            entitled = self._entitled_schools(conn, plan_id)
            if school not in entitled:
                raise Conflict(
                    f"school {school} is neither payer nor payee of any offset line "
                    "in this plan and has no right to confirm it"
                )
            provided_hash = body.get("detail_hash")
            if provided_hash is not None and provided_hash != plan["detail_hash"]:
                raise Conflict("detail_hash does not match the plan detail being confirmed")
            conn.execute(
                "INSERT OR IGNORE INTO offset_confirmations (plan_id,school,created_at) "
                "VALUES (?,?,?)", (plan_id, school, now()),
            )
            result = self._plan_payload(conn, plan_id)
            self._finish_op(conn, op_id, result)
            return result

    def post_plan(self, plan_id, body):
        op_id = self._require_op(body)
        log_body = {"op": "post_offset_plan", "plan_id": plan_id}
        with self.db.write() as conn:
            prior = self._begin_op(conn, op_id, log_body)
            if prior is not None:
                return prior
            plan = self._plan_row(conn, plan_id)
            if plan["status"] == "posted":
                result = self._plan_payload(conn, plan_id)
                self._finish_op(conn, op_id, result)
                return result
            entitled = self._entitled_schools(conn, plan_id)
            confirmed = {r["school"] for r in conn.execute(
                "SELECT school FROM offset_confirmations WHERE plan_id=?", (plan_id,))}
            missing = sorted(entitled - confirmed)
            if missing:
                raise Conflict(
                    "plan cannot be posted: schools still missing their confirmation: "
                    + ", ".join(missing)
                )
            lines = conn.execute(
                "SELECT * FROM offset_lines WHERE plan_id=? ORDER BY position", (plan_id,),
            ).fetchall()
            uncovered = []
            for line in lines:
                if line["amount_cents"] == 0:
                    continue
                _, bal = self._slip_balances(conn, line["slip_id"])
                if bal["available_cents"] < line["amount_cents"]:
                    uncovered.append({
                        "slip_id": line["slip_id"],
                        "required_cents": line["amount_cents"],
                        "available_cents": bal["available_cents"],
                    })
            if uncovered:
                raise ClearingConflict({
                    "error": f"plan {plan_id} can no longer cover its agreed offsets; "
                             "open a new plan and re-collect consents",
                    "code": "INSUFFICIENT_AVAILABLE",
                    "uncovered": uncovered,
                })
            for line in lines:
                if line["amount_cents"] > 0:
                    conn.execute(
                        "INSERT INTO offset_entries (plan_id,slip_id,amount_cents) "
                        "VALUES (?,?,?)",
                        (plan_id, line["slip_id"], line["amount_cents"]),
                    )
            conn.execute(
                "UPDATE offset_plans SET status='posted', posted_at=? WHERE id=?",
                (now(), plan_id),
            )
            result = self._plan_payload(conn, plan_id)
            self._finish_op(conn, op_id, result)
            return result

    def get_plan(self, plan_id):
        with self.db.read() as conn:
            return self._plan_payload(conn, plan_id)

    def list_plans(self):
        with self.db.read() as conn:
            rows = conn.execute("SELECT id FROM offset_plans ORDER BY created_at, id").fetchall()
            return {"plans": [self._plan_payload(conn, r["id"]) for r in rows]}

    # ------------------------------------------------------- plan payload
    @staticmethod
    def _plan_row(conn, plan_id):
        row = conn.execute("SELECT * FROM offset_plans WHERE id=?", (plan_id,)).fetchone()
        if not row:
            raise NotFound(f"offset plan {plan_id} not found")
        return dict(row)

    def _entitled_schools(self, conn, plan_id):
        rows = conn.execute(
            "SELECT DISTINCT s.payee_school, s.payer_school FROM offset_lines ol "
            "JOIN slips s ON s.id = ol.slip_id "
            "WHERE ol.plan_id=? AND ol.amount_cents > 0", (plan_id,),
        ).fetchall()
        return {x for r in rows for x in (r["payee_school"], r["payer_school"])}

    def _plan_payload(self, conn, plan_id):
        plan = self._plan_row(conn, plan_id)
        lines = conn.execute(
            "SELECT ol.*, s.payee_school AS recorded_payee, s.payer_school AS recorded_payer, "
            "s.total_cents AS recorded_total, s.kind AS kind "
            "FROM offset_lines ol JOIN slips s ON s.id = ol.slip_id "
            "WHERE ol.plan_id=? ORDER BY ol.position", (plan_id,),
        ).fetchall()
        detail, offset_lines = [], []
        for r in lines:
            detail.append({"slip_id": r["slip_id"], "offset_cents": r["amount_cents"]})
            if r["amount_cents"] <= 0:
                continue
            if r["recorded_total"] > 0:
                payer, payee = r["recorded_payer"], r["recorded_payee"]
            else:
                payer, payee = r["recorded_payee"], r["recorded_payer"]
            offset_lines.append({
                "slip_id": r["slip_id"], "kind": r["kind"],
                "offset_cents": r["amount_cents"],
                "cash_payer": payer, "cash_payee": payee,
            })
        confirmed = sorted(r["school"] for r in conn.execute(
            "SELECT school FROM offset_confirmations WHERE plan_id=? ORDER BY school",
            (plan_id,)))
        entries = conn.execute(
            "SELECT slip_id, amount_cents FROM offset_entries WHERE plan_id=? "
            "ORDER BY id", (plan_id,),
        ).fetchall()
        return {
            "plan_id": plan["id"],
            "status": plan["status"],
            "total_offset_cents": plan["total_cents"],
            "detail_hash": plan["detail_hash"],
            "submitted_slip_ids": [d["slip_id"] for d in detail],
            "lines": detail,
            "offset_lines": offset_lines,
            "entitled_schools": sorted(self._entitled_schools(conn, plan_id)),
            "confirmed_by": confirmed,
            "created_at": plan["created_at"],
            "posted_at": plan["posted_at"],
            "booked_entries": [dict(r) for r in entries],
        }

    # ------------------------------------------------------------ balances
    def slip_balance(self, slip_id):
        with self.db.read() as conn:
            debt, bal = self._slip_balances(conn, slip_id)
            return {"slip_id": slip_id, **debt, **bal}

    def balances(self):
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT id FROM slips WHERE status='closed' AND total_cents != 0 "
                "ORDER BY closed_at, id"
            ).fetchall()
            return {"slips": [self._balance_row(conn, r["id"]) for r in rows]}

    def _balance_row(self, conn, slip_id):
        debt, bal = self._slip_balances(conn, slip_id)
        return {"slip_id": slip_id, **debt, **bal}
