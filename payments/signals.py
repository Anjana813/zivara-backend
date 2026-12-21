"""Prevent ORM deletion of financial audit records, including bulk deletes."""
from django.db.models.deletion import ProtectedError
from django.db.models.signals import pre_delete

from products.models import StockMovement
from referrals.models import ReferralReward
from wallet.models import Wallet, WalletReservation, WalletTransaction
from .models import GatewayPaymentAttempt, Payment, RefundAttempt, ReturnRefundBatch, ReturnRefundPortion


def protect_financial_history(sender, instance, **kwargs):
    raise ProtectedError("Financial audit records cannot be deleted.", [instance])


for model in (Wallet, WalletReservation, WalletTransaction, Payment, GatewayPaymentAttempt,
              RefundAttempt, ReturnRefundBatch, ReturnRefundPortion, StockMovement, ReferralReward):
    pre_delete.connect(protect_financial_history, sender=model, weak=False,
                       dispatch_uid=f"payments.protect_financial_history.{model._meta.label_lower}")
