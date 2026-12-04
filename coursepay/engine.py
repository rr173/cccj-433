"""Fact resolution engine.

Recorded classroom events become *claims*: "teacher T actually taught at
school S during [a, b)".  Every claim must be authorised by a legal time
source, and competing claims for the same teacher-minute are settled in
recording order.  Anything that cannot be authorised becomes a
machine-checkable blocker instead of money.

Time sources
------------
home      T's home school is S, and one of T's agreed lessons at S covers the
          minute.  Own-school teaching never creates cross-school pay.
loan      An active loan A -> B of T's agreed slot covers the minute.  A is
          always the payee: the earliest school to give the time up, even
          when the time travels on to C.
re_loan   The part of A's loan to B that B did not actually use, granted to C
          with A's approval.  The payee is still A.

Recalls
-------
A recall names a loan or a re-loan, an interval, and the requesting school.
* A loan recall needs the giver's (A's) consent.
* A re-loan recall needs consent from both the root giver (A) and the holder
  (C).  That is how a tail C merely reserved can be pulled back.
Only minutes recorded after the effective request minute are withdrawn;
minutes of a class already witnessed at request time stay payable.

Occupancy
---------
One teacher teaches in one physical place at a time.  Among authorised claims
the earlier recording keeps the contested minutes; later claims are blocked
minute-by-minute (DOUBLE_BOOKING) with the exact minutes reported.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import timeutil as tu

KIND_HOME, KIND_LOAN, KIND_RE_LOAN = "home", "loan", "re_loan"
PRIORITY = {KIND_HOME: 0, KIND_LOAN: 1, KIND_RE_LOAN: 2}


@dataclass
class Claim:
    teacher: str
    event_school: str
    start: int
    end: int
    session_id: str
    created: str
    created_min: int
    label: str

    @property
    def interval(self):
        return (self.start, self.end)

    def piece(self, iv):
        return Claim(self.teacher, self.event_school, iv[0], iv[1], self.session_id,
                     self.created, self.created_min, self.label)


@dataclass
class Offer:
    kind: str
    ref: str
    origin: str
    available: list          # intervals legally usable by this claim
    grant: tuple | None = None   # re-loan grant interval
    approved: bool = True
    leftover: list = field(default_factory=list)  # re-loan: parent leftover


@dataclass
class Fact:
    teacher: str
    event_school: str
    origin_school: str
    session_id: str
    start: int
    end: int
    source_kind: str
    source_ref: str
    rate: int = 0
    amount: int = 0

    @property
    def payer(self):
        return self.event_school

    @property
    def cross_school(self):
        return self.origin_school != self.event_school


@dataclass
class Blocker:
    code: str
    detail: str
    minutes: int
    schools: tuple
    intervals: list
    refs: tuple = ()

    def as_dict(self):
        return {
            "code": self.code,
            "detail": self.detail,
            "minutes": self.minutes,
            "schools": sorted(self.schools),
            "intervals": tu.render(self.intervals),
            "refs": sorted(self.refs),
        }


class Engine:
    def __init__(self, conn):
        self.conn = conn
        self._load()

    # ------------------------------------------------------------- loading
    def _rows(self, sql, params=()):
        return list(self.conn.execute(sql, params))

    def _load(self):
        self.schools = {r["id"]: dict(r) for r in self._rows("SELECT * FROM schools")}
        self.teachers = {r["id"]: dict(r) for r in self._rows("SELECT * FROM teachers")}
        self.lessons = [dict(r) for r in self._rows("SELECT * FROM lessons")]
        self.loans = {r["id"]: dict(r)
                      for r in self._rows("SELECT * FROM loans ORDER BY created_at, id")}
        self.re_loans = {r["id"]: dict(r)
                         for r in self._rows("SELECT * FROM re_loans ORDER BY created_at, id")}
        self.approvals = {}
        for r in self._rows("SELECT * FROM approvals"):
            self.approvals.setdefault((r["subject"], r["subject_id"]), set()).add(r["school"])
        self.recalls = [dict(r)
                        for r in self._rows("SELECT * FROM recalls ORDER BY created_at, id")]
        self.price_tables = [dict(r) for r in
                             self._rows("SELECT * FROM price_tables ORDER BY valid_from, id")]
        self._load_events()

    def _load_events(self):
        corr = {}
        for c in self._rows("SELECT * FROM corrections ORDER BY id"):
            corr.setdefault((c["target_type"], c["target_id"]), []).append(c)

        def apply(kind, rec):
            for c in corr.get((kind, rec["id"]), []):
                f = c["field"]
                if f == "teacher":
                    rec["teacher"] = c["new_value"]
                elif f in ("school", "location"):
                    rec["school"] = c["new_value"]
                elif f in ("start_ts", "end_ts"):
                    rec[f] = c["new_value"]
                elif f in ("boundary", "boundary_ts"):
                    rec["boundary_ts"] = c["new_value"]

        self.sessions = {}
        for r in self._rows("SELECT * FROM sessions ORDER BY created_at, id"):
            rec = dict(id=r["id"], school=r["school"], teacher=r["teacher"],
                       start_ts=r["start_ts"], end_ts=r["end_ts"],
                       recorded_by=r["recorded_by"], created_at=r["created_at"])
            apply("session", rec)
            rec["start"], rec["end"] = tu.minute_of(rec["start_ts"]), tu.minute_of(rec["end_ts"])
            self.sessions[rec["id"]] = rec

        self.handoffs = []
        for r in self._rows("SELECT * FROM handoffs ORDER BY created_at, id"):
            rec = dict(id=r["id"], session_id=r["session_id"], boundary_ts=r["boundary_ts"],
                       teacher=r["teacher"], created_at=r["created_at"])
            apply("handoff", rec)
            rec["boundary"] = tu.minute_of(rec["boundary_ts"])
            self.handoffs.append(rec)

        self.substitutions = []
        for r in self._rows("SELECT * FROM substitutions ORDER BY created_at, id"):
            rec = dict(id=r["id"], session_id=r["session_id"], teacher=r["teacher"],
                       start_ts=r["start_ts"], end_ts=r["end_ts"], created_at=r["created_at"])
            apply("substitution", rec)
            rec["start"], rec["end"] = tu.minute_of(rec["start_ts"]), tu.minute_of(rec["end_ts"])
            self.substitutions.append(rec)

    # ------------------------------------------------------------- approvals
    def re_loan_approved(self, rid):
        rl = self.re_loans.get(rid)
        if not rl:
            return False
        loan = self.loans.get(rl["loan_id"])
        return bool(loan) and loan["from_school"] in self.approvals.get(("re_loan", rid), set())

    def recall_effective(self, rec):
        if rec["target_type"] == "loan":
            loan = self.loans.get(rec["target_id"])
            required = (loan["from_school"],) if loan else ()
        else:
            rl = self.re_loans.get(rec["target_id"])
            loan = self.loans.get(rl["loan_id"]) if rl else None
            required = (loan["from_school"], rl["to_school"]) if (rl and loan) else ()
        granted = self.approvals.get(("recall", rec["id"]), set())
        return (bool(required) and all(s in granted for s in required)), required

    # ---------------------------------------------------------------- claims
    def build_claims(self):
        claims = []
        for sv in self.sessions.values():
            if sv["end"] <= sv["start"]:
                continue
            hs = sorted(
                (h for h in self.handoffs if h["session_id"] == sv["id"]),
                key=lambda h: (h["boundary"], h["created_at"], h["id"]),
            )
            seen, points = set(), []
            for h in hs:
                if sv["start"] < h["boundary"] < sv["end"] and h["boundary"] not in seen:
                    seen.add(h["boundary"])
                    points.append(h)
            bounds = [sv["start"]] + [h["boundary"] for h in points] + [sv["end"]]
            owners = [(sv["teacher"], sv["created_at"])]
            owners += [(h["teacher"], h["created_at"]) for h in points]
            subs = [s for s in self.substitutions if s["session_id"] == sv["id"]]
            for (teacher, created), a, b in zip(owners, bounds, bounds[1:]):
                if a >= b:
                    continue
                pieces = [(a, b)]
                for s in subs:
                    hit = tu.intersect((a, b), (s["start"], s["end"]))
                    if not hit:
                        continue
                    pieces = [p for p0, p1 in pieces for p in tu.subtract((p0, p1), hit)]
                    claims.append(Claim(s["teacher"], sv["school"], hit[0], hit[1], sv["id"],
                                        s["created_at"], tu.minute_of(s["created_at"]),
                                        f"substitution:{s['id']}"))
                for p0, p1 in pieces:
                    claims.append(Claim(teacher, sv["school"], p0, p1, sv["id"], created,
                                        tu.minute_of(created), f"session:{sv['id']}"))
        return claims

    # ------------------------------------------------------------ candidates
    def _home_offers(self, claim):
        t = self.teachers.get(claim.teacher)
        if not t or t["home_school"] != claim.event_school:
            return []
        covers = []
        for les in self.lessons:
            if les["teacher"] != claim.teacher or les["school"] != claim.event_school:
                continue
            hit = tu.intersect(claim.interval,
                               (tu.minute_of(les["start_ts"]), tu.minute_of(les["end_ts"])))
            if hit:
                covers.append(hit)
        if not covers:
            return []
        return [Offer(KIND_HOME, "lesson", claim.event_school, tu.merge(covers))]

    def _loan_offers(self, claim):
        per_origin = {}
        for lid, loan in self.loans.items():
            if loan["teacher"] != claim.teacher or loan["to_school"] != claim.event_school:
                continue
            period = (tu.minute_of(loan["period_start"]), tu.minute_of(loan["period_end"]))
            hit = tu.intersect(claim.interval, period)
            if hit:
                per_origin.setdefault(loan["from_school"], []).append((lid, hit))
        out = []
        for origin, items in per_origin.items():
            out.append(Offer(KIND_LOAN, items[0][0], origin, tu.merge([p for _, p in items])))
        return out

    def _re_loan_offers(self, claim, leftover):
        """re-loan offers only for minutes the root loan chain did not exhaust.

        `leftover` maps loan id to the period minutes not used by the direct
        holder.  A re-loan beyond that remainder is never funded, so it cannot
        appear as an offer.
        """
        per_origin = {}
        for rid, rl in self.re_loans.items():
            loan = self.loans.get(rl["loan_id"])
            if not loan or loan["teacher"] != claim.teacher or rl["to_school"] != claim.event_school:
                continue
            period = (tu.minute_of(loan["period_start"]), tu.minute_of(loan["period_end"]))
            grant = tu.intersect(
                (tu.minute_of(rl["granted_from"]), tu.minute_of(rl["granted_to"])), period)
            if not grant:
                continue
            hit = tu.intersect(claim.interval, grant)
            if not hit:
                continue
            left = leftover.get(rl["loan_id"], [grant])
            usable = tu.intersect_all(left, hit)
            per_origin.setdefault(loan["from_school"], []).append(
                (rid, usable, grant, self.re_loan_approved(rid))
            )
        out = []
        for origin, items in per_origin.items():
            approved = any(i[3] for i in items)
            out.append(Offer(
                KIND_RE_LOAN, items[0][0], origin,
                tu.merge([p for _, usable, _, _ in items for p in usable]),
                grant=tu.merge([g for _, _, g, _ in items]),
                approved=approved,
            ))
        return out

    # ---------------------------------------------------------------- recalls
    def _recall_windows(self, kind, refs):
        out = []
        for rec in self.recalls:
            if rec["target_type"] != kind or rec["target_id"] not in refs:
                continue
            ok, _ = self.recall_effective(rec)
            if ok:
                out.append(((tu.minute_of(rec["start_ts"]), tu.minute_of(rec["end_ts"])),
                            tu.minute_of(rec["created_at"])))
        return out

    def _parent_loan_recalls(self, re_loan_refs):
        """A recall of the root loan also defunds the re-loaned tail."""
        parents = {self.re_loans[rid]["loan_id"] for rid in re_loan_refs if rid in self.re_loans}
        return self._recall_windows(KIND_LOAN, parents)

    def _apply_recalls(self, claim, kind, refs):
        """Split claim interval into (kept, recalled) for the chosen sources.

        Minutes of a class already under way at request time stay payable; only
        the remainder (at or after the request) is withdrawn.
        """
        windows = self._recall_windows(kind, refs)
        if kind == KIND_RE_LOAN:
            windows += self._parent_loan_recalls(refs)
        if not windows:
            return [(claim.start, claim.end)], []
        recalled = []
        for (a, b), requested in windows:
            hit = tu.intersect((claim.start, claim.end), (a, b))
            if not hit:
                continue
            if claim.start < requested:
                start = max(hit[0], requested)
            else:
                start = hit[0]
            if start < hit[1]:
                recalled.append((start, hit[1]))
        recalled = tu.merge(recalled)
        keep = tu.subtract_all([(claim.start, claim.end)], recalled)
        return keep, recalled

    # ------------------------------------------------------------- authorising
    def _block(self, blockers, code, detail, intervals, schools, refs=()):
        intervals = tu.merge([i for i in intervals if i[1] > i[0]])
        if not intervals:
            return
        blockers.append(Blocker(code, detail, tu.total(intervals), tuple(schools),
                                intervals, tuple(refs)))

    def _authorise(self, claim, offers, blockers, *, whole_blocker=True):
        """Return (authorised pieces, covered intervals, recalled intervals)."""
        if not offers:
            if whole_blocker:
                self._block(blockers, "NO_TIME_SOURCE",
                            "no own-school lesson, loan or re-loan covers these class minutes",
                            [claim.interval], (claim.event_school,), (claim.session_id,))
            return [], [], []

        origins = {o.origin for o in offers}
        if len(origins) > 1:
            desc = ", ".join(f"{o.kind}:{o.ref} <- {o.origin}" for o in offers)
            self._block(blockers, "AMBIGUOUS_SOURCE",
                        f"independent time sources compete for the same minutes: {desc}",
                        [claim.interval], tuple(origins), tuple(o.ref for o in offers))
            return [], [], []

        best = min(PRIORITY[o.kind] for o in offers)
        chosen = [o for o in offers if PRIORITY[o.kind] == best]
        origin = chosen[0].origin
        if chosen[0].kind == KIND_RE_LOAN:
            approved = [o for o in chosen if o.approved]
            if not approved:
                self._block(blockers, "RE_LOAN_NOT_APPROVED",
                            f"re-loan to {claim.event_school} lacks the root school's consent",
                            [claim.interval], (claim.event_school, origin),
                            [o.ref for o in offers])
                return [], [claim.interval], []
            chosen = approved
        kind = chosen[0].kind
        available = tu.merge([p for o in chosen for p in o.available])
        refs = [o.ref for o in chosen]
        kept, recalled = self._apply_recalls(claim, kind, refs)

        pieces = []
        for iv in kept:
            for avail in available:
                piece = tu.intersect(iv, avail)
                if piece:
                    pieces.append((piece, kind, refs[0], origin))
        covered = tu.merge(recalled + [p for p, *_ in pieces])

        if recalled:
            self._block(blockers, "RECALLED",
                        f"{kind} {', '.join(refs)} was recalled; minutes recorded after the "
                        f"request are withdrawn",
                        recalled, (claim.event_school, origin), refs)

        if kind == KIND_RE_LOAN:
            grant = tu.merge([iv for o in chosen for iv in (o.grant or [])])
            in_grant = tu.intersect_all(grant, claim.interval)
            not_allowed = []
            for p in in_grant:
                if not any(tu.overlaps(p, u) for u in available):
                    not_allowed.append(p)
                else:
                    not_allowed.extend(tu.subtract_all([p], available))
            not_allowed = tu.merge(not_allowed)
            self._block(blockers, "RE_LOAN_OVERLAP",
                        "the receiving school of the parent loan already used these minutes; "
                        "they cannot be granted onward",
                        not_allowed, (claim.event_school, origin), refs)
            outside_grant = tu.subtract_all([claim.interval], grant)
            self._block(blockers, "NO_TIME_SOURCE",
                        "these minutes fall outside the re-loaned grant",
                        outside_grant, (claim.event_school, origin), refs)
            remaining = tu.subtract_all(
                [claim.interval], tu.merge(covered + not_allowed + outside_grant)
            )
        else:
            remaining = tu.subtract_all([claim.interval], covered)
        if remaining:
            self._block(blockers, "NO_TIME_SOURCE",
                        f"{kind} source does not extend to these minutes",
                        remaining, (claim.event_school, origin), refs)
        return pieces, covered, recalled

    # --------------------------------------------------------------- resolve
    def resolve(self):
        claims = self.build_claims()
        blockers = []

        # pass 1: home lessons and direct loans (silent; pass 2 reports gaps
        # with re-loan context)
        pass1, used = [], {}
        for claim in claims:
            offers = self._home_offers(claim) + self._loan_offers(claim)
            pieces, covered, recalled = self._authorise(claim, offers, blockers,
                                                        whole_blocker=False)
            pass1.append((pieces, covered, recalled))
            for piece, kind, ref, origin in pieces:
                if kind == KIND_LOAN:
                    used.setdefault(ref, []).append(piece)

        leftover = {}
        for lid, periods in used.items():
            loan = self.loans[lid]
            period = (tu.minute_of(loan["period_start"]), tu.minute_of(loan["period_end"]))
            leftover[lid] = tu.subtract_all([period], periods)

        # pass 2: re-loans for minutes the parent chain did not use
        authorised = []
        for claim, (pieces1, covered1, recalled1) in zip(claims, pass1):
            gap = tu.subtract_all([claim.interval], covered1)
            extra = []
            handled = []
            for g in gap:
                sub = claim.piece(g)
                offers = self._re_loan_offers(sub, leftover)
                if offers:
                    got, cov, rec = self._authorise(sub, offers, blockers)
                    extra.extend(got)
                    handled.extend(cov)
            remainder = tu.subtract_all(gap, handled)
            if remainder and not self._re_loan_offers(claim, leftover):
                self._block(blockers, "NO_TIME_SOURCE",
                            "no loan or re-loan covers these class minutes",
                            remainder, (claim.event_school,), (claim.session_id,))
            authorised.append(list(pieces1) + extra)

        facts, conflicts = self._occupancy(claims, authorised)
        facts = self._merge_adjacent(facts)
        priced = []
        for f in facts:
            p, b = self._price_fact(f)
            priced.extend(p)
            blockers.extend(b)
        blockers.extend(conflicts)
        return priced, self._merge_blockers(blockers)

    # -------------------------------------------------------------- occupancy
    def _merge_adjacent(self, facts):
        """Join contiguous facts of the same session/teacher/payee/payer."""
        out = []
        for f in sorted(facts, key=lambda x: (x.session_id, x.teacher, x.origin_school,
                                              x.event_school, x.start)):
            if out and out[-1].session_id == f.session_id and out[-1].teacher == f.teacher \
                    and out[-1].origin_school == f.origin_school \
                    and out[-1].event_school == f.event_school \
                    and out[-1].source_kind == f.source_kind \
                    and out[-1].source_ref == f.source_ref \
                    and out[-1].end == f.start:
                out[-1].end = f.end
            else:
                out.append(f)
        return out
    def _occupancy(self, claims, authorised):
        by_id = {}
        for claim, pieces in zip(claims, authorised):
            for piece, kind, ref, origin in pieces:
                if piece[1] > piece[0]:
                    by_id.setdefault(claim.session_id, []).append((claim, piece, kind, ref, origin))
        entries = [e for sid in by_id for e in by_id[sid]]
        entries.sort(key=lambda e: (e[0].created_min, e[0].created, e[0].session_id, e[1][0]))
        busy, facts, conflicts = {}, [], []
        for claim, piece, kind, ref, origin in entries:
            used = busy.setdefault(claim.teacher, [])
            free = tu.subtract_all([piece], used)
            clash = tu.subtract_all([piece], free)
            if clash:
                self._block(conflicts, "DOUBLE_BOOKING",
                            f"teacher {claim.teacher} is already teaching elsewhere; "
                            f"{claim.session_id} loses the contested minutes",
                            clash, (claim.event_school, origin), (claim.session_id,))
            for a, b in free:
                used.append((a, b))
                facts.append(Fact(claim.teacher, claim.event_school, origin, claim.session_id,
                                  a, b, kind, ref))
        return facts, conflicts

    # ---------------------------------------------------------------- pricing
    def _table(self, school, minute):
        best = None
        for p in self.price_tables:
            if p["school"] != school:
                continue
            vf, vt = tu.minute_of(p["valid_from"]), tu.minute_of(p["valid_to"])
            if vf <= minute < vt:
                if best is None or (vf, p["id"]) > (tu.minute_of(best["valid_from"]), best["id"]):
                    best = p
        return best

    def _price_fact(self, fact):
        if not fact.cross_school:
            fact.rate, fact.amount = 0, 0
            return [fact], []
        bounds = {fact.start, fact.end}
        for p in self.price_tables:
            if p["school"] != fact.event_school:
                continue
            for ts in (tu.minute_of(p["valid_from"]), tu.minute_of(p["valid_to"])):
                if fact.start < ts < fact.end:
                    bounds.add(ts)
        out, blockers = [], []
        for a, b in zip(sorted(bounds), sorted(bounds)[1:]):
            table = self._table(fact.event_school, a)
            if not table:
                self._block(blockers, "NO_PRICE_TABLE",
                            f"no price table at school {fact.event_school} covers these "
                            f"event minutes", [(a, b)],
                            (fact.event_school, fact.origin_school), (fact.session_id,))
                continue
            f = Fact(**{**fact.__dict__})
            f.start, f.end = a, b
            f.rate = int(table["cents_per_minute"])
            f.amount = (b - a) * f.rate
            out.append(f)
        return out, blockers

    # -------------------------------------------------------------- utilities
    def _merge_blockers(self, blockers):
        merged = {}
        for b in blockers:
            if b.minutes <= 0:
                continue
            key = (b.code, tuple(b.schools), tuple(sorted(b.refs)), b.detail)
            if key in merged:
                merged[key].intervals = tu.merge(merged[key].intervals + b.intervals)
                merged[key].minutes += b.minutes
            else:
                merged[key] = b
        out = []
        for b in merged.values():
            b.intervals = tu.merge(b.intervals)
            out.append(b)
        out.sort(key=lambda b: (b.code, b.schools, b.detail))
        return out
