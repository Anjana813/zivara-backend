"""Read-only dashboard reporting. All windows are half-open Asia/Kolkata intervals.

Collections use Payment.paid_at and verified original tender evidence. Gateway
captures and wallet debits are evidence, not additional collections. A refund
status never erases the original collection. RefundAttempt successful amounts
and wallet refund credits are separate completed destinations. Mixed batches
and portions are never added to those amounts. Legacy fully refunded gateway
payments without a matching successful attempt have no completion timestamp:
include them only in all-time totals and flag them for reconciliation.

Order-date snapshots use fully verified, non-cancelled orders created in the
window. Merchandise, discounts, shipping and tax are stored order amounts;
returns are not subtracted from these booked snapshots. Collections and
completed refunds use their own event dates and can concern different orders.
Current customer/product/stock and outstanding-refund figures are snapshots.
"""
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from time import monotonic
from zoneinfo import ZoneInfo

from django.db.migrations.recorder import MigrationRecorder
from django.db.models import (
    Count, DecimalField, Exists, F, IntegerField, OuterRef, Q, Subquery, Sum, Value,
)
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from accounts.models import User
from orders.models import Order
from payments.models import GatewayPaymentAttempt, Payment, RefundAttempt, ReturnRefundPortion
from payments.verification import matches_gateway_capture, verified_payment_queryset
from products.models import Product, ProductVariant, StockMovement
from wallet.models import WalletTransaction

REPORT_TZ = ZoneInfo("Asia/Kolkata")
ZERO = Decimal("0.00")
SETTLED = ("paid", "partially_refunded", "refunded", "refund_pending", "refund_failed")
AUTO_CUTOFF = object()
LEGACY_LOOKUP_LIMIT = 20
LEGACY_LOOKUP_SECONDS = 5


def legacy_capture_cutoff():
    """The ledger creation date bounds the compatibility exception."""
    return MigrationRecorder.Migration.objects.filter(
        app="payments", name="0007_gatewaypaymentattempt"
    ).values_list("applied", flat=True).first()


def historical_candidates(cutoff):
    qs = Payment.objects.filter(payment_method="Online", payment_status__in=SETTLED,
                                amount__gt=0)
    if cutoff is None:
        return qs.none()
    return qs.filter(created_at__lt=cutoff).filter(Q(paid_at__lt=cutoff) | Q(paid_at__isnull=True))


def historical_capture_ids(candidates):
    """Verify legacy captures read-only; never manufacture ledger entries.

    Fail closed on gateway errors, missing identifiers or a mismatched response.
    Bound synchronous provider work per overview request.
    """
    eligible = candidates.filter(paid_at__isnull=False).annotate(
        has_attempt=Exists(GatewayPaymentAttempt.objects.filter(payment_id=OuterRef("pk")))
    ).filter(has_attempt=False).exclude(razorpay_payment_id__isnull=True).exclude(
        razorpay_payment_id=""
    ).exclude(razorpay_order_id__isnull=True).exclude(razorpay_order_id="")
    rows = list(eligible.order_by("pk").values("pk", "razorpay_payment_id", "razorpay_order_id", "amount")[:LEGACY_LOOKUP_LIMIT])
    if not rows:
        return []
    try:
        from payments.services import get_razorpay_client
        client = get_razorpay_client()
    except Exception:
        return []
    verified = []
    deadline = monotonic() + LEGACY_LOOKUP_SECONDS
    for row in rows:
        if monotonic() >= deadline:
            break
        try:
            capture = client.payment.fetch(row["razorpay_payment_id"], timeout=3)
            if matches_gateway_capture(payment_id=row["razorpay_payment_id"],
                    gateway_order_id=row["razorpay_order_id"], amount=row["amount"],
                    response=capture, allow_refunded=True) and capture.get("captured") is True:
                verified.append(row["pk"])
        except Exception:
            continue
    return verified


