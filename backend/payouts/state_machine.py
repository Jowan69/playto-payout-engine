"""
Payout state machine.

Every status change goes through transition_to(). One function, one place to
audit, and the refund credit on failure happens in the SAME database
transaction as the state change so we cannot end up with a payout marked
failed but no refund (or a refund without a state change).
"""
import logging

from django.db import transaction

from .models import LedgerEntry, Payout

logger = logging.getLogger(__name__)


class IllegalTransition(Exception):
    """Raised when a caller attempts a transition that the state machine forbids."""


# The complete set of legal transitions. Anything not listed here is illegal,
# including e.g. failed -> completed, completed -> pending, pending -> completed.
LEGAL_TRANSITIONS = {
    Payout.PENDING: {Payout.PROCESSING},
    Payout.PROCESSING: {Payout.COMPLETED, Payout.FAILED},
    Payout.COMPLETED: set(),  # terminal
    Payout.FAILED: set(),     # terminal
}


def transition_to(payout_id, new_status: str, *, failure_reason: str = "") -> Payout:
    """
    Atomically transition a payout to `new_status`.

    Steps inside one DB transaction:
      1. SELECT FOR UPDATE on the payout row to serialize concurrent attempts
         to mutate the same payout (e.g. the worker and the sweeper).
      2. Verify the transition is legal against LEGAL_TRANSITIONS.
      3. If transitioning to FAILED, write a compensating credit ledger entry
         to refund the held funds.
      4. Save the new status.

    If anything raises, the entire transaction rolls back: the state stays
    unchanged AND the refund credit is not written. We never end up with a
    half-applied state change.
    """
    with transaction.atomic():
        payout = Payout.objects.select_for_update().get(pk=payout_id)

        legal = LEGAL_TRANSITIONS.get(payout.status, set())
        if new_status not in legal:
            raise IllegalTransition(
                f"Illegal transition for payout {payout.id}: "
                f"{payout.status} -> {new_status}"
            )

        if new_status == Payout.FAILED:
            LedgerEntry.objects.create(
                merchant=payout.merchant,
                entry_type=LedgerEntry.CREDIT,
                amount_paise=payout.amount_paise,
                payout=payout,
                description=f"Refund for failed payout {payout.id}",
            )
            payout.failure_reason = failure_reason or payout.failure_reason

        payout.status = new_status
        # update_fields prevents accidentally clobbering attempts/last_attempt_at
        # if they were updated in another transaction between our read and write.
        payout.save(update_fields=["status", "failure_reason", "updated_at"])
        logger.info(
            "Payout %s transitioned to %s%s",
            payout.id,
            new_status,
            f" (reason={failure_reason})" if failure_reason else "",
        )
        return payout
