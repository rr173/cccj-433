"""Statement lifecycle and school-facing settlement views.

Statement slip: one payee/payer pair, one window.  It tracks live facts until
closed, so supplementary entries corrected before closing roll into the open
slip.  Both schools confirm, then the payer closes.  After closing, changes
produce an adjustment slip pointing at the closed one, carrying only the delta
against its parent, so previously settled money is neither duplicated nor
silently rewritten.

Line identity is (session, teacher, start, end, payee, payer).  A fact already
billed on any open slip is not re-billed; a fact on a closed slip is only
re-billed through an adjustment that subtracts the closed total.
"""

from __future__ import annotations

import datetime

from . import timeutil as tu
from .engine import Engine


class SettlementError(Exception):
    status = 400


class NotFound(SettlementError):
    status = 404


class Conflict(SettlementError):
    status = 409


OPEN = ("pending", "confirmed")


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Service:
    def __init__(self, db, transit_url=None):
        self.db = db
        from .clearing import ClearingService
        self.clearing = ClearingService(db)
        from .itinerary import ItineraryService
        self.itinerary = ItineraryService(db, transit_url=transit_url)

    # ----------------------------------------------------------- slip parts
    @staticmethod
    def line_key(f):
        return "|".join([
            f.session_id, f.teacher, tu.iso(f.start), tu.iso(f.end),
            f.origin_school, f.event_school,
        ])

    def _slip(self, conn, slip_id):
        row = conn.execute("SELECT * FROM slips WHERE id=?", (slip_id,)).fetchone()
        if not row:
            raise NotFound(f"slip {slip_id} not found")
        return dict(row)

    def _new_slip(self, conn, kind, payee, payer, window, parent=None):
        prefix = "ST" if kind == "statement" else "AD"
        n = conn.execute("SELECT COUNT(*) c FROM slips").fetchone()["c"] + 1
        sid = f"{prefix}-{n:04d}"
        while conn.execute("SELECT 1 FROM slips WHERE id=?", (sid,)).fetchone():
            n += 1
            sid = f"{prefix}-{n:04d}"
        conn.execute(
            "INSERT INTO slips (id,kind,parent_id,payee_school,payer_school,window_start,"
            "window_end,status,created_at,total_cents) VALUES (?,?,?,?,?,?,?,?,?,0)",
            (sid, kind, parent, payee, payer, tu.iso(window[0]), tu.iso(window[1]),
             "pending", now()),
        )
        return sid

    def _billed_on_open(self, conn, exclude=None):
        rows = conn.execute(
            "SELECT slip_lines.fact_key AS k FROM slip_lines "
            "JOIN slips ON slips.id = slip_lines.slip_id "
            "WHERE slips.status IN ('pending','confirmed') AND slip_lines.slip_id != ?",
            (exclude or "",),
        ).fetchall()
        return {r["k"] for r in rows}

    def _closed_for_pair(self, conn, payee, payer):
        rows = conn.execute(
            "SELECT id, window_start, window_end FROM slips WHERE kind='statement' "
            "AND status='closed' AND payee_school=? AND payer_school=? ORDER BY closed_at, id",
            (payee, payer),
        ).fetchall()
        return [dict(r) for r in rows]

    def _facts_for(self, engine, payee, payer, window=None):
        facts, _ = engine.resolve()
        out = []
        for f in facts:
            if f.origin_school != payee or f.event_school != payer:
                continue
            if window and not (f.start < window[1] and window[0] < f.end):
                continue
            out.append(f)
        return out

    def _fill(self, conn, slip):
        """Recompute an open slip's lines; frozen once closed."""
        engine = Engine(conn)
        window = (tu.minute_of(slip["window_start"]), tu.minute_of(slip["window_end"]))
        facts = self._facts_for(engine, slip["payee_school"], slip["payer_school"], window)
        conn.execute("DELETE FROM slip_lines WHERE slip_id=?", (slip["id"],))
        if slip["kind"] == "adjustment":
            return self._fill_adjustment(conn, slip, facts)
        billed = self._billed_open(conn, exclude=slip["id"])
        settled = self._settled_keys(conn)
        fresh = [f for f in facts if self.line_key(f) not in billed
                 and self.line_key(f) not in settled]
        total = 0
        for f in fresh:
            total += self._insert_line(conn, slip["id"], f, f.amount)
        conn.execute("UPDATE slips SET total_cents=? WHERE id=?", (total, slip["id"]))
        return total

    def _fill_adjustment(self, conn, slip, facts):
        """Difference against everything already closed in the chain.

        Facts sitting on another open slip are left to that slip; they are not
        settled yet, so an adjustment must not bill them ahead of it.
        """
        open_sessions = self._open_sessions(conn, exclude=slip["id"])
        facts = [f for f in facts if f.session_id not in open_sessions]
        prior = self._chain_prior_lines(conn, slip)
        current = {}
        order = {}
        for f in facts:
            k = self.line_key(f)
            current[k] = current.get(k, 0) + f.amount
            order.setdefault(k, f)
        keys = sorted(set(prior) | set(current),
                      key=lambda k: ((order[k].start if k in order else -1), k))
        total = 0
        for k in keys:
            delta = current.get(k, 0) - (prior[k]["amount_cents"] if k in prior else 0)
            if delta == 0:
                continue
            source = order[k] if k in order else _Line.from_row(prior[k]["row"])
            total += self._insert_line(conn, slip["id"], source, delta, key=k)
        conn.execute("UPDATE slips SET total_cents=? WHERE id=?", (total, slip["id"]))
        return total

    def _open_sessions(self, conn, exclude=None):
        rows = conn.execute(
            "SELECT slip_lines.session_id AS s FROM slip_lines JOIN slips ON slips.id = "
            "slip_lines.slip_id WHERE slips.status IN ('pending','confirmed') "
            "AND slip_lines.slip_id != ?", (exclude or "",),
        ).fetchall()
        return {r["s"] for r in rows}
    def _insert_line(self, conn, slip_id, f, amount, key=None):
        conn.execute(
            "INSERT INTO slip_lines (slip_id,fact_key,teacher,session_id,origin_school,"
            "payer_school,start_ts,end_ts,minutes,cents_per_minute,amount_cents) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (slip_id, key or self.line_key(f), f.teacher, f.session_id, f.origin_school,
             f.event_school, tu.iso(f.start), tu.iso(f.end),
             f.end - f.start, f.rate, amount),
        )
        return amount

    def _billed_open(self, conn, exclude=None):
        rows = conn.execute(
            "SELECT slip_lines.fact_key AS k FROM slip_lines "
            "JOIN slips ON slips.id = slip_lines.slip_id "
            "WHERE slips.status IN ('pending','confirmed') AND slip_lines.slip_id != ?",
            (exclude or "",),
        ).fetchall()
        return {r["k"] for r in rows}

    def _settled_keys(self, conn):
        rows = conn.execute(
            "SELECT slip_lines.fact_key AS k FROM slip_lines "
            "JOIN slips ON slips.id = slip_lines.slip_id WHERE slips.status='closed'"
        ).fetchall()
        return {r["k"] for r in rows}

    def _chain_prior_lines(self, conn, slip):
        """Per-fact amounts already paid on closed slips for this pair and window.

        Looking at every closed line for the same payee/payer/window (not just
        the parent chain) keeps the net exact no matter how many adjustment
        chains exist: each closed amount is counted once, and the adjustment
        bills only the difference left over.
        """
        if not slip["parent_id"]:
            return {}
        lines = {}
        rows = conn.execute(
            "SELECT slip_lines.* FROM slip_lines JOIN slips ON slips.id = slip_lines.slip_id "
            "WHERE slips.kind='statement' AND slips.status='closed' "
            "AND slips.payee_school=? AND slips.payer_school=? "
            "AND slips.window_start=? AND slips.window_end=?",
            (slip["payee_school"], slip["payer_school"],
             slip["window_start"], slip["window_end"]),
        ).fetchall()
        # add every closed adjustment for the same pair/window, walking parents
        adj_rows = conn.execute(
            "SELECT slip_lines.* FROM slip_lines JOIN slips ON slips.id = slip_lines.slip_id "
            "WHERE slips.kind='adjustment' AND slips.status='closed' "
            "AND slips.payee_school=? AND slips.payer_school=? "
            "AND slips.window_start=? AND slips.window_end=?",
            (slip["payee_school"], slip["payer_school"],
             slip["window_start"], slip["window_end"]),
        ).fetchall()
        for r in list(rows) + list(adj_rows):
            row = dict(r)
            entry = lines.setdefault(row["fact_key"], {"amount_cents": 0, "row": row})
            entry["amount_cents"] += row["amount_cents"]
        return lines

    # ------------------------------------------------------------- lifecycle
    def create_statement(self, body):
        for f in ("payee_school", "payer_school", "start", "end"):
            if body.get(f) in (None, ""):
                raise SettlementError(f"missing: {f}")
        window = tu.interval(body["start"], body["end"])
        if window[1] <= window[0]:
            raise SettlementError("empty window")
        if body["payee_school"] == body["payer_school"]:
            raise SettlementError("a statement needs two different schools")
        with self.db.write() as conn:
            self._schools_exist(conn, body["payee_school"], body["payer_school"])
            dup = conn.execute(
                "SELECT id FROM slips WHERE kind='statement' AND payee_school=? AND "
                "payer_school=? AND window_start=? AND window_end=? AND status != 'closed'",
                (body["payee_school"], body["payer_school"],
                 tu.iso(window[0]), tu.iso(window[1])),
            ).fetchone()
            if dup:
                raise Conflict(f"an open statement for this pair and window already exists: {dup['id']}")
            sid = self._new_slip(conn, "statement", body["payee_school"],
                                 body["payer_school"], window)
            self._fill(conn, self._slip(conn, sid))
            return self._payload(conn, sid)

    def refresh(self, slip_id):
        with self.db.write() as conn:
            slip = self._slip(conn, slip_id)
            self._must_open(slip, "refresh")
            self._fill(conn, slip)
            return self._payload(conn, slip_id)

    def confirm(self, slip_id, body):
        school = body.get("school")
        if not school:
            raise SettlementError("school is required")
        with self.db.write() as conn:
            slip = self._slip(conn, slip_id)
            if slip["status"] == "closed":
                raise Conflict("closed slips are frozen and cannot be confirmed again")
            if school not in (slip["payee_school"], slip["payer_school"]):
                raise Conflict("only the payee and payer schools confirm this slip")
            self._fill(conn, slip)
            conn.execute(
                "INSERT OR IGNORE INTO slip_confirmations (slip_id,school,created_at) "
                "VALUES (?,?,?)", (slip_id, school, now()),
            )
            got = {r["school"] for r in conn.execute(
                "SELECT school FROM slip_confirmations WHERE slip_id=?", (slip_id,))}
            need = {slip["payee_school"], slip["payer_school"]}
            if slip["status"] == "pending" and need <= got:
                conn.execute("UPDATE slips SET status='confirmed', confirmed_at=? WHERE id=?",
                             (now(), slip_id))
            return self._payload(conn, slip_id)

    def close(self, slip_id):
        with self.db.write() as conn:
            slip = self._slip(conn, slip_id)
            if slip["status"] == "closed":
                raise Conflict("slip already closed")
            if slip["status"] != "confirmed":
                raise Conflict("both schools must confirm before closing")
            self._fill(conn, slip)
            conn.execute("UPDATE slips SET status='closed', closed_at=? WHERE id=?",
                         (now(), slip_id))
            return self._payload(conn, slip_id)

    def create_adjustment(self, slip_id, body=None):
        body = body or {}
        with self.db.write() as conn:
            parent = self._slip(conn, slip_id)
            if parent["status"] != "closed":
                raise Conflict("an adjustment may only point at a closed slip")
            open_adj = conn.execute(
                "SELECT id FROM slips WHERE parent_id=? AND kind='adjustment' "
                "AND status != 'closed'", (slip_id,),
            ).fetchone()
            if open_adj:
                raise Conflict(
                    f"an open adjustment {open_adj['id']} already points at this slip; "
                    "close it before opening another"
                )
            window = (tu.minute_of(parent["window_start"]), tu.minute_of(parent["window_end"]))
            sid = self._new_slip(conn, "adjustment", parent["payee_school"],
                                 parent["payer_school"], window, parent=slip_id)
            self._fill(conn, self._slip(conn, sid))
            return self._payload(conn, sid)

    # ---------------------------------------------------------------- payload
    def _payload(self, conn, slip_id):
        slip = self._slip(conn, slip_id)
        rows = conn.execute(
            "SELECT * FROM slip_lines WHERE slip_id=? ORDER BY start_ts, teacher, payer_school",
            (slip_id,),
        ).fetchall()
        confirmed = sorted(r["school"] for r in conn.execute(
            "SELECT school FROM slip_confirmations WHERE slip_id=?", (slip_id,)))
        children = conn.execute(
            "SELECT id FROM slips WHERE parent_id=? ORDER BY created_at, id", (slip_id,)
        ).fetchall()
        return {
            "slip_id": slip["id"],
            "kind": slip["kind"],
            "parent_id": slip["parent_id"],
            "payee_school": slip["payee_school"],
            "payer_school": slip["payer_school"],
            "window": {"start": slip["window_start"], "end": slip["window_end"]},
            "status": slip["status"],
            "confirmed_by": confirmed,
            "adjustments": [r["id"] for r in children],
            "lines": [self._line(r) for r in rows],
            "total_cents": slip["total_cents"],
        }

    @staticmethod
    def _line(r):
        return {
            "teacher": r["teacher"],
            "session_id": r["session_id"],
            "payee_school": r["origin_school"],
            "payer_school": r["payer_school"],
            "start": r["start_ts"],
            "end": r["end_ts"],
            "minutes": r["minutes"],
            "cents_per_minute": r["cents_per_minute"],
            "amount_cents": r["amount_cents"],
        }

    def get_slip(self, slip_id):
        with self.db.read() as conn:
            return self._payload(conn, slip_id)

    def list_slips(self, payee=None, payer=None, school=None):
        with self.db.read() as conn:
            sql, params, conds = "SELECT id FROM slips", [], []
            if payee:
                conds.append("payee_school=?"), params.append(payee)
            if payer:
                conds.append("payer_school=?"), params.append(payer)
            if school:
                conds.append("(payee_school=? OR payer_school=?)")
                params += [school, school]
            if conds:
                sql += " WHERE " + " AND ".join(conds)
            sql += " ORDER BY created_at, id"
            return [self._payload(conn, r["id"]) for r in conn.execute(sql, params)]

    # ------------------------------------------------------------ school API
    def _facts(self, conn):
        return Engine(conn).resolve()

    def school_view(self, school):
        with self.db.read() as conn:
            if not conn.execute("SELECT 1 FROM schools WHERE id=?", (school,)).fetchone():
                raise NotFound(f"school {school} not found")
            facts, blockers = self._facts(conn)
            receivable, payable = [], []
            for f in facts:
                if not f.cross_school:
                    continue
                entry = {
                    "teacher": f.teacher, "session_id": f.session_id,
                    "event_school": f.event_school, "payee_school": f.origin_school,
                    "start": tu.iso(f.start), "end": tu.iso(f.end),
                    "minutes": f.end - f.start,
                    "cents_per_minute": f.rate, "amount_cents": f.amount,
                    "source_kind": f.source_kind, "source_ref": f.source_ref,
                }
                if f.event_school == school:
                    payable.append(entry)
                if f.origin_school == school:
                    receivable.append(entry)
            slips = self.list_slips(school=school)
            pending = [s for s in slips if s["status"] in OPEN]
            closed = [s for s in slips if s["status"] == "closed"]
            disputes = [b.as_dict() for b in blockers if school in b.schools]
            return {
                "school": school,
                "settled": {
                    "receivable_cents": sum(e["amount_cents"] for e in receivable),
                    "payable_cents": sum(e["amount_cents"] for e in payable),
                },
                "receivable": _group(receivable),
                "payable": _group(payable),
                "slips": {"pending": pending, "closed": closed},
                "disputes": disputes,
            }

    def margins(self, school):
        view = self.school_view(school)
        return {"school": school, **view["settled"]}

    def disputes(self):
        with self.db.read() as conn:
            _, blockers = self._facts(conn)
            return {"disputes": [b.as_dict() for b in blockers]}

    def facts(self):
        with self.db.read() as conn:
            facts, blockers = self._facts(conn)
            return {
                "facts": [
                    {"teacher": f.teacher, "session_id": f.session_id,
                     "event_school": f.event_school, "payee_school": f.origin_school,
                     "start": tu.iso(f.start), "end": tu.iso(f.end),
                     "minutes": f.end - f.start,
                     "cents_per_minute": f.rate, "amount_cents": f.amount,
                     "source_kind": f.source_kind, "source_ref": f.source_ref}
                    for f in facts
                ],
                "disputes": [b.as_dict() for b in blockers],
            }

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _must_open(slip, verb):
        if slip["status"] == "closed":
            raise Conflict(f"closed slip is frozen; cannot {verb} it, create an adjustment")

    @staticmethod
    def _schools_exist(conn, *ids):
        for sid in ids:
            if not conn.execute("SELECT 1 FROM schools WHERE id=?", (sid,)).fetchone():
                raise NotFound(f"school {sid} not found")


def _group(entries):
    groups = {}
    for e in entries:
        key = (e["payee_school"], e["event_school"], e["teacher"])
        g = groups.setdefault(key, {
            "payee_school": e["payee_school"], "payer_school": e["event_school"],
            "teacher": e["teacher"], "minutes": 0, "amount_cents": 0, "segments": [],
        })
        g["minutes"] += e["minutes"]
        g["amount_cents"] += e["amount_cents"]
        g["segments"].append(e)
    return sorted(groups.values(), key=lambda g: (g["payee_school"], g["payer_school"],
                                                   g["teacher"]))


class _Line:
    """Adapter so an adjustment can re-emit a line from a prior slip."""

    @classmethod
    def from_row(cls, row):
        from .engine import Fact
        return Fact(
            teacher=row["teacher"], event_school=row["payer_school"],
            origin_school=row["origin_school"], session_id=row["session_id"],
            start=tu.minute_of(row["start_ts"]), end=tu.minute_of(row["end_ts"]),
            source_kind="adjustment", source_ref="prior", rate=row["cents_per_minute"],
            amount=row["amount_cents"],
        )