def reporting_window(params, *, now=None):
    today = (now or timezone.now()).astimezone(REPORT_TZ).date()
    period = params.get("period", "all")
    if period != "custom" and ("start_date" in params or "end_date" in params):
        raise ValidationError({"period": "Use period=custom with start_date and end_date."})
    if period == "all":
        return period, None, None
    if period == "today":
        start = end = today
    elif period == "last_7_days":
        start, end = today - timedelta(days=6), today
    elif period == "last_30_days":
        start, end = today - timedelta(days=29), today
    elif period == "month":
        start, end = today.replace(day=1), today
    elif period == "year":
        start, end = today.replace(month=1, day=1), today
    elif period == "custom":
        try:
            start = date.fromisoformat(params["start_date"])
            end = date.fromisoformat(params["end_date"])
        except (KeyError, TypeError, ValueError):
            raise ValidationError({"date_range": "Provide valid ISO start_date and end_date."})
        if start > end or end == date.max:
            raise ValidationError({"date_range": "Start must precede or equal end; end must be before 9999-12-31."})
    else:
        raise ValidationError({"period": "Choose today, last_7_days, last_30_days, month, year, all or custom."})
    return period, datetime.combine(start, time.min, REPORT_TZ), datetime.combine(end + timedelta(days=1), time.min, REPORT_TZ)


def in_window(queryset, field, start, stop):
    if start is not None:
        queryset = queryset.filter(**{field + "__gte": start, field + "__lt": stop})
    return queryset


def amount_sum(queryset, field="amount"):
    return queryset.aggregate(total=Sum(field))["total"] or ZERO


def verified_payments(*, historical_ids=()):
    """One row per original tender, with independent evidence subqueries."""
    return verified_payment_queryset(historical_ids=historical_ids)


def grouped_amounts(queryset, key):
    return {row[key]: row["total"] for row in queryset.order_by().values(key).annotate(total=Sum("amount"))}


def money(value):
    return format(value.quantize(Decimal("0.01")), ".2f")


def inventory_snapshot():
    reserved = StockMovement.objects.filter(variant_id=OuterRef("pk")).order_by().values("variant_id").annotate(
        total=Sum("reserved_quantity_delta")
    ).values("total")[:1]
    return ProductVariant.objects.filter(is_active=True, product__is_deleted=False).annotate(
        reserved=Coalesce(Subquery(reserved, output_field=IntegerField()), Value(0)),
    ).annotate(available=Greatest(F("stock") - F("reserved"), Value(0)))


def reporting_payment_context():
    cutoff = legacy_capture_cutoff()
    candidates = historical_candidates(cutoff)
    historical_ids = historical_capture_ids(candidates)
    payments = verified_payments(historical_ids=historical_ids)
    unresolved = Payment.objects.filter(payment_method="Online", payment_status__in=SETTLED).exclude(
        pk__in=payments.values("pk"))
    return payments, unresolved


def reporting_refund_events(payments, unresolved):
    unresolved_orders = unresolved.values("order_id")
    attempts = RefundAttempt.objects.filter(status="successful", completed_at__isnull=False)
    credits = WalletTransaction.objects.filter(
        transaction_type="credit", purpose__in=("return_refund", "cancellation_refund", "payment_reversal"),
        order_id__isnull=False,
    )
    linked = RefundAttempt.objects.filter(payment_id=OuterRef("pk"), status="successful")
    legacy = payments.filter(
        payment_method="Online", payment_status="refunded",
        paid_at__isnull=False, razorpay_refund_id__isnull=False,
    ).exclude(razorpay_refund_id="").annotate(has_success=Exists(linked)).filter(has_success=False)
    return (attempts.exclude(payment__order_id__in=unresolved_orders),
            credits.exclude(order_id__in=unresolved_orders), legacy,
            attempts.filter(payment__order_id__in=unresolved_orders),
            credits.filter(order_id__in=unresolved_orders))


