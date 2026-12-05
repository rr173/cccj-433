"""Offline touring-teacher subsidy disbursement and county reconciliation.

Three independent, separately persisted actors cooperate through exportable
voucher files instead of a shared database or shared clock:

* ``CountyService``  - county finance: opens subsidy projects, appropriates
  budget, and reconciles vouchers that may arrive out of order.
* ``SchoolNode``     - one school finance workstation.  It keeps one standalone
  SQLite ledger file per (project, school) and can run fully disconnected.
* vouchers           - sealed JSON documents handed over out of band.

The simulation covers independent ledgers plus resend, reordering, missing
documents and same-identity content conflicts.  Forged vouchers and tampered
database copies are explicitly out of scope, so vouchers carry a content hash
for conflict detection, not a signature.
"""

from .county import CountyService
from .school import SchoolNode
from .errors import (
    SubsidyError,
    NotFound,
    Conflict,
    WrongRecipient,
    VoucherRejected,
)

__all__ = [
    "CountyService",
    "SchoolNode",
    "SubsidyError",
    "NotFound",
    "Conflict",
    "WrongRecipient",
    "VoucherRejected",
]
