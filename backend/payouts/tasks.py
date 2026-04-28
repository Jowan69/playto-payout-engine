"""
Background workers.

Two beat-scheduled tasks drive the lifecycle:

  - kick_off_pending_payouts: every 5s. Finds payouts in PENDING and queues a
    settlement attempt. Pending → processing happens on the first attempt.

  - sweep_stuck_payouts: every 10s. Finds payouts that have been in PROCESSING
    longer than the exponential-backoff window without finishing. Either fires
    another attempt (if attempts < max) or marks them failed (which atomically
    refunds via the state machine).

Settlement attempts simulate the bank with the spec's distribution:
70% completed, 20% failed, 10% hang (stay in processing for the sweeper).
"""
import logging
import random
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Payout
from .state_machine import IllegalTransition, transition_to

logger = logging.getLogger(__name__)


def _backoff_seconds(attempts: int) -> int:
    """Exponential backoff: 30s, 60s, 120s, ... bounded by retry base config."""
    base = settings.PAYOUT_RETRY_BASE_SECONDS
    return base * (2 ** max(0, attempts - 1))


@shared_task
def kick_off_pending_payouts():
    """Find PENDING payouts and queue an attempt for each."""
    pending_ids = list(
        Payout.objects.filter(status=Payout.PENDING).values_list("id", flat=True)[:200]
    )
    for pid in pending_ids:
        run_settlement_attempt.delay(str(pid))
    if pending_ids:
        logger.info("Queued %d pending payouts for settlement.", len(pending_ids))


@shared_task
def sweep_stuck_payouts():
    """
    Find PROCESSING payouts whose backoff window has elapsed. Either retry or
    give up and fail.
    """
    now = timezone.now()
    stuck = Payout.objects.filter(status=Payout.PROCESSING)
    for p in stuck:
        if p.last_attempt_at is None:
            # In-flight attempt that hasn't recorded last_attempt_at yet. Skip.
            continue
        if now - p.last_attempt_at < timedelta(seconds=_backoff_seconds(p.attempts)):
            continue
        if p.attempts >= settings.PAYOUT_MAX_ATTEMPTS:
            try:
                transition_to(
                    p.id,
                    Payout.FAILED,
                    failure_reason=f"Exceeded max attempts ({settings.PAYOUT_MAX_ATTEMPTS}).",
                )
                logger.warning(
                    "Payout %s exceeded max attempts; marked failed and refunded.", p.id
                )
            except IllegalTransition as e:
                logger.warning("Sweeper could not fail payout %s: %s", p.id, e)
        else:
            run_settlement_attempt.delay(str(p.id))


@shared_task
def run_settlement_attempt(payout_id: str):
    """
    Run one settlement attempt for the given payout.

    Steps:
      1. In a short transaction with a row lock: increment attempts, set
         status=processing if still pending, set last_attempt_at=now.
      2. OUTSIDE the lock, simulate the bank. We don't want to hold a row lock
         during fake (or, in real life, real) network I/O.
      3. Apply the result via the state machine, which takes its own lock.

    If the simulation rolls a "hang" (10%), step 3 is skipped — the payout
    stays in processing and the sweeper will pick it up after the backoff
    window.
    """
    with transaction.atomic():
        try:
            payout = Payout.objects.select_for_update().get(id=payout_id)
        except Payout.DoesNotExist:
            logger.warning("Settlement attempt: payout %s not found.", payout_id)
            return

        if payout.status not in (Payout.PENDING, Payout.PROCESSING):
            logger.info(
                "Skipping settlement for payout %s in terminal state %s.",
                payout.id,
                payout.status,
            )
            return

        if payout.status == Payout.PENDING:
            # Use the state machine for the legality check, even though we
            # already hold the lock. Keeps the audit chokepoint single.
            try:
                transition_to(payout.id, Payout.PROCESSING)
            except IllegalTransition as e:
                logger.warning("Could not move payout %s to processing: %s", payout.id, e)
                return
            # Re-fetch under lock — transition_to ran in a nested savepoint
            # that already released its own row lock when it returned, but
            # ours still holds.
            payout.refresh_from_db()

        payout.attempts = (payout.attempts or 0) + 1
        payout.last_attempt_at = timezone.now()
        payout.save(update_fields=["attempts", "last_attempt_at", "updated_at"])
        attempt_number = payout.attempts

    # === Simulate the bank OUTSIDE the lock. ===
    # Artificial delay so the dashboard's 3-second poll can show the
    # intermediate "processing" state. Disable in tests via the env var.
    import os, time
    if os.environ.get("PAYOUT_SETTLEMENT_DELAY_SECONDS"):
        time.sleep(float(os.environ["PAYOUT_SETTLEMENT_DELAY_SECONDS"]))
    roll = random.random()
    if roll < 0.70:
        outcome = "completed"
    elif roll < 0.90:
        outcome = "failed"
    else:
        outcome = "hang"

    logger.info(
        "Settlement attempt %d for payout %s rolled outcome=%s",
        attempt_number,
        payout_id,
        outcome,
    )

    if outcome == "completed":
        try:
            transition_to(payout_id, Payout.COMPLETED)
        except IllegalTransition as e:
            logger.warning("Could not complete payout %s: %s", payout_id, e)
    elif outcome == "failed":
        try:
            transition_to(
                payout_id,
                Payout.FAILED,
                failure_reason=f"Bank rejected on attempt {attempt_number}.",
            )
        except IllegalTransition as e:
            logger.warning("Could not fail payout %s: %s", payout_id, e)
    else:
        # Hang: do nothing. Sweeper will retry after backoff.
        pass