def dashboard_overview(params, *, now=None, payment_context=None, order_scope=None):
    period, start, stop = reporting_window(params, now=now)
    payments, unresolved = payment_context if payment_context is not None else reporting_payment_context()
    if order_scope is not None:
        scope_ids = order_scope.order_by().values("pk")
        payments = payments.filter(order_id__in=scope_ids)
        unresolved = unresolved.filter(order_id__in=scope_ids)
    collected = in_window(payments, "paid_at", start, stop)
    breakdown = grouped_amounts(collected, "payment_method")
    gross = sum(breakdown.values(), ZERO)

    # Gateway attempts are canonical for return refunds. Wallet ledger credits
    # are canonical for wallet destinations, including cancellation refunds.
    attempts, credits, legacy, held_attempts, held_credits = reporting_refund_events(payments, unresolved)
    if order_scope is not None:
        attempts = attempts.filter(payment__order_id__in=scope_ids)
        credits = credits.filter(order_id__in=scope_ids)
        held_attempts = held_attempts.filter(payment__order_id__in=scope_ids)
        held_credits = held_credits.filter(order_id__in=scope_ids)
    # Refunds linked to an unverified historical online tender cannot be
    # attributed confidently. Hold all order-linked refunds for review.
    unresolved_gateway = amount_sum(in_window(held_attempts, "completed_at", start, stop))
    unresolved_wallet = amount_sum(in_window(held_credits, "created_at", start, stop))
    gateway_refunds = amount_sum(in_window(attempts, "completed_at", start, stop))
    wallet_refunds = amount_sum(in_window(credits, "created_at", start, stop))

    # Legacy cancellation refunds have only a payment-level gateway ID and
    # status. No trustworthy completion timestamp exists on Payment.
    undated_legacy = amount_sum(legacy)
    refunds = gateway_refunds + wallet_refunds + (undated_legacy if period == "all" else ZERO)

    # Outstanding refunds are current obligations. Count online attempts and
    # wallet portions separately; never also sum their enclosing batches.
    pending_attempts = RefundAttempt.objects.filter(status__in=("processing", "uncertain"))
    pending_wallet = ReturnRefundPortion.objects.filter(source="Wallet", status__in=("processing", "uncertain"))
    if order_scope is not None:
        pending_attempts = pending_attempts.filter(payment__order_id__in=scope_ids)
        pending_wallet = pending_wallet.filter(batch__return_request__order_id__in=scope_ids)
    pending_legacy = payments.filter(payment_method="Online", payment_status="refund_pending")
    any_attempt = RefundAttempt.objects.filter(payment_id=OuterRef("pk"))
    pending_legacy = pending_legacy.annotate(has_attempt=Exists(any_attempt)).filter(has_attempt=False)
    pending_refunds = amount_sum(pending_attempts.filter(status="processing")) + amount_sum(pending_wallet.filter(status="processing")) + amount_sum(pending_legacy)
    uncertain_refunds = amount_sum(pending_attempts.filter(status="uncertain")) + amount_sum(pending_wallet.filter(status="uncertain"))

    orders = in_window(order_scope if order_scope is not None else Order.objects.all(), "created_at", start, stop)
    status_counts = {r["order_status"]: r["count"] for r in orders.order_by().values("order_status").annotate(count=Count("pk"))}
    # Order snapshots are eligible only when the original verified tenders
    # reconcile exactly to the saved final amount.
    verified_total = payments.filter(order_id=OuterRef("pk")).order_by().values("order_id").annotate(
        total=Sum("amount")
    ).values("total")[:1]
    reconciled_orders = orders.annotate(
        verified_total=Subquery(verified_total, output_field=DecimalField(max_digits=20, decimal_places=2))
    ).filter(verified_total=F("final_amount"))
    booked = reconciled_orders.exclude(order_status="cancelled")
    snapshots = booked.aggregate(
        merchandise=Sum("total_amount"), coupon=Sum("coupon_discount"),
        shipping=Sum("shipping_charge"), tax=Sum("tax_amount"),
    )
    # Evidence gaps are reported by order date. Pending attempts are not
    # automatically considered evidence of a historical collection.
    evidence_candidates = orders.filter(payments__payment_status__in=SETTLED).distinct()
    missing_evidence = evidence_candidates.exclude(pk__in=reconciled_orders.values("pk")).count()

    cod_pending = Payment.objects.filter(
        payment_method="COD", payment_status="pending"
    ).exclude(order__order_status="cancelled")
    if order_scope is not None:
        cod_pending = cod_pending.filter(order_id__in=scope_ids)
    cod_pending = in_window(cod_pending, "order__created_at", start, stop)

    customers = User.objects.filter(is_admin=False, is_staff=False, is_superuser=False)
    customer_counts = customers.aggregate(
        total=Count("pk"), active=Count("pk", filter=Q(is_active=True, is_blocked=False)),
        blocked=Count("pk", filter=Q(is_blocked=True)),
    )
    products = Product.objects.filter(is_deleted=False)
    product_counts = products.aggregate(total=Count("pk"), active=Count("pk", filter=Q(is_active=True)))
    variants = inventory_snapshot()
    stock_counts = variants.aggregate(
        low=Count("pk", filter=Q(available__gt=0, available__lte=F("low_stock_threshold"))),
        out=Count("pk", filter=Q(available=0)),
    )
    methods = {method: money(breakdown.get(method, ZERO)) for method in ("COD", "Online", "Wallet")}
    return {
        "range": {"period": period, "timezone": "Asia/Kolkata",
                  "start_date": start.date().isoformat() if start else None,
                  "end_date": (stop.date() - timedelta(days=1)).isoformat() if stop else None},
        "basis": {"orders_and_booked_amounts": "order_created_at",
                  "collections": "payment_paid_at",
                  "completed_refunds": "refund_completed_at_or_wallet_credit_created_at",
                  "outstanding_refunds_and_catalog": "current_snapshot",
                  "pending_cod": "order_created_at"},
        "financial": {
            "gross_verified_payments": money(gross),
            "successful_refunds": money(refunds),
            "net_sales_collections": money(gross - refunds),
            "external_collections": money(breakdown.get("COD", ZERO) + breakdown.get("Online", ZERO)),
            "wallet_funded_sales": methods["Wallet"],
            "pending_cod_collections": money(amount_sum(cod_pending)),
            "pending_refunds": money(pending_refunds),
            "uncertain_refunds": money(uncertain_refunds),
            "coupon_discounts": money(snapshots["coupon"] or ZERO),
            "shipping_charges": money(snapshots["shipping"] or ZERO),
            "tax_amount": money(snapshots["tax"] or ZERO),
            "merchandise_subtotal": money(snapshots["merchandise"] or ZERO),
            "payment_method_breakdown": methods,
            "refund_destinations": {
                "gateway": money(gateway_refunds + (undated_legacy if period == "all" else ZERO)),
                "wallet": money(wallet_refunds),
            },
        },
        "orders": {"total": orders.count(), **{key: status_counts.get(key, 0) for key, _ in Order.ORDER_STATUS}},
        "customers": {"total": customer_counts["total"], "active": customer_counts["active"],
                      "blocked": customer_counts["blocked"],
                      "new": in_window(customers, "created_at", start, stop).count()},
        "products": {"total": product_counts["total"], "active": product_counts["active"],
                     "inactive": product_counts["total"] - product_counts["active"],
                     "low_stock_variants": stock_counts["low"], "out_of_stock_variants": stock_counts["out"]},
        "reconciliation": {"orders_with_incomplete_payment_evidence": missing_evidence,
                           "undated_legacy_gateway_refund_amount": money(undated_legacy),
                           "unreconciled_historical": {
                               "orders": unresolved.order_by().values("order_id").distinct().count(),
                               "online_payment_amount": money(amount_sum(in_window(unresolved, "paid_at", start, stop))),
                               "associated_gateway_refunds": money(unresolved_gateway),
                               "associated_wallet_refunds": money(unresolved_wallet),
                           }},
    }
