"""
Data model.

Design notes:

1. There is NO `Merchant.balance` column. Storing the balance and updating it
   on every ledger write is the canonical way to corrupt a payment system. The
   balance is always recomputed from `LedgerEntry` rows (see ledger.py).

2. `LedgerEntry.amount_paise` is always positive. The sign comes from
   `entry_type`. A payout request immediately writes a `debit` row, which
   removes the funds from the available balance. If the payout fails, a
   compensating `credit` row is written in the SAME database transaction as
   the state change (see state_machine.transition_to).

3. Held balance is just "debits whose payout is still pending or processing".
   It falls out of the data model; nothing has to be reconciled.

4. Every monetary field is BigIntegerField in paise. No floats anywhere.
"""
import uuid

from django.db import models


class Merchant(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    email = models.EmailField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class BankAccount(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    merchant = models.ForeignKey(
        Merchant, on_delete=models.CASCADE, related_name="bank_accounts"
    )
    account_holder_name = models.CharField(max_length=255)
    account_number_masked = models.CharField(max_length=20)  # e.g. "XXXX1234"
    ifsc = models.CharField(max_length=11)
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.account_holder_name} ({self.account_number_masked})"


class Payout(models.Model):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    STATUS_CHOICES = [
        (PENDING, "pending"),
        (PROCESSING, "processing"),
        (COMPLETED, "completed"),
        (FAILED, "failed"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    merchant = models.ForeignKey(
        Merchant, on_delete=models.PROTECT, related_name="payouts"
    )
    bank_account = models.ForeignKey(BankAccount, on_delete=models.PROTECT)
    amount_paise = models.BigIntegerField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PENDING)

    # Retry bookkeeping. Attempts is incremented inside the same row-locked
    # transaction that runs the bank simulation (see tasks.run_settlement_attempt).
    attempts = models.IntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount_paise__gt=0), name="payout_amount_positive"
            ),
        ]
        indexes = [
            models.Index(fields=["status", "last_attempt_at"]),
            models.Index(fields=["merchant", "-created_at"]),
        ]

    def __str__(self):
        return f"Payout {self.id} ({self.status})"


class LedgerEntry(models.Model):
    """
    Append-only ledger. Never updated, never deleted. Every change to a
    merchant's balance is a new row.
    """

    CREDIT = "credit"
    DEBIT = "debit"
    ENTRY_TYPES = [(CREDIT, "credit"), (DEBIT, "debit")]

    id = models.BigAutoField(primary_key=True)
    merchant = models.ForeignKey(
        Merchant, on_delete=models.PROTECT, related_name="ledger_entries"
    )
    entry_type = models.CharField(max_length=10, choices=ENTRY_TYPES)
    amount_paise = models.BigIntegerField()
    payout = models.ForeignKey(
        Payout, on_delete=models.PROTECT, null=True, blank=True, related_name="ledger_entries"
    )
    description = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount_paise__gt=0), name="ledger_amount_positive"
            ),
        ]
        indexes = [
            models.Index(fields=["merchant", "entry_type"]),
            models.Index(fields=["merchant", "-created_at"]),
            models.Index(fields=["payout"]),
        ]

    def __str__(self):
        sign = "+" if self.entry_type == self.CREDIT else "-"
        return f"{sign}{self.amount_paise} paise ({self.description})"


class IdempotencyKey(models.Model):
    """
    Stores the response of the first request seen for a given (merchant, key).

    Concurrency guarantee: the unique constraint serializes simultaneous
    INSERTs with the same (merchant, key). Postgres holds the unique-index
    entry until the inserting transaction commits or rolls back, so the second
    request blocks on the constraint and only learns the result after the
    first request has already written its response.
    """

    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    STATUS_CHOICES = [(IN_PROGRESS, "in_progress"), (COMPLETED, "completed")]

    id = models.BigAutoField(primary_key=True)
    merchant = models.ForeignKey(Merchant, on_delete=models.CASCADE)
    key = models.CharField(max_length=255)
    request_hash = models.CharField(max_length=64)  # detect key reuse w/ different body

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=IN_PROGRESS)
    response_status = models.IntegerField(null=True, blank=True)
    response_body = models.JSONField(null=True, blank=True)
    payout = models.ForeignKey(Payout, on_delete=models.SET_NULL, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["merchant", "key"], name="unique_merchant_idempotency_key"),
        ]
        indexes = [models.Index(fields=["created_at"])]
