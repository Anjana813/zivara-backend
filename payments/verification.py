"""Read-only payment evidence rules shared by financial and customer workflows."""
from decimal import Decimal

from django.db.models import Count, DecimalField, Exists, F, OuterRef, Q, Subquery, Sum

from .models import GatewayPaymentAttempt, Payment

SETTLED_PAYMENT_STATES = ("paid", "partially_refunded", "refunded", "refund_pending", "refund_failed")


def matches_gateway_capture(*, payment_id, gateway_order_id, amount, response, allow_refunded=False):
    """Validate a provider response before recording or using capture evidence."""
    if not payment_id or not gateway_order_id or not isinstance(response, dict) or amount <= 0:
        return False
    status = response.get("status")
    return (
        response.get("id") == payment_id
        and response.get("order_id") == gateway_order_id
        and type(response.get("amount")) is int
        and response["amount"] == int(Decimal(amount) * 100)
        and Decimal(amount) * 100 == int(Decimal(amount) * 100)
        and response.get("currency") == "INR"
        and (status == "captured" or (allow_refunded and status == "refunded" and response.get("captured") is True))
        and response.get("captured", True) is True
    )


def verified_payment_queryset(*, historical_ids=()):
    """One row per verified original tender, including subsequently refunded tenders.

    Captured attempts are written only after gateway response validation. Historical
    IDs must come from independently verified capture responses, never request data.
    This function performs no provider requests.
    """
    from wallet.models import WalletTransaction

    debit = WalletTransaction.objects.filter(
        order_id=OuterRef("order_id"), wallet__user_id=OuterRef("order__user_id"),
        transaction_type="debit", purpose="order_payment",
    ).order_by().values("order_id").annotate(total=Sum("amount")).values("total")[:1]
    foreign_debit = WalletTransaction.objects.filter(
        order_id=OuterRef("order_id"), transaction_type="debit", purpose="order_payment",
    ).exclude(wallet__user_id=OuterRef("order__user_id"))
    duplicate_debit = WalletTransaction.objects.filter(
        order_id=OuterRef("order_id"), transaction_type="debit", purpose="order_payment",
    ).order_by().values("order_id").annotate(total=Count("pk")).filter(total__gt=1)
    wallet_tender = Payment.objects.filter(
        order_id=OuterRef("order_id"), payment_method="Wallet",
        payment_status__in=SETTLED_PAYMENT_STATES, paid_at__isnull=False,
    ).order_by().values("order_id").annotate(total=Sum("amount")).values("total")[:1]
    capture = GatewayPaymentAttempt.objects.filter(
        payment_id=OuterRef("pk"), gateway_payment_id=OuterRef("razorpay_payment_id"),
        status="captured", amount=OuterRef("amount"), verified_order_id=OuterRef("razorpay_order_id"),
        verified_currency="INR", verified_at__isnull=False,
        verification_source__in=("checkout", "reconciliation"),
    )
    duplicate = GatewayPaymentAttempt.objects.filter(payment_id=OuterRef("pk"), status="duplicate")
    return Payment.objects.filter(
        payment_status__in=SETTLED_PAYMENT_STATES, paid_at__isnull=False, amount__gt=0,
    ).annotate(
        has_capture=Exists(capture), has_duplicate=Exists(duplicate), has_foreign_debit=Exists(foreign_debit),
        has_duplicate_debit=Exists(duplicate_debit),
        wallet_debit=Subquery(debit, output_field=DecimalField(max_digits=20, decimal_places=2)),
        wallet_tender=Subquery(wallet_tender, output_field=DecimalField(max_digits=20, decimal_places=2)),
    ).filter(
        Q(payment_method="COD", cash_collected_at__isnull=False, cash_collected_by__isnull=False)
        & ~Q(cash_collection_reference__isnull=True) & ~Q(cash_collection_reference="")
        | (Q(payment_method="Online", has_capture=True, has_duplicate=False)
           & ~Q(razorpay_payment_id__isnull=True) & ~Q(razorpay_payment_id="")
           & ~Q(razorpay_order_id__isnull=True) & ~Q(razorpay_order_id=""))
        | (Q(payment_method="Online", pk__in=historical_ids, has_duplicate=False)
           & ~Q(razorpay_payment_id__isnull=True) & ~Q(razorpay_payment_id="")
           & ~Q(razorpay_order_id__isnull=True) & ~Q(razorpay_order_id=""))
        | Q(payment_method="Wallet", wallet_debit=F("wallet_tender"), has_foreign_debit=False,
            has_duplicate_debit=False),
    )
