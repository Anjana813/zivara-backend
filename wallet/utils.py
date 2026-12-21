"""Compatibility wrapper for legacy callers. Prefer wallet.services with a stable reference."""
from uuid import uuid4

from .services import credit_wallet as credit, debit_wallet as debit


def credit_wallet(user, amount, tx_type="credit", description="", order=None):
    if tx_type not in ("credit", "debit"):
        raise ValueError("Invalid transaction type.")
    operation = credit if tx_type == "credit" else debit
    return operation(user, amount, purpose="legacy", operation_reference=f"legacy:{uuid4()}",
                     description=description, order=order)
