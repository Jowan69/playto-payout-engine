"""
Seed script.

Creates 3 merchants with bank accounts and a credit history that simulates
several months of customer payments. Idempotent — running it twice will not
duplicate data.

Usage:
    python manage.py seed
    python manage.py seed --reset    # wipe and reseed
"""
import random
import uuid
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from payouts.models import (
    BankAccount,
    IdempotencyKey,
    LedgerEntry,
    Merchant,
    Payout,
)

# Fixed UUIDs so the same merchants exist across reseeds. Useful for the demo
# UI which can hard-code merchant IDs in a fallback dropdown.
MERCHANT_FIXTURES = [
    {
        "id": uuid.UUID("11111111-1111-1111-1111-111111111111"),
        "name": "Pixelcraft Studios",
        "email": "ops@pixelcraft.example",
        "bank": {
            "id": uuid.UUID("aaaaaaaa-1111-1111-1111-111111111111"),
            "account_holder_name": "Pixelcraft Studios LLP",
            "account_number_masked": "XXXXXX8421",
            "ifsc": "HDFC0001234",
        },
        "credits": [
            (90, "USD payment from Globex Corp", 4_50_00_000),   # ₹4.5L in paise
            (78, "USD payment from Initech",     2_10_00_000),
            (60, "USD payment from Globex Corp", 3_20_00_000),
            (42, "USD payment from Hooli",       1_75_00_000),
            (21, "USD payment from Initech",     2_60_00_000),
            (7,  "USD payment from Hooli",       4_05_00_000),
        ],
    },
    {
        "id": uuid.UUID("22222222-2222-2222-2222-222222222222"),
        "name": "Shashank Designs",
        "email": "shashank@designs.example",
        "bank": {
            "id": uuid.UUID("bbbbbbbb-2222-2222-2222-222222222222"),
            "account_holder_name": "Shashank Iyer",
            "account_number_masked": "XXXXXX1209",
            "ifsc": "ICIC0009876",
        },
        "credits": [
            (45, "USD payment from indie client", 65_00_000),    # ₹65k in paise
            (30, "USD payment from indie client", 90_00_000),
            (14, "USD payment from agency retainer", 1_20_00_000),
            (3,  "USD payment from indie client", 75_00_000),
        ],
    },
    {
        "id": uuid.UUID("33333333-3333-3333-3333-333333333333"),
        "name": "CodeVault Tech",
        "email": "billing@codevault.example",
        "bank": {
            "id": uuid.UUID("cccccccc-3333-3333-3333-333333333333"),
            "account_holder_name": "CodeVault Technologies Pvt Ltd",
            "account_number_masked": "XXXXXX5572",
            "ifsc": "SBIN0005511",
        },
        "credits": [
            (120, "USD payment from EnterpriseCo", 12_00_00_000),  # ₹12L
            (95,  "USD payment from EnterpriseCo",  8_50_00_000),
            (60,  "USD payment from MidsizeCo",     3_75_00_000),
            (28,  "USD payment from EnterpriseCo",  9_20_00_000),
            (10,  "USD payment from MidsizeCo",     4_10_00_000),
        ],
    },
]


class Command(BaseCommand):
    help = "Seed merchants, bank accounts, and credit history."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Delete all existing data before seeding.",
        )

    @transaction.atomic
    def handle(self, *args, reset=False, **options):
        if reset:
            self.stdout.write("Resetting existing data...")
            IdempotencyKey.objects.all().delete()
            LedgerEntry.objects.all().delete()
            Payout.objects.all().delete()
            BankAccount.objects.all().delete()
            Merchant.objects.all().delete()

        now = timezone.now()
        for fixture in MERCHANT_FIXTURES:
            merchant, created = Merchant.objects.get_or_create(
                id=fixture["id"],
                defaults={"name": fixture["name"], "email": fixture["email"]},
            )
            if created:
                self.stdout.write(self.style.SUCCESS(f"Created merchant {merchant.name}"))
            else:
                self.stdout.write(f"Merchant {merchant.name} already exists; skipping.")

            BankAccount.objects.get_or_create(
                id=fixture["bank"]["id"],
                defaults={
                    "merchant": merchant,
                    "account_holder_name": fixture["bank"]["account_holder_name"],
                    "account_number_masked": fixture["bank"]["account_number_masked"],
                    "ifsc": fixture["bank"]["ifsc"],
                    "is_default": True,
                },
            )

            # Only seed credit history if the merchant has none. Lets us
            # re-run safely without piling on more credits.
            if not merchant.ledger_entries.exists():
                random.seed(int(merchant.id.int))
                for days_ago, description, amount_paise in fixture["credits"]:
                    entry = LedgerEntry.objects.create(
                        merchant=merchant,
                        entry_type=LedgerEntry.CREDIT,
                        amount_paise=amount_paise,
                        description=description,
                    )
                    # auto_now_add can't be set in .create(); update separately.
                    backdate = now - timedelta(
                        days=days_ago, minutes=random.randint(0, 1440)
                    )
                    LedgerEntry.objects.filter(id=entry.id).update(created_at=backdate)
                self.stdout.write(
                    f"  Seeded {len(fixture['credits'])} credit entries."
                )

        self.stdout.write(self.style.SUCCESS("Seed complete."))
