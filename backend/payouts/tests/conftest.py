import pytest


@pytest.fixture
def merchant_with_balance(db):
    """Merchant with ₹100 (10000 paise) of credit and one bank account."""
    from payouts.models import BankAccount, LedgerEntry, Merchant

    m = Merchant.objects.create(name="Test Merchant", email="test@example.com")
    bank = BankAccount.objects.create(
        merchant=m,
        account_holder_name="Test Holder",
        account_number_masked="XXXXXX0001",
        ifsc="TEST0000001",
        is_default=True,
    )
    LedgerEntry.objects.create(
        merchant=m,
        entry_type=LedgerEntry.CREDIT,
        amount_paise=10_000,
        description="Initial credit for test",
    )
    return m, bank
