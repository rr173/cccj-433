"""Canonical JSON, content fingerprints and voucher sealing.

Every voucher and every project package is a plain JSON document.  A SHA-256
fingerprint over the canonical form (sorted keys, compact separators) gives a
stable identity check: exact resends carry the same hash, while reusing an
identity with changed content does not.  The threat model excludes forged
vouchers, so this is an integrity/conflict check, not a signature.
"""

from __future__ import annotations

import datetime
import hashlib
import json
from typing import Any

from .errors import SubsidyError

SCHEMA_VERSION = "coursepay-subsidy/1"

APPROPRIATION = "appropriation"
TRANSFER = "transfer"
RETURN = "return"
REIMBURSEMENT = "reimbursement"

VOUCHER_TYPES = (APPROPRIATION, TRANSFER, RETURN, REIMBURSEMENT)

# Reserved payee identifier on return-to-county vouchers.
COUNTY_ID = "COUNTY"

# Voucher id prefixes per kind (appropriations are numbered by the county,
# the other three by the school ledger that issues them).
PREFIX = {
    APPROPRIATION: "AP",
    TRANSFER: "TF",
    RETURN: "RT",
    REIMBURSEMENT: "RB",
}


def now() -> str:
    # Wall-clock label only: no business rule may depend on it, because the
    # participating ledgers are allowed to have unsynchronised clocks.
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def fingerprint(obj: Any) -> str:
    return hashlib.sha256(canonical(obj).encode("utf-8")).hexdigest()


def content_of(voucher: dict) -> dict:
    """The voucher without its envelope hash."""
    return {k: v for k, v in voucher.items() if k != "hash"}


def seal(voucher: dict) -> dict:
    """Return a copy carrying a ``hash`` over its canonical content."""
    sealed = dict(voucher)
    sealed["hash"] = fingerprint(content_of(sealed))
    return sealed


def hash_matches(voucher: dict) -> bool:
    expected = voucher.get("hash")
    return isinstance(expected, str) and fingerprint(content_of(voucher)) == expected


def positive_int(value, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SubsidyError(f"{field} must be an integer number of cents")
    if value <= 0:
        raise SubsidyError(f"{field} must be a positive integer number of cents")
    return value
