"""Verified-purchase review operations. Existing feedback survives later returns."""
from decimal import Decimal

from django.db import IntegrityError, transaction
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from accounts.models import User
from orders.models import Order, OrderItem, ReturnItem
from payments.verification import verified_payment_queryset

from .models import ProductReview


def review_data(review):
    return {"id": review.pk, "product_id": review.product_id, "order_item_id": review.order_item_id,
            "rating": review.rating, "comment": review.comment, "status": review.status,
            "created_at": review.created_at, "updated_at": review.updated_at}


def order_review_actions(order, user, items):
    """Build the same customer-only eligibility data for orders and the eligibility API."""
    if not is_review_customer(user) or order.user_id != user.pk:
        return {}
    items = list(items)
    existing = {r.product_id: r for r in ProductReview.objects.filter(
        user=user, product_id__in=[item.variant.product_id for item in items])}
    verified = order.order_status == "delivered" and verified_order(order)
    returns = {}
    if verified:
        for row in ReturnItem.objects.filter(order_item_id__in=[item.pk for item in items]).select_related(
            "return_request", "replacement_variant"
        ):
            returns.setdefault(row.order_item_id, []).append(row)
    actions = {}
    for item in items:
        review = existing.get(item.variant.product_id)
        eligible, reason = (False, "Already reviewed.") if review else item_review_eligibility(
            user, item, verified=verified, returns=returns.get(item.pk, []))
        actions[item.pk] = {"order_item_id": item.pk, "product_id": item.variant.product_id,
                            "product_name": item.product_name, "eligible": eligible, "reason": reason,
                            "review": review_data(review) if review else None}
    return actions


def is_review_customer(user):
    return bool(user and user.is_authenticated and user.is_active and not user.is_blocked
                and not (user.is_admin or user.is_staff or user.is_superuser))


def verified_order(order):
    payments = list(verified_payment_queryset().filter(order=order).values_list("amount", flat=True))
    return bool(payments) and sum(payments, Decimal("0.00")) == order.final_amount


def item_review_eligibility(user, item, *, verified=None, returns=None):
    if not is_review_customer(user) or item.order.user_id != user.pk:
        return False, "This purchase is not available for review."
    if item.order.order_status != "delivered" or not (verified if verified is not None else verified_order(item.order)):
        return False, "A verified delivered purchase is required."
    if returns is None:
        returns = ReturnItem.objects.filter(order_item=item).select_related("return_request", "replacement_variant")
    unavailable = 0
    for row in returns:
        request = row.return_request
        if request.status in ("rejected", "cancelled") and not (request.inspected_at or request.picked_up_at):
            continue
        # A delivered exchange of the same product remains a verified purchase.
        if (request.return_type == "exchange" and request.status in ("replacement_delivered", "completed")
                and row.replacement_variant_id and row.replacement_variant.product_id == item.variant.product_id):
            continue
        unavailable += row.quantity
    if unavailable >= item.quantity:
        return False, "This item was returned or has an unresolved return."
    return True, "Verified purchase."


@transaction.atomic
def create_review(user, *, order_item_id, rating, comment):
    if not is_review_customer(user):
        raise PermissionDenied("Only active customers can review products.")
    # Serialize submissions for this customer, including different orders of the same product.
    locked_user = User.objects.select_for_update().get(pk=user.pk)
    if not is_review_customer(locked_user):
        raise PermissionDenied("Only active customers can review products.")
    item = OrderItem.objects.select_related("order", "variant").filter(pk=order_item_id, order__user=user).first()
    if not item:
        raise NotFound("Purchase not found.")
    Order.objects.select_for_update().get(pk=item.order_id)
    item.order.refresh_from_db()
    eligible, reason = item_review_eligibility(user, item)
    if not eligible:
        raise ValidationError({"order_item_id": reason})
    product_id = item.variant.product_id
    if ProductReview.objects.filter(user=user, product_id=product_id).exists():
        raise ValidationError({"detail": "You have already reviewed this product."})
    try:
        with transaction.atomic():
            return ProductReview.objects.create(user=user, product_id=product_id, order_item=item,
                                                 rating=rating, comment=comment, status="pending")
    except IntegrityError as exc:
        raise ValidationError({"detail": "You have already reviewed this product."}) from exc


@transaction.atomic
def update_own_review(user, pk, *, changes=None):
    if not is_review_customer(user):
        raise PermissionDenied("Only active customers can manage reviews.")
    review = ProductReview.objects.select_for_update().filter(pk=pk, user=user).first()
    if not review:
        raise NotFound("Review not found.")
    if changes is None:
        review.delete()
        return None
    for key, value in changes.items():
        setattr(review, key, value)
    review.status = "pending"
    review.save(update_fields=[*changes.keys(), "status", "updated_at"])
    return review
