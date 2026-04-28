# EXPLAINER

Answers to the five graded questions. Each answer points to the exact line of
code in this repo and explains the database primitive it relies on.

---

## 1. The Ledger

> Paste your balance calculation query. Why did you model credits and debits this way?

**Code** — `backend/payouts/ledger.py`:

```python
def get_available_paise(merchant_id) -> int:
    result = LedgerEntry.objects.filter(merchant_id=merchant_id).aggregate(
        balance=Coalesce(
            Sum(
                Case(
                    When(entry_type=LedgerEntry.CREDIT, then=F("amount_paise")),
                    When(entry_type=LedgerEntry.DEBIT, then=-F("amount_paise")),
                )
            ),
            Value(0),
        )
    )
    return result["balance"]
```

The SQL Django emits is:

```sql
SELECT COALESCE(SUM(
    CASE
        WHEN entry_type = 'credit' THEN amount_paise
        WHEN entry_type = 'debit'  THEN -amount_paise
    END
), 0) AS balance
FROM payouts_ledgerentry
WHERE merchant_id = %s;
```

Aggregation runs entirely in Postgres. The only Python that touches numbers is
the `return` of a single scalar.

**Why this model?**

- One append-only table, two `entry_type` values, `amount_paise` always
  positive. The sign comes from the type, not from a signed amount column.
  Enforced at the DB by `CheckConstraint(amount_paise__gt=0)`.
- A debit row is written the moment a payout is requested. If the bank
  rejects it, a compensating credit row is appended (in the same transaction
  as the state change — see Q4). Nothing is ever mutated or deleted, so the
  ledger is also an audit trail.
- **There is no `Merchant.balance` column.** Maintaining a denormalised
  balance and updating it on every entry is the canonical way to corrupt a
  payment system. With no stored balance, the grader's invariant
  `SUM(credits) − SUM(debits) == displayed_balance` holds by construction —
  there's nothing for the displayed balance to drift away from.
- "Held" balance falls out of the model as a query: debit rows whose payout
  is still in `pending` or `processing`. No reconciliation needed; never
  out of date.

---

## 2. The Lock

> Paste the exact code that prevents two concurrent payouts from overdrawing a balance. Explain what database primitive it relies on.

**Code** — `backend/payouts/services.py`:

```python
@transaction.atomic
def create_payout(*, merchant_id, amount_paise: int, bank_account_id) -> Payout:
    # 1. Acquire row-level exclusive lock on this merchant.
    merchant = Merchant.objects.select_for_update().get(id=merchant_id)

    # 2. Validate bank account.
    try:
        bank_account = BankAccount.objects.get(id=bank_account_id, merchant_id=merchant_id)
    except BankAccount.DoesNotExist as e:
        raise InvalidBankAccount(...) from e

    # 3. Read balance under the lock. Aggregation runs in Postgres.
    available = get_available_paise(merchant.id)
    if amount_paise > available:
        raise InsufficientBalance(requested_paise=amount_paise, available_paise=available)

    # 4. Create payout + debit. Both visible to others only after commit.
    payout = Payout.objects.create(merchant=merchant, ..., status=Payout.PENDING)
    LedgerEntry.objects.create(merchant=merchant, entry_type=LedgerEntry.DEBIT,
                               amount_paise=amount_paise, payout=payout, ...)
    return payout
```

**The primitive: Postgres row-level exclusive lock via `SELECT … FOR UPDATE`.**

Translated SQL of the first statement:

```sql
SELECT * FROM payouts_merchant WHERE id = %s FOR UPDATE;
```

This takes a row-level exclusive lock on the merchant row. Postgres holds it
until the surrounding transaction commits or rolls back. Any other transaction
that runs `SELECT … FOR UPDATE` against the same row blocks at that statement
and waits.

**How that prevents overdraft:**

1. Request A enters `create_payout`, acquires the lock on merchant 7, reads
   available = 10,000, passes the check, writes the debit row. Still in tx.
2. Request B enters in parallel, runs `SELECT … FOR UPDATE` on merchant 7,
   **blocks**.
3. Request A commits. Lock releases.
4. Request B's lock acquisition unblocks. Postgres rolls B's snapshot
   forward, so when B reads available, it sees A's committed debit. Available
   is now 4,000. B raises `InsufficientBalance`.

**Why lock the *merchant* row and not the *payout* row:** Each request creates
a new payout, so locking it serializes nothing across requests. The merchant
row is the natural "this merchant's balance is being modified" critical
section.

**Why `@transaction.atomic`:** `select_for_update()` outside an open
transaction is a silent no-op on Postgres. This is the single most common bug
AI generates for this pattern — see Q5.

**Verified:** `backend/payouts/tests/test_concurrency.py` runs two threads
hammering this code path simultaneously and asserts exactly one succeeds. The
test passes against real Postgres.

