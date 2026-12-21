from django.db import models
from django.db.models import Q

from accounts.models import User
from orders.models import Order


class Wallet(models.Model):
    user = models.OneToOneField(User, on_delete=models.PROTECT, related_name="wallet")
    balance = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "wallets"
        constraints = [models.CheckConstraint(condition=Q(balance__gte=0), name="wallet_balance_nonnegative")]

    def __str__(self):
        return f"{self.user.email} - Balance: {self.balance}"


class WalletTransaction(models.Model):
    CREDIT = "credit"
    DEBIT = "debit"
    TRANSACTION_TYPE = [(CREDIT, "Credit"), (DEBIT, "Debit")]
    PURPOSES = [
        ("cancellation_refund", "Cancellation refund"),
        ("return_refund", "Return refund"),
        ("referral_reward", "Referral reward"),
        ("order_payment", "Order payment"),
        ("payment_reversal", "Payment reversal"),
        ("legacy", "Legacy transaction"),
    ]

    wallet = models.ForeignKey(Wallet, on_delete=models.PROTECT, related_name="transactions")
    order = models.ForeignKey(Order, on_delete=models.PROTECT, null=True, blank=True, related_name="wallet_transactions")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    transaction_type = models.CharField(max_length=10, choices=TRANSACTION_TYPE)
    purpose = models.CharField(max_length=32, choices=PURPOSES, default="legacy")
    operation_reference = models.CharField(max_length=128, unique=True, null=True, blank=True)
    balance_after = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    description = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "wallet_transactions"
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name="wallet_transaction_amount_positive"),
            models.CheckConstraint(condition=Q(balance_after__isnull=True) | Q(balance_after__gte=0),
                                   name="wallet_transaction_balance_nonnegative"),
        ]
        indexes = [models.Index(fields=["wallet", "-created_at", "-id"], name="wallet_tx_history_idx")]

    def __str__(self):
        return f"{self.transaction_type} - {self.amount}"


class WalletReservation(models.Model):
    STATUS = [("reserved", "Reserved"), ("captured", "Captured"), ("released", "Released")]
    wallet = models.ForeignKey(Wallet, on_delete=models.PROTECT, related_name="reservations")
    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name="wallet_reservation")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    operation_reference = models.CharField(max_length=128, unique=True)
    status = models.CharField(max_length=12, choices=STATUS, default="reserved")
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "wallet_reservations"
        constraints = [models.CheckConstraint(condition=Q(amount__gt=0), name="wallet_reservation_amount_positive")]
        indexes = [models.Index(fields=["status", "expires_at"], name="wallet_reserve_expiry_idx")]
