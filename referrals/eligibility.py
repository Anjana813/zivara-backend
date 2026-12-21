"""Evaluate referral purchases using persisted order and payment evidence."""

import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from accounts.models import OTPVerification, User
from orders.models import Order, ReturnRequest
from orders.return_policy import get_return_window
from payments.models import GatewayPaymentAttempt, Payment, RefundAttempt, ReturnRefundBatch
from payments.services import get_verified_order_payment_totals
from wallet.models import WalletReservation, WalletTransaction
from wallet.services import credit_wallet

from .models import PendingReferral, ReferralReconciliation, ReferralReward
from .services import _validate_customer, ReferralError

logger = logging.getLogger(__name__)
ZERO = Decimal("0.00")
TERMINAL_RETURNS = {"rejected", "cancelled", "refunded", "completed"}
SETTLED_REFUNDS = {None, "", "not_initiated", "not_applicable", "refunded"}
SUPPORTED_METHODS = ({"COD"}, {"Online"}, {"Wallet"}, {"Wallet", "COD"}, {"Wallet", "Online"})


@dataclass(frozen=True)
class PurchaseEvaluation:
    eligible: bool
    reason: str
    retained_amount: Decimal | None = None
    eligible_at: datetime | None = None
    review: bool = False


def retained_merchandise(order):
    """Allocate the coupon in paise, then remove quantities actually returned.

    Order item prices already include product discounts. Tax and shipping are
    excluded. The cumulative allocation follows the order return service.
    """
    items = list(order.items.order_by("id"))
    subtotal = sum((item.total_price for item in items), ZERO)
    if (not items or subtotal <= 0 or subtotal != order.total_amount
            or not ZERO <= order.coupon_discount <= subtotal
            or order.tax_amount < 0 or order.shipping_charge < 0
            or subtotal - order.coupon_discount + order.tax_amount + order.shipping_charge != order.final_amount
            or any(i.quantity < 1 or i.unit_price < 0 or i.unit_price * i.quantity != i.total_price for i in items)):
        raise ValueError("Order amounts require reconciliation.")

    returned = {}
    for request in ReturnRequest.objects.filter(order=order).prefetch_related("items"):
        if request.status not in TERMINAL_RETURNS or request.refund_status not in SETTLED_REFUNDS:
            raise ValueError("A return or refund is unresolved.")
        # A rejected request before inspection has no returned merchandise.
        if not request.inspected_at and request.status in {"rejected", "cancelled"}:
            continue
        if not request.inspected_at and request.status in {"refunded", "completed"}:
            raise ValueError("Return inspection requires reconciliation.")
        rows = list(request.items.all())
        if request.status in {"refunded", "completed"} and not rows:
            raise ValueError("Return items require reconciliation.")
        for row in rows:
            returned[row.order_item_id] = returned.get(row.order_item_id, 0) + row.quantity
    if set(returned) - {item.pk for item in items}:
        raise ValueError("Return items require reconciliation.")

    subtotal_paise = int(subtotal * 100)
    net_paise = int((subtotal - order.coupon_discount) * 100)
    cumulative = allocated = retained = 0
    for item in items:
        quantity = returned.get(item.pk, 0)
        if not 0 <= quantity <= item.quantity:
            raise ValueError("Return quantities require reconciliation.")
        cumulative += int(item.total_price * 100)
        next_allocation = net_paise * cumulative // subtotal_paise
        item_paise = next_allocation - allocated
        allocated = next_allocation
        retained += item_paise - item_paise * quantity // item.quantity
    return (Decimal(retained) / 100).quantize(Decimal("0.01"))


def evaluate_purchase(order, minimum, *, now=None):
    now = now or timezone.now()
    if order.order_status != "delivered":
        return PurchaseEvaluation(False, "Order is not delivered.", review=True)
    payments = list(order.payments.all())
    total, _, methods = get_verified_order_payment_totals(order, payments)
    if (not payments or len(methods) != len(payments) or methods not in SUPPORTED_METHODS
            or total != order.final_amount
            or any(p.payment_status not in {"paid", "partially_refunded", "refunded"} for p in payments)):
        return PurchaseEvaluation(False, "Full payment could not be verified.", review=True)
    if GatewayPaymentAttempt.objects.filter(payment__order=order, status="duplicate").exists():
        return PurchaseEvaluation(False, "Duplicate gateway capture requires reconciliation.", review=True)
    wallet_amount = sum((p.amount for p in payments if p.payment_method == "Wallet"), ZERO)
    if wallet_amount:
        debited = WalletTransaction.objects.filter(
            order=order, wallet__user_id=order.user_id, transaction_type="debit", purpose="order_payment"
        ).aggregate(total=Sum("amount"))["total"] or ZERO
        if debited != wallet_amount:
            return PurchaseEvaluation(False, "Wallet payment requires reconciliation.", review=True)
        reservation = WalletReservation.objects.filter(order=order).first()
        if ((reservation and (reservation.status != "captured" or reservation.amount != wallet_amount
                              or reservation.wallet.user_id != order.user_id))
                or ("Online" in methods and not reservation)):
            return PurchaseEvaluation(False, "Wallet reservation requires reconciliation.", review=True)

    if (RefundAttempt.objects.filter(payment__order=order, status__in=["processing", "uncertain"]).exists()
            or ReturnRefundBatch.objects.filter(return_request__order=order, status__in=[
                "processing", "partially_refunded", "uncertain"
            ]).exists()):
        return PurchaseEvaluation(False, "A refund is unresolved.", review=True)
    if (any(p.payment_status in {"partially_refunded", "refunded"} for p in payments)
            and not ReturnRequest.objects.filter(order=order, status__in=["refunded", "completed"], inspected_at__isnull=False).exists()):
        return PurchaseEvaluation(False, "Refunded payment requires return reconciliation.", review=True)
    try:
        retained = retained_merchandise(order)
    except ValueError as exc:
        return PurchaseEvaluation(False, str(exc), review=True)
    gateway_refunds = RefundAttempt.objects.filter(payment__order=order, status="successful").aggregate(total=Sum("amount"))["total"] or ZERO
    wallet_refunds = WalletTransaction.objects.filter(
        order=order, transaction_type="credit", purpose__in=["return_refund", "cancellation_refund", "payment_reversal"]
    ).aggregate(total=Sum("amount"))["total"] or ZERO
    if order.final_amount - gateway_refunds - wallet_refunds < retained:
        return PurchaseEvaluation(False, "Refunds exceed the retained merchandise value.", retained, review=True)
    if any(p.payment_status in {"partially_refunded", "refunded"} for p in payments) and not (gateway_refunds or wallet_refunds):
        return PurchaseEvaluation(False, "Refund ledger requires reconciliation.", retained, review=True)
    if retained < minimum:
        return PurchaseEvaluation(False, "Retained merchandise is below the qualifying amount.", retained, review=True)

    # Only the actual order status history establishes delivery. Test shipment
    # tracking and simulated provider events never establish this timestamp.
    window = get_return_window(order, now=now)
    if not window.deadline:
        return PurchaseEvaluation(False, "Confirmed delivery time is unavailable.", retained)
    deadline = window.deadline
    if now < deadline:
        return PurchaseEvaluation(False, "Return period has not expired.", retained, deadline)
    return PurchaseEvaluation(True, "Purchase qualifies.", retained, deadline)


