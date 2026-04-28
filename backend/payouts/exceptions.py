class InsufficientBalance(Exception):
    """Raised when a merchant tries to create a payout exceeding their available balance."""

    def __init__(self, requested_paise: int, available_paise: int):
        self.requested_paise = requested_paise
        self.available_paise = available_paise
        super().__init__(
            f"Insufficient balance: requested {requested_paise} paise but only "
            f"{available_paise} paise available."
        )


class InvalidBankAccount(Exception):
    """Raised when a bank_account_id is not owned by the requesting merchant."""