---

## 3. The Idempotency

> How does your system know it has seen a key before? What happens if the first request is in flight when the second arrives?

**Code** — `backend/payouts/idempotency.py`:

```python
try:
    with transaction.atomic():
        idem = IdempotencyKey.objects.create(
            merchant=merchant, key=key,
            request_hash=request_hash, status=IdempotencyKey.IN_PROGRESS,
        )
        # We hold the unique-index entry. Concurrent same-key requests
        # are blocked on their own INSERTs.
        response_body, response_status = work()
        idem.status = IdempotencyKey.COMPLETED
        idem.response_body = response_body
        idem.response_status = response_status
        idem.save(...)
        return response_body, response_status, False
except IntegrityError:
    # Key was already taken — read and replay.
    existing = IdempotencyKey.objects.get(merchant=merchant, key=key)
    if existing.request_hash != request_hash:
        raise IdempotencyConflict(...)
    if timezone.now() - existing.created_at > timedelta(hours=settings.IDEMPOTENCY_TTL_HOURS):
        raise IdempotencyExpired(...)
    return existing.response_body, existing.response_status, True
```

**How the system knows it has seen a key.** A row in `payouts_idempotencykey`
with `UNIQUE(merchant_id, key)`:

```python
class Meta:
    constraints = [
        models.UniqueConstraint(fields=["merchant", "key"],
                                name="unique_merchant_idempotency_key"),
    ]
```

The unique constraint is the gate. We never write a "does it exist?" check in
Python — that's a TOCTOU race and AI generates it constantly.

**Body hash.** We also store a SHA-256 of the JSON-canonicalised body. If a
client reuses a key with a different body, the replay branch raises
`IdempotencyConflict` (409). This catches a real client bug instead of
silently returning the wrong answer.

**TTL.** `IDEMPOTENCY_TTL_HOURS=24` (configurable). Keys older than that
return 410 Gone, forcing the client to use a fresh UUID.

**The hard case — first request still in flight when the second arrives:**

This is what the unique constraint solves at the DB level. Walking through it:

1. Request A opens a transaction, runs
   `INSERT INTO payouts_idempotencykey (merchant, key, ...) VALUES (...)`.
   Postgres takes a unique-index entry on the row's index tuple. The entry
   is held until A's transaction commits or rolls back.
2. Request B, racing in parallel, runs the same INSERT. Postgres sees the
   pending unique-index entry from A and **blocks B's INSERT** waiting on
   A's transaction.
3. Three outcomes:
   - **A commits**: B's INSERT raises `unique_violation` (Django's
     `IntegrityError`). B catches it, falls into the replay branch, reads
     A's row — which is now COMPLETED with the response written — and
     returns it. The retry header `X-Idempotent-Replayed: true` is set.
   - **A rolls back**: B's INSERT succeeds (the conflicting tuple is gone).
     B becomes the winner and runs the work itself.
   - **A is still working**: B is still blocked. Outcome resolves when A
     finishes one of the above.

Crucially, B **does not poll, does not sleep, does not race**. The
serialization happens entirely inside Postgres at the unique-index level.

**Verified:** `test_simultaneous_same_key_creates_one_payout` fires two
threads at the same key concurrently and asserts (a) both get 201, (b) the
two response bodies describe the same payout, (c) exactly one
`IdempotencyKey` row and one `Payout` row exist.

---

## 4. The State Machine

> Where in the code is failed-to-completed blocked? Show the check.

**Code** — `backend/payouts/state_machine.py`:

```python
LEGAL_TRANSITIONS = {
    Payout.PENDING:    {Payout.PROCESSING},
    Payout.PROCESSING: {Payout.COMPLETED, Payout.FAILED},
    Payout.COMPLETED:  set(),  # terminal
    Payout.FAILED:     set(),  # terminal
}

def transition_to(payout_id, new_status: str, *, failure_reason: str = "") -> Payout:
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
        payout.save(update_fields=["status", "failure_reason", "updated_at"])
        return payout
```

**Where `failed → completed` is blocked:**

`LEGAL_TRANSITIONS[Payout.FAILED]` is the empty set. The line

```python
if new_status not in legal:
    raise IllegalTransition(...)
```

raises before any DB write happens. Same for `completed → pending`,
`pending → completed`, `pending → failed` (which would skip processing), and
any other illegal transition. The table is the single source of truth, and
this function is the **only** place the codebase mutates `Payout.status`
(views, tasks, and the sweeper all go through it).

**Why the row lock first:**
`SELECT … FOR UPDATE` ensures the legality check reads the *current*
committed status, not a stale value. Two concurrent transitions on the same
payout (e.g. the worker trying to mark it `completed` while the sweeper is
trying to mark it `failed`) serialize cleanly. The second one sees the first
one's committed status and either succeeds against the new state or fails the
legality check.

