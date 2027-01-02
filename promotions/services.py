from decimal import Decimal, ROUND_HALF_UP
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import Coupon, CouponUsage

CENT = Decimal("0.01")


def _as_money(value, field="subtotal"):
    try:
        amount = Decimal(str(value))
    except Exception as exc:
        raise ValidationError({field: "Enter a valid monetary amount."}) from exc
    if not amount.is_finite() or amount < 0 or amount.as_tuple().exponent < -2:
        raise ValidationError({field: "Enter a non-negative amount with at most two decimal places."})
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def customer_has_qualifying_purchase(user):
    from orders.models import Order

    qualifying = Order.objects.filter(user=user).filter(
        Q(payments__payment_method="Online", payments__payment_status__in=("paid", "partially_refunded"))
        | Q(payments__payment_method="COD", order_status="delivered")
    ).exclude(order_status="cancelled").exclude(
        payments__payment_status="refunded"
    ).select_related("return_request").prefetch_related("items", "return_request__items__order_item")
    for order in qualifying.distinct():
        request = getattr(order, "return_request", None)
        if request and request.status == "refunded":
            returned = {row.order_item_id: row.quantity for row in request.items.all()}
            if order.items.exists() and all(returned.get(item.pk, 0) >= item.quantity for item in order.items.all()):
                continue
        return True
    return False


def _validate_coupon_record(coupon, subtotal, user, *, check_limits=True):
    subtotal = _as_money(subtotal)
    now = timezone.now()
    if not coupon.is_active:
        raise ValidationError({"code": "This coupon is inactive."})
    if coupon.start_date and now < coupon.start_date:
        raise ValidationError({"code": "This coupon is not yet available."})
    if coupon.expiry_date and now >= coupon.expiry_date:
        raise ValidationError({"code": "This coupon has expired."})
    if subtotal < coupon.min_order_amount:
        raise ValidationError({"code": "Minimum order amount is ₹%s." % coupon.min_order_amount})
    if user is not None:
        has_purchase = customer_has_qualifying_purchase(user)
        if coupon.customer_type == "new" and has_purchase:
            raise ValidationError({"code": "This coupon is for first-time customers."})
        if coupon.customer_type == "returning" and not has_purchase:
            raise ValidationError({"code": "This coupon is for returning customers."})
        if check_limits:
            usages = CouponUsage.objects.filter(coupon=coupon).exclude(status="released")
            if usages.filter(user=user).count() >= coupon.per_user_limit:
                raise ValidationError({"code": "You have reached this coupon's usage limit."})
    if check_limits and coupon.usage_limit is not None:
        reservations = CouponUsage.objects.filter(coupon=coupon, status="reserved").count()
        if coupon.used_count + reservations >= coupon.usage_limit:
            raise ValidationError({"code": "Coupon usage limit reached."})
    return subtotal


def calculate_coupon_discount(coupon, subtotal):
    subtotal = _as_money(subtotal)
    if coupon.discount_type == "percentage":
        discount = (subtotal * coupon.discount_value / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)
    elif coupon.discount_type == "fixed":
        discount = coupon.discount_value
    else:
        raise ValidationError({"code": "This coupon has an invalid discount type."})
    if coupon.discount_type == "percentage" and coupon.max_discount is not None:
        discount = min(discount, coupon.max_discount)
    return min(discount, subtotal).quantize(CENT, rounding=ROUND_HALF_UP)


def validate_coupon(code, subtotal, user=None, *, lock=False):
    normalized = (code or "").strip()
    if not normalized:
        raise ValidationError({"code": "Enter a coupon code."})
    queryset = Coupon.objects
    if lock:
        queryset = queryset.select_for_update()
    coupon = queryset.filter(code__iexact=normalized).first()
    if coupon is None:
        raise ValidationError({"code": "Invalid coupon code."})
    subtotal = _validate_coupon_record(coupon, subtotal, user)
    return coupon, calculate_coupon_discount(coupon, subtotal)


