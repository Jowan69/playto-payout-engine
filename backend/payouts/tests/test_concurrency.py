"""
Concurrency test.

The scenario from the spec: a merchant with ₹100 (10_000 paise) submits two
simultaneous ₹60 (6_000 paise) payout requests. Exactly one must succeed.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed

import pytest
from django.db import close_old_connections

from payouts.exceptions import InsufficientBalance
from payouts.ledger import get_available_paise
from payouts.models import LedgerEntry, Payout
from payouts.services import create_payout


def _attempt_payout(merchant_id, amount_paise, bank_account_id):
    """Run create_payout in a fresh DB connection and report the outcome.

    Each thread gets its own connection. We close any old connection at the
    end so Django's test runner doesn't complain.
    """
    try:
        payout = create_payout(
            merchant_id=merchant_id,
            amount_paise=amount_paise,
            bank_account_id=bank_account_id,
        )
        return ("ok", payout.id)
    except InsufficientBalance as e:
        return ("insufficient", e.available_paise)
    finally:
        close_old_connections()


@pytest.mark.django_db(transaction=True)
def test_two_concurrent_payouts_cannot_overdraw(merchant_with_balance):
    merchant, bank = merchant_with_balance

    # Sanity check the starting balance.
    assert get_available_paise(merchant.id) == 10_000

    # Two simultaneous 60% payouts. If our lock fails, both will see balance
    # == 10_000 and both will succeed, leaving the ledger at -2_000 paise.
    with ThreadPoolExecutor(max_workers=2) as ex:
        futures = [
            ex.submit(_attempt_payout, merchant.id, 6_000, bank.id),
            ex.submit(_attempt_payout, merchant.id, 6_000, bank.id),
        ]
        results = [f.result() for f in as_completed(futures)]

    successes = [r for r in results if r[0] == "ok"]
    failures = [r for r in results if r[0] == "insufficient"]

    assert len(successes) == 1, f"Expected exactly 1 success, got results={results}"
    assert len(failures) == 1, f"Expected exactly 1 insufficient-balance error, got {results}"

    # Ledger invariant: SUM(credits) - SUM(debits) must equal the displayed
    # available balance and must be non-negative.
    available = get_available_paise(merchant.id)
    assert available == 10_000 - 6_000 == 4_000

    # And the payout/ledger row counts match expectations.
    assert Payout.objects.filter(merchant=merchant).count() == 1
    assert LedgerEntry.objects.filter(merchant=merchant, entry_type=LedgerEntry.DEBIT).count() == 1
    assert LedgerEntry.objects.filter(merchant=merchant, entry_type=LedgerEntry.CREDIT).count() == 1
