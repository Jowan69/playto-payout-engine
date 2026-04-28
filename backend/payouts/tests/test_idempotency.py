"""
Idempotency tests.

Covers:
  1. Same key + same body twice in sequence: returns the same response, no
     duplicate payout.
  2. Same key + different body: 409 conflict, original payout untouched.
  3. Two simultaneous requests with the same key: one creates, the other gets
     the replayed response. Exactly one payout exists.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed

import pytest
from django.db import close_old_connections
from django.test import Client

from payouts.models import IdempotencyKey, Payout


def _post_payout(client, merchant_id, idem_key, body):
    return client.post(
        "/api/v1/payouts",
        data=body,
        content_type="application/json",
        HTTP_X_MERCHANT_ID=str(merchant_id),
        HTTP_IDEMPOTENCY_KEY=idem_key,
    )


@pytest.mark.django_db
def test_same_key_returns_identical_response(merchant_with_balance):
    merchant, bank = merchant_with_balance
    client = Client()
    body = {"amount_paise": 5_000, "bank_account_id": str(bank.id)}

    r1 = _post_payout(client, merchant.id, "test-key-1", body)
    r2 = _post_payout(client, merchant.id, "test-key-1", body)

    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r1.json() == r2.json(), "Replayed response must be byte-identical."
    assert r2.headers.get("X-Idempotent-Replayed") == "true"

    # Exactly ONE payout was created despite two POSTs.
    assert Payout.objects.filter(merchant=merchant).count() == 1


@pytest.mark.django_db
def test_same_key_different_body_is_rejected(merchant_with_balance):
    merchant, bank = merchant_with_balance
    client = Client()

    body1 = {"amount_paise": 5_000, "bank_account_id": str(bank.id)}
    body2 = {"amount_paise": 7_000, "bank_account_id": str(bank.id)}

    r1 = _post_payout(client, merchant.id, "reuse-key", body1)
    r2 = _post_payout(client, merchant.id, "reuse-key", body2)

    assert r1.status_code == 201
    assert r2.status_code == 409
    assert r2.json()["error"] == "idempotency_conflict"
    # The original payout is intact; the conflicting request did not create one.
    assert Payout.objects.filter(merchant=merchant).count() == 1


def _post_in_thread(merchant_id, bank_id, idem_key, amount):
    client = Client()
    try:
        return _post_payout(
            client,
            merchant_id,
            idem_key,
            {"amount_paise": amount, "bank_account_id": str(bank_id)},
        )
    finally:
        close_old_connections()


@pytest.mark.django_db(transaction=True)
def test_simultaneous_same_key_creates_one_payout(merchant_with_balance):
    """
    The hard case: two requests with the same key arrive at the same instant.
    The unique constraint on (merchant, key) is what prevents both from
    creating a payout. Exactly one INSERT wins; the other gets IntegrityError
    after the winner commits and replays its response.
    """
    merchant, bank = merchant_with_balance

    with ThreadPoolExecutor(max_workers=2) as ex:
        futures = [
            ex.submit(_post_in_thread, merchant.id, bank.id, "race-key", 5_000),
            ex.submit(_post_in_thread, merchant.id, bank.id, "race-key", 5_000),
        ]
        responses = [f.result() for f in as_completed(futures)]

    statuses = sorted([r.status_code for r in responses])
    assert statuses == [201, 201]
    bodies = [r.json() for r in responses]
    # Both responses describe the same payout.
    assert bodies[0]["id"] == bodies[1]["id"]
    # And exactly one payout and one idempotency-key row exist.
    assert Payout.objects.filter(merchant=merchant).count() == 1
    assert IdempotencyKey.objects.filter(merchant=merchant, key="race-key").count() == 1