@transaction.atomic
def reserve_coupon_for_order(order, code, subtotal, *, consume=False):
    """Attach a coupon to a newly-created order under a serialized coupon lock."""
    if not code:
        return None, Decimal("0.00")
    coupon, discount = validate_coupon(code, subtotal, order.user, lock=True)
    order.coupon = coupon
    order.coupon_code_snapshot = coupon.code
    order.coupon_discount = discount
    order.save(update_fields=["coupon", "coupon_code_snapshot", "coupon_discount", "updated_at"])
    now = timezone.now()
    if consume:
        usage = CouponUsage.objects.create(
            coupon=coupon, user=order.user, order=order, status="redeemed", redeemed_at=now,
        )
        coupon.used_count += 1
        coupon.save(update_fields=["used_count", "updated_at"])
    else:
        CouponUsage.objects.create(
            coupon=coupon, user=order.user, order=order, status="reserved",
            reserved_until=now + timedelta(minutes=30),
        )
    return coupon, discount


@transaction.atomic
def redeem_order_coupon(order):
    """Consume the unique reservation when Razorpay confirms capture."""
    usage = CouponUsage.objects.select_for_update().filter(order=order).first()
    if not usage or usage.status == "redeemed":
        return False
    if usage.status != "reserved":
        raise ValidationError({"coupon": "Coupon reservation requires reconciliation."})
    coupon = Coupon.objects.select_for_update().get(pk=usage.coupon_id)
    usage.status = "redeemed"
    usage.redeemed_at = timezone.now()
    usage.reserved_until = None
    usage.save(update_fields=["status", "redeemed_at", "reserved_until", "updated_at"])
    coupon.used_count += 1
    coupon.save(update_fields=["used_count", "updated_at"])
    return True


@transaction.atomic
def release_order_coupon(order):
    """Release a reservation or full-order redemption exactly once."""
    usage = CouponUsage.objects.select_for_update().filter(order=order).first()
    if not usage or usage.status == "released":
        return False
    coupon = Coupon.objects.select_for_update().get(pk=usage.coupon_id)
    if usage.status == "redeemed":
        coupon.used_count = max(0, coupon.used_count - 1)
        coupon.save(update_fields=["used_count", "updated_at"])
    usage.status = "released"
    usage.released_at = timezone.now()
    usage.reserved_until = None
    usage.save(update_fields=["status", "released_at", "reserved_until", "updated_at"])
    return True


@transaction.atomic
def restore_order_coupon_for_retry(order):
    """Restore a released reservation only if the original discount is still valid."""
    usage = CouponUsage.objects.select_for_update().filter(order=order).first()
    if not usage:
        if order.coupon_id or order.coupon_discount:
            raise ValidationError({"coupon": "Coupon reservation requires reconciliation."})
        return
    if usage.status == "reserved":
        usage.reserved_until = timezone.now() + timedelta(minutes=30)
        usage.save(update_fields=["reserved_until", "updated_at"])
        return
    if usage.status != "released":
        raise ValidationError({"coupon": "Coupon usage requires reconciliation."})
    coupon = Coupon.objects.select_for_update().get(pk=usage.coupon_id)
    _validate_coupon_record(coupon, order.total_amount, order.user)
    if calculate_coupon_discount(coupon, order.total_amount) != order.coupon_discount:
        raise ValidationError({"coupon": "The original coupon discount can no longer be reserved."})
    usage.status = "reserved"
    usage.released_at = None
    usage.reserved_until = timezone.now() + timedelta(minutes=30)
    usage.save(update_fields=["status", "released_at", "reserved_until", "updated_at"])


def preview_coupon_for_cart(user, code):
    from cart.models import CartItem

    items = list(CartItem.objects.filter(cart__user=user).select_related("variant"))
    if not items:
        raise ValidationError({"detail": "Your cart is empty."})
    subtotal = sum((item.variant.selling_price * item.quantity for item in items), Decimal("0.00"))
    coupon, discount = validate_coupon(code, subtotal, user)
    return coupon, subtotal, discount


def preview_coupon_for_direct_purchase(user, code, direct_purchase):
    """Validate against the selected Buy It Now item using current server prices."""
    from orders.services import get_checkout_summary

    summary = get_checkout_summary(user, direct_purchase=direct_purchase)
    coupon, discount = validate_coupon(code, summary["subtotal"], user)
    return coupon, summary["subtotal"], discount

