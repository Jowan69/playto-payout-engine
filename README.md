# Playto Payout Engine

A minimal version of the Playto payout engine: merchants accumulate balance
from simulated USD customer payments, request INR payouts to their bank, and
the system handles concurrency, idempotency, retries, and money integrity
correctly.

This is the take-home for Playto Pay. The graded constraints are in
[EXPLAINER.md](./EXPLAINER.md).

## Stack

- **Backend**: Django 5 + DRF, Postgres 16, Celery + Redis
- **Frontend**: React 18 + Tailwind, built with Vite
- **Tests**: pytest-django, real Postgres (concurrency tests rely on
  Postgres-level row locking)

## Architecture in one diagram

```
                ┌──────────────┐
                │   React UI   │
                └──────┬───────┘
                       │ X-Merchant-Id, Idempotency-Key
                       ▼
                ┌──────────────┐    ┌─────────────┐
                │  Django API  │◄──►│  Postgres   │
                │              │    │             │
                │ - create     │    │ ledger,     │
                │   payout     │    │ payouts,    │
                │   (locked)   │    │ idempotency │
                │ - balance    │    │ keys        │
                │   (derived)  │    └─────────────┘
                └──────┬───────┘           ▲
                       │ enqueue           │
                       ▼                   │
                ┌──────────────┐    ┌─────────────┐
                │ Redis (broker)│   │   Celery    │
                └──────┬───────┘───►│   worker    │
                       │            │   + beat    │
                       │            └─────────────┘
                       │
              every 5s: kick off pending
              every 10s: sweep stuck processing
```

## Quick start (docker-compose)

```bash
docker compose up --build
```

This brings up Postgres, Redis, the Django app, a Celery worker, the beat
scheduler, and the frontend. The backend container runs migrations and seeds
demo merchants on startup.

- Frontend: <http://localhost:5173>
- Backend: <http://localhost:8000>
- Admin: <http://localhost:8000/admin>

## Quick start (local Python + Node)

```bash
# Backend
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp ../.env.example .env   # edit DATABASE_URL/REDIS_URL to taste
python manage.py migrate
python manage.py seed
python manage.py runserver 8000

# In a second shell — Celery worker (or set CELERY_TASK_ALWAYS_EAGER=1 to
# skip Redis entirely for a single-process demo).
celery -A playto worker --loglevel=info
celery -A playto beat --loglevel=info

# Frontend
cd frontend
npm install
echo 'VITE_API_BASE=http://localhost:8000' > .env.local
npm run dev    # http://localhost:5173
```

## Seed data

Three merchants are seeded with realistic credit history:

| Merchant            | UUID                                 | Approx. available |
|---------------------|--------------------------------------|-------------------|
| Pixelcraft Studios  | `11111111-1111-1111-1111-111111111111` | ₹18,20,000        |
| Shashank Designs    | `22222222-2222-2222-2222-222222222222` | ₹3,50,000         |
| CodeVault Tech      | `33333333-3333-3333-3333-333333333333` | ₹37,55,000        |

Re-running `python manage.py seed` is safe — it only adds credits to merchants
without existing entries. Use `python manage.py seed --reset` to wipe and
reseed.

## API quick tour

The dashboard authenticates via an `X-Merchant-Id` header (a stand-in for an
API key). Every payout-creating call requires a fresh `Idempotency-Key`.

```bash
MERCHANT_ID=22222222-2222-2222-2222-222222222222
BANK_ID=bbbbbbbb-2222-2222-2222-222222222222
KEY=$(uuidgen)

# View balance and recent ledger
curl -H "X-Merchant-Id: $MERCHANT_ID" http://localhost:8000/api/v1/me

# Request a payout
curl -X POST http://localhost:8000/api/v1/payouts \
  -H "Content-Type: application/json" \
  -H "X-Merchant-Id: $MERCHANT_ID" \
  -H "Idempotency-Key: $KEY" \
  -d '{"amount_paise": 100000, "bank_account_id": "'"$BANK_ID"'"}'

# Replay (returns same response, no duplicate created)
curl -X POST http://localhost:8000/api/v1/payouts \
  -H "Content-Type: application/json" \
  -H "X-Merchant-Id: $MERCHANT_ID" \
  -H "Idempotency-Key: $KEY" \
  -d '{"amount_paise": 100000, "bank_account_id": "'"$BANK_ID"'"}'

# List payouts
curl -H "X-Merchant-Id: $MERCHANT_ID" http://localhost:8000/api/v1/payouts
```

## Tests

The two required tests live at `backend/payouts/tests/`:

- `test_concurrency.py::test_two_concurrent_payouts_cannot_overdraw` — fires
  two simultaneous 60% payouts at a merchant with 100% balance, asserts
  exactly one wins and the other is cleanly rejected.
- `test_idempotency.py` — three tests: sequential replay, conflicting body
  detection, and the simultaneous-key race.

Run them against a real Postgres (SQLite's locking semantics are too coarse to
exercise the bug we're guarding against):

```bash
cd backend
DATABASE_URL=postgres://playto:playto@localhost:5432/playto \
  pytest payouts/tests/ -v
```

If running locally you need a database the test runner can drop and recreate;
the user must have CREATEDB privilege.

## Key design decisions

The full reasoning is in [EXPLAINER.md](./EXPLAINER.md). The short version:

- **No `Merchant.balance` column.** Balance is always derived from
  `LedgerEntry`. The grader's invariant `SUM(credits) − SUM(debits) ==
  displayed_balance` holds trivially because there's nothing to drift.
- **Money is `BigIntegerField` paise.** No floats, no Decimals.
- **Concurrency** is handled by `SELECT FOR UPDATE` on the merchant row
  inside an open transaction, around the balance read and the debit write.
- **Idempotency** is gated by a `UNIQUE(merchant, key)` constraint. Two
  simultaneous requests with the same key are serialized at the database;
  the loser reads the winner's response after the winner commits.
- **State machine** is a single `transition_to()` chokepoint with an
  explicit legal-transitions table. The refund credit on `failed` is written
  in the same transaction as the state change, so a crash can't half-apply.
- **Retries** keep the payout in `processing` and increment an attempt
  counter, with exponential backoff via the sweeper task. We do not move
  the status backwards.

## Deployment

A `render.yaml` blueprint is included that provisions the database, Redis,
backend web service, Celery worker, beat scheduler, and frontend static site
in one shot. After the first deploy, set `VITE_API_BASE` on the frontend
service to the backend URL and trigger a redeploy.

## Project layout

```
.
├── backend/
│   ├── playto/              # Django project
│   ├── payouts/             # Single app
│   │   ├── models.py        # Merchant, BankAccount, Payout, LedgerEntry, IdempotencyKey
│   │   ├── ledger.py        # DB-level balance queries
│   │   ├── services.py      # create_payout (the lock)
│   │   ├── state_machine.py # transition_to + LEGAL_TRANSITIONS
│   │   ├── idempotency.py   # execute_idempotent
│   │   ├── tasks.py         # Celery: kick off, sweep, settle
│   │   ├── views.py         # DRF
│   │   ├── tests/
│   │   └── management/commands/seed.py
│   ├── Dockerfile
│   ├── pytest.ini
│   └── requirements.txt
├── frontend/
│   ├── src/                 # React + Tailwind dashboard
│   ├── Dockerfile
│   └── package.json
├── docker-compose.yml
├── render.yaml
├── EXPLAINER.md
└── README.md
```
