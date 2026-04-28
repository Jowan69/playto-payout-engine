"""
Payout creation. This is where the concurrency-critical lock lives.
"""
import logging

from django.db import transaction

from .exceptions import InsufficientBalance, InvalidBankAccount
from .ledger import get_available_paise
from .models import BankAccount, LedgerEntry, Merchant, Payout

logger = logging.getLogger(__name__)


@transaction.atomic
def create_payout(*, merchant_id, amount_paise: int, bank_account_id) -> Payout:
    """
    Create a payout in PENDING state and immediately write the corresponding
    debit ledger entry, all in one DB transaction.

    Concurrency
    -----------
    The first statement takes a row-level exclusive lock on the merchant row
    via SELECT FOR UPDATE. Any other transaction trying to create a payout for
    the same merchant blocks at this statement and waits until we commit.

    By the time the second transaction acquires the lock, our debit row is
    visible to it (same transaction can see its own writes; other transactions
    see them after commit). The second transaction's get_available_paise()
    therefore returns the post-deduction figure and correctly rejects an
    over-balance request.

    Why lock the *merchant* row and not the *payout* row?
      - Each request creates a new payout row; locking it doesn't serialize
        anything across requests.
      - The merchant row is the natural critical section for "this merchant's
        balance is being modified".

    Why @transaction.atomic?
      - select_for_update() outside an open transaction silently does nothing.
        This is the single most common AI-generated bug for this pattern.
    """
    # 1. Acquire the lock. This is the only line that prevents overdraft.
    merchant = Merchant.objects.select_for_update().get(id=merchant_id)

    # 2. Validate the bank account belongs to this merchant. Doing it after
    #    the lock keeps the critical section small but correct.
    try:
        bank_account = BankAccount.objects.get(
            id=bank_account_id, merchant_id=merchant_id
        )
    except BankAccount.DoesNotExist as e:
        raise InvalidBankAccount(
            f"Bank account {bank_account_id} not found for merchant {merchant_id}"
        ) from e

    # 3. Read available balance under the lock. Aggregation runs in Postgres.
    available = get_available_paise(merchant.id)
    if amount_paise > available:
        raise InsufficientBalance(requested_paise=amount_paise, available_paise=available)

    # 4. Create the payout and write the debit. Both rows are visible to other
    #    transactions only after we commit, at which point the lock releases.
    payout = Payout.objects.create(
        merchant=merchant,
        bank_account=bank_account,
        amount_paise=amount_paise,
        status=Payout.PENDING,
    )
    LedgerEntry.objects.create(
        merchant=merchant,
        entry_type=LedgerEntry.DEBIT,
        amount_paise=amount_paise,
        payout=payout,
        description=f"Hold for payout {payout.id}",
    )
    logger.info(
        "Created payout %s for merchant %s amount=%s paise",
        payout.id,
        merchant.id,
        amount_paise,
    )
    return payout