@transaction.atomic
def process_referral_reward(reward_id, *, dry_run=False, now=None):
    """Revalidate under locks and credit at most once. Return a result label."""
    reward = ReferralReward.objects.select_for_update().get(pk=reward_id)
    if reward.status == ReferralReward.Status.CREDITED and not reward.qualifying_order_id:
        return "already_credited"  # Preserve historical credits without inventing an order.
    # Order creation and return submission lock the customer before the order.
    users = {u.pk: u for u in User.objects.select_for_update().filter(
        pk__in=[reward.referrer_id, reward.referred_user_id]
    ).order_by("pk")}
    try:
        _validate_customer(users.get(reward.referrer_id), role="Referrer")
        _validate_customer(users.get(reward.referred_user_id), role="Referred customer")
        if reward.referral_code.user_id != reward.referrer_id:
            raise ReferralError("Referral code owner changed.")
        verified = (PendingReferral.objects.filter(referred_user_id=reward.referred_user_id,
                    status=PendingReferral.Status.FINALIZED).exists()
                    or OTPVerification.objects.filter(user_id=reward.referred_user_id,
                       purpose="registration", is_verified=True).exists())
        if not verified:
            raise ReferralError("Referred account verification requires reconciliation.")
    except ReferralError:
        if reward.status == ReferralReward.Status.CREDITED and reward.qualifying_order_id:
            if not dry_run:
                ReferralReconciliation.objects.get_or_create(reward=reward, defaults={"reason": "Referral account eligibility changed."})
            return "review"
        return "pending"

    if reward.status == ReferralReward.Status.CREDITED:
        order = Order.objects.select_for_update().get(pk=reward.qualifying_order_id)
        if order.user_id != reward.referred_user_id:
            if not dry_run:
                ReferralReconciliation.objects.get_or_create(reward=reward, defaults={"reason": "Qualifying order ownership changed."})
            return "review"
        result = evaluate_purchase(order, reward.minimum_order_amount, now=now)
        if result.review:
            if not dry_run:
                ReferralReconciliation.objects.get_or_create(reward=reward, defaults={
                    "reason": result.reason, "retained_amount": result.retained_amount,
                })
            return "review"
        return "already_credited"
    if reward.status == ReferralReward.Status.INELIGIBLE:
        return "pending"

    orders = Order.objects.select_for_update().filter(
        user_id=reward.referred_user_id, order_status="delivered"
    ).order_by("created_at", "id")
    for order in orders:
        # Payment updates and return transitions serialize on the order row.
        list(Payment.objects.select_for_update().filter(order=order).order_by("id"))
        result = evaluate_purchase(order, reward.minimum_order_amount, now=now)
        if not result.eligible:
            continue
        if not getattr(settings, "REFERRAL_AUTO_CREDIT_ENABLED", False):
            return "pending"
        if dry_run:
            return "would_credit"
        reference = f"referral-reward:{reward.pk}"
        entry = credit_wallet(users[reward.referrer_id], reward.reward_amount, purpose="referral_reward",
                              operation_reference=reference, description=f"Referral reward for order {order.order_number}.")
        reward.qualifying_order = order
        reward.eligible_at = result.eligible_at
        reward.status = ReferralReward.Status.CREDITED
        reward.is_credited = True
        reward.credited_at = now or timezone.now()
        reward.wallet_transaction_reference = entry.operation_reference
        reward.ineligibility_reason = ""
        reward.save(update_fields=["qualifying_order", "eligible_at", "status", "is_credited", "credited_at",
                                   "wallet_transaction_reference", "ineligibility_reason"])
        return "credited"
    return "pending"


def process_referrals_for_user(user_id):
    """Best effort after-commit hook. The scheduled command retries failures."""
    try:
        ids = ReferralReward.objects.filter(referred_user_id=user_id).exclude(
            status=ReferralReward.Status.INELIGIBLE
        ).values_list("pk", flat=True)
        for reward_id in ids:
            process_referral_reward(reward_id)
    except Exception:
        logger.exception("Referral evaluation failed for customer %s", user_id)


def schedule_referral_evaluation(user_id):
    transaction.on_commit(lambda: process_referrals_for_user(user_id))