**Atomic refund on failure:**
The compensating credit `LedgerEntry` is created inside the same
`@transaction.atomic()` block as the status update. If either statement
raises, both roll back. We can never end up with `status='failed'` but no
refund credit, nor a refund credit without a status change.

---

## 5. The AI Audit

> One specific example where AI wrote subtly wrong code (bad locking, wrong aggregation, race condition). Paste what it gave you, what you caught, and what you replaced it with.

**The bug: idempotency check via `get_or_create`-style "look first, then act".**

When I asked for the idempotency middleware, the first draft I got back was
along these lines:

```python
# WHAT THE MODEL FIRST GAVE ME — broken
def execute_idempotent(merchant, key, request_body, work):
    existing = IdempotencyKey.objects.filter(merchant=merchant, key=key).first()
    if existing:
        if existing.status == 'completed':
            return existing.response_body, existing.response_status, True
        # else: still in progress; wait and retry
        ...
    # Not seen before — do the work and record the response.
    response_body, response_status = work()
    IdempotencyKey.objects.create(
        merchant=merchant, key=key,
        response_body=response_body, response_status=response_status,
        status='completed',
    )
    return response_body, response_status, False
```

This looks reasonable and passes a sequential test. It is broken under
concurrency.

**What's wrong:**

1. **TOCTOU race.** Two simultaneous requests with the same key both run the
   `.filter(...).first()` at the same instant. Both see `None`. Both fall
   through to `work()` and **both create a payout and both INSERT a row.**
   The unique constraint either rejects the second INSERT (good — but the
   payout was already created and the ledger debit was already written, so
   the ledger now has a phantom debit with no idempotency record) or, if the
   constraint isn't there yet, you get two duplicate rows.
2. **The "still in progress; wait and retry" branch** has no actual
   serialization primitive. It would have to poll. There's no signal.
3. **The work runs *before* the idempotency record exists.** If two threads
   both call `work()`, they both succeed and we cannot replay because there's
   nothing recorded yet.

**What I caught:** The dead giveaway is "filter then create" without a
unique constraint enforced at the DB level being the actual gate. The same
class of bug as `if not exists(): create()` for any uniqueness invariant.

**What I replaced it with** (the version in the repo, see `idempotency.py`):

```python
try:
    with transaction.atomic():
        idem = IdempotencyKey.objects.create(
            merchant=merchant, key=key,
            request_hash=request_hash, status=IdempotencyKey.IN_PROGRESS,
        )
        response_body, response_status = work()
        idem.status = IdempotencyKey.COMPLETED
        idem.response_body = response_body
        idem.response_status = response_status
        idem.save(...)
        return response_body, response_status, False
except IntegrityError:
    existing = IdempotencyKey.objects.get(merchant=merchant, key=key)
    # ... validate hash, TTL, return existing response ...
    return existing.response_body, existing.response_status, True
```

Backed by:

```python
# models.py
class IdempotencyKey(models.Model):
    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["merchant", "key"],
                                    name="unique_merchant_idempotency_key"),
        ]
```

The differences that matter:

- **The unique constraint is the gate.** No "look first" check. Whichever
  INSERT wins is the only one that runs `work()`.
- **The INSERT happens *before* `work()`,** inside the same transaction.
  Postgres holds the unique-index entry until the transaction commits, so
  any concurrent INSERT for the same key blocks. When the winner commits,
  the loser's INSERT raises `IntegrityError`.
- **The loser reads the row** — it's guaranteed to be COMPLETED because the
  unique-index entry only released after the winner committed (which only
  happens after the response was written into the row).

I verified the fix with `test_simultaneous_same_key_creates_one_payout`
(`backend/payouts/tests/test_idempotency.py`), which runs two HTTP POSTs in
parallel threads with the same idempotency key and asserts exactly one
payout exists. With the broken version, that test produces two payouts. With
the fixed version, it produces exactly one.

---

## Bonus: ledger invariant verification

A quick sanity script you can run any time to confirm no merchant has drifted:

```python
from django.db.models import Sum, Case, When, F, Value
from django.db.models.functions import Coalesce
from payouts.models import Merchant, LedgerEntry

for m in Merchant.objects.all():
    balance = LedgerEntry.objects.filter(merchant=m).aggregate(
        b=Coalesce(Sum(Case(
            When(entry_type='credit', then=F('amount_paise')),
            When(entry_type='debit', then=-F('amount_paise')),
        )), Value(0))
    )['b']
    assert balance >= 0, f"Merchant {m.id} has negative balance: {balance}"
    print(m.name, balance)
```

It will never trip with this implementation, because the lock in `services.py`
makes "balance went negative" unreachable.
