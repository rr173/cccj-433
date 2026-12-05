"""Error hierarchy for the subsidy simulation.

HTTP-ish status codes are attached so the JSON servers can map each error to a
response without importing the HTTP layer.
"""

from __future__ import annotations


class SubsidyError(Exception):
    status = 400
    code = "BAD_REQUEST"


class NotFound(SubsidyError):
    status = 404
    code = "NOT_FOUND"


class Conflict(SubsidyError):
    """Idempotency-key reuse with different content, or a stale identity."""

    status = 409
    code = "CONFLICT"


class WrongRecipient(SubsidyError):
    """A voucher was presented to a ledger that is not its designated payee."""

    status = 403
    code = "WRONG_RECIPIENT"


class VoucherRejected(SubsidyError):
    """Structurally valid voucher whose business content is illegal.

    The county keeps such vouchers with ``status='rejected'`` and a reason;
    this exception is only raised by callers that ask for strict single-item
    intake.  Bundle intake never raises and reports per-voucher outcomes.
    """

    status = 422
    code = "VOUCHER_REJECTED"

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail
