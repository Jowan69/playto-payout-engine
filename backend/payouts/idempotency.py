"""
Idempotency.

Wraps any payout-creating operation behind an `Idempotency-Key` header. If
the same (merchant, key) is seen again within the TTL, the original response
is replayed exactly. Two simultaneous requests with the same key are
serialized by the unique constraint on (merchant, key).

Flow for the WINNING request:

    BEGIN
      INSERT idempotency_keys (merchant, key, request_hash, status='in_progress')
      ... do the work (create_payout etc.) ...
      UPDATE idempotency_keys SET status='completed', response_body=...
    COMMIT

Flow for the LOSING request:

    BEGIN
      INSERT idempotency_keys (...)        -- blocks on the unique index
                                           -- entry held by the winning tx
                                           -- until winner commits or rolls back.
      -- if winner committed: IntegrityError. We catch and read the row.
      -- if winner rolled back: our INSERT succeeds and we become the winner.
    COMMIT (or rollback)

Postgres holds the unique-index entry locked for the duration of the inserting
transaction. That is what synchronizes simultaneous requests with the same key.
We do not need any application-level lock or polling.
"""
import hashlib
import json
import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import IdempotencyKey

logger = logging.getLogger(__name__)


def stable_request_hash(body: dict) -> str:
    """SHA-256 of the JSON-serialized body with sorted keys.

    Used to reject requests that reuse an idempotency key with a different
    body (a real client bug we want to catch loudly, not paper over).
    """
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


class IdempotencyConflict(Exception):
    """Same key, different body."""


class IdempotencyExpired(Exception):
    """Key TTL has passed."""


class IdempotencyInProgress(Exception):
    """The original request is still running and we cannot safely replay yet."""


def execute_idempotent(*, merchant, key: str, request_body: dict, work):
    """
    Run `work()` exactly once for the given (merchant, key).

    Returns (response_body, response_status, was_replayed).

    `work` is a callable that returns (response_body, response_status). It runs
    inside the same DB transaction that holds the idempotency-key row, so its
    DB writes commit atomically with the recorded response.
    """
    request_hash = stable_request_hash(request_body)

    # === Attempt to BECOME the winner. ===
    try:
        with transaction.atomic():
            idem = IdempotencyKey.objects.create(
                merchant=merchant,
                key=key,
                request_hash=request_hash,
                status=IdempotencyKey.IN_PROGRESS,
            )
            # We now hold the unique-index entry. Any concurrent request with
            # the same (merchant, key) is currently blocked on its own INSERT.
            response_body, response_status = work()
            idem.status = IdempotencyKey.COMPLETED
            idem.response_body = response_body
            idem.response_status = response_status
            idem.completed_at = timezone.now()
            idem.save(
                update_fields=[
                    "status",
                    "response_body",
                    "response_status",
                    "completed_at",
                ]
            )
            return response_body, response_status, False
    except IntegrityError:
        # === We are the loser. Read the existing row. ===
        # By the time we got IntegrityError, the winner has committed (Postgres
        # only releases the unique-index entry on commit/rollback, and on
        # rollback our INSERT would have succeeded). So the row is guaranteed
        # to be readable and its status guaranteed to be 'completed'.
        existing = IdempotencyKey.objects.get(merchant=merchant, key=key)

        if existing.request_hash != request_hash:
            raise IdempotencyConflict(
                "Idempotency key reused with a different request body."
            )

        ttl = timedelta(hours=settings.IDEMPOTENCY_TTL_HOURS)
        if timezone.now() - existing.created_at > ttl:
            raise IdempotencyExpired("Idempotency key has expired.")

        if existing.status != IdempotencyKey.COMPLETED:
            # Should not be reachable in practice — see the comment above
            # about Postgres release semantics. We raise loudly if it is.
            raise IdempotencyInProgress(
                "Original request did not complete cleanly. Please retry with a new key."
            )

        return existing.response_body, existing.response_status, True
