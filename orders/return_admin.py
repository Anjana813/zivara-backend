from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from orders.models import Order, ReturnItem, ReturnRequest, ReturnTracking
from payments.models import Payment
from products.inventory import adjust_stock, get_reserved_quantity, record_stock_change
from products.models import ProductVariant, StockMovement


RETURN_TRANSITIONS = {
    "pending": {"approved", "rejected"},
    "approved": {"pickup_scheduled", "cancelled"},
    "pickup_scheduled": {"picked_up", "cancelled"},
    "picked_up": {"inspected", "cancelled"},
    "inspected": {"replacement_preparing", "cancelled"},
    "replacement_preparing": {"replacement_shipped", "cancelled"},
    "replacement_shipped": {"replacement_delivered"},
    "replacement_delivered": {"completed"},
    "refund_failed": {"refund_processing"},
}


def _return_queryset():
    return ReturnRequest.objects.select_related(
        "order", "order__user", "order__coupon"
    ).prefetch_related(
        "items__order_item__variant__product",
        "items__replacement_variant__product",
        "images", "tracking_history", "refund_attempts",
        "refund_batches__portions__gateway_attempts",
    )


def _require_exchange_reservation(request, order, item, variant):
    reference = f"return:{request.pk}:exchange-reserve:item:{item.pk}"
    movement = StockMovement.objects.filter(operation_reference=reference).first()
    if (not movement or movement.variant_id != variant.pk or movement.order_id != order.pk
            or movement.return_request_id != request.pk or movement.movement_type != "reservation"
            or movement.changed_quantity != 0 or movement.reserved_quantity_delta != item.quantity):
        raise ValidationError({"items": "Exchange reservation requires reconciliation."})


def transition_return(return_id, *, target, administrator, response="",
                      pickup_scheduled_at=None, inspection_items=None):
    """Apply one auditable return transition and its stock effects atomically."""
    with transaction.atomic():
        request = ReturnRequest.objects.select_for_update().filter(pk=return_id).first()
        if not request:
            raise NotFound("Return request not found.")
        order = Order.objects.select_for_update().get(pk=request.order_id)
        if target == request.status:
            return _return_queryset().get(pk=request.pk)
        if target not in RETURN_TRANSITIONS.get(request.status, set()):
            raise ValidationError({"status": f"Cannot transition from {request.status} to {target}."})
        items = list(ReturnItem.objects.select_for_update(of=("self",)).filter(return_request=request).select_related(
            "order_item", "order_item__variant", "replacement_variant", "replacement_variant__product"
        ).order_by("id"))
        response = (response or "").strip()
        if target in ("rejected", "cancelled") and len(response) < 3:
            raise ValidationError({"admin_response": "Provide a reason for rejecting or cancelling this request."})
        if target == "pickup_scheduled" and not pickup_scheduled_at:
            raise ValidationError({"pickup_scheduled_at": "Choose a pickup date and time."})

        if target == "approved" and request.return_type == "exchange":
            variant_ids = sorted({item.replacement_variant_id for item in items if item.replacement_variant_id})
            variants = {variant.pk: variant for variant in ProductVariant.objects.select_for_update().filter(
                pk__in=variant_ids
            ).order_by("pk")}
            needed = {}
            for item in items:
                variant = variants.get(item.replacement_variant_id)
                original = item.order_item
                if (not variant or variant.product_id != original.variant.product_id
                        or not variant.is_active or not variant.product.is_active
                        or variant.product.is_deleted or variant.selling_price != original.unit_price):
                    raise ValidationError({"items": "Replacement product is no longer eligible."})
                needed[variant.pk] = needed.get(variant.pk, 0) + item.quantity
            for variant_id, quantity in needed.items():
                variant = variants[variant_id]
                if variant.stock - get_reserved_quantity(variant.pk) < quantity:
                    raise ValidationError({"items": "Insufficient available stock for exchange reservation."})
            for item in items:
                variant = variants[item.replacement_variant_id]
                reference = f"return:{request.pk}:exchange-reserve:item:{item.pk}"
                record_stock_change(
                    variant=variant, previous=variant.stock, updated=variant.stock,
                    reference=reference, kind="reservation", reserved_delta=item.quantity,
                    reason="Replacement stock reserved for approved exchange.",
                    administrator=administrator, order=order, return_request=request,
                )

        if target == "inspected":
            if request.return_type == "exchange" and not any(item.replacement_variant_id for item in items):
                raise ValidationError({"items": "Exchange replacement details are missing."})
            if not isinstance(inspection_items, list) or len(inspection_items) != len(items):
                raise ValidationError({"items": "Provide an inspection result for every returned item."})
            inspection_map = {}
            for row in inspection_items:
                if not isinstance(row, dict) or row.get("id") in inspection_map:
                    raise ValidationError({"items": "Inspection items must be unique and valid."})
                inspection_map[row["id"]] = row.get("resellable_quantity")
            if set(inspection_map) != {item.pk for item in items}:
                raise ValidationError({"items": "Inspection results must match the selected return items."})
            variant_ids = sorted({item.order_item.variant_id for item in items})
            variants = {variant.pk: variant for variant in ProductVariant.objects.select_for_update().filter(
                pk__in=variant_ids
            ).order_by("pk")}
            for item in items:
                value = inspection_map[item.pk]
                if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > item.quantity:
                    raise ValidationError({"items": f"Invalid resellable quantity for {item.order_item.product_name}."})
            for item in items:
                quantity = inspection_map[item.pk]
                item.resellable_quantity = quantity
                item.save(update_fields=["resellable_quantity"])
                if quantity:
                    variant = variants[item.order_item.variant_id]
                    adjust_stock(
                        variant_id=variant.pk, change=quantity,
                        reference=f"return:{request.pk}:restore:item:{item.pk}",
                        kind="restoration", reason="Inspected resellable return restored to stock.",
                        administrator=administrator, order=order, return_request=request,
                    )

        if target == "replacement_shipped":
            if request.return_type != "exchange":
                raise ValidationError({"status": "Only exchanges have replacement dispatch."})
            variant_ids = sorted({item.replacement_variant_id for item in items if item.replacement_variant_id})
            variants = {variant.pk: variant for variant in ProductVariant.objects.select_for_update().filter(
                pk__in=variant_ids
            ).order_by("pk")}
            for item in items:
                variant = variants.get(item.replacement_variant_id)
                if not variant:
                    raise ValidationError({"items": "Replacement variant is unavailable."})
                _require_exchange_reservation(request, order, item, variant)
                if get_reserved_quantity(variant.pk) < item.quantity:
                    raise ValidationError({"items": "Exchange reservation requires reconciliation."})
            for item in items:
                variant = variants[item.replacement_variant_id]
                adjust_stock(
                    variant_id=variant.pk, change=-item.quantity,
                    reserved_delta=-item.quantity,
                    reference=f"return:{request.pk}:replacement-dispatch:item:{item.pk}",
                    kind="reservation_deduction", reason="Reserved replacement dispatched.",
                    administrator=administrator, order=order, return_request=request,
                )

        if target == "cancelled":
            if request.return_type == "exchange":
                variant_ids = sorted({item.replacement_variant_id for item in items if item.replacement_variant_id})
                variants = {variant.pk: variant for variant in ProductVariant.objects.select_for_update().filter(
                    pk__in=variant_ids
                ).order_by("pk")}
                for item in items:
                    variant = variants.get(item.replacement_variant_id)
                    if not variant:
                        continue
                    reference = f"return:{request.pk}:exchange-release:item:{item.pk}"
                    if StockMovement.objects.filter(operation_reference=reference).exists():
                        raise ValidationError({"items": "Exchange release requires reconciliation."})
                    _require_exchange_reservation(request, order, item, variant)
                    if get_reserved_quantity(variant.pk) < item.quantity:
                        raise ValidationError({"items": "Exchange reservation requires reconciliation."})
                    record_stock_change(
                        variant=variant, previous=variant.stock, updated=variant.stock,
                        reserved_delta=-item.quantity, reference=reference,
                        kind="reservation_release", reason="Unused exchange reservation released.",
                        administrator=administrator, order=order, return_request=request,
                    )

        request.status = target
        fields = ["status", "updated_at"]
        if response:
            request.admin_response = response
            fields.append("admin_response")
        if target == "pickup_scheduled":
            request.pickup_scheduled_at = pickup_scheduled_at
            fields.append("pickup_scheduled_at")
        if target == "picked_up":
            request.picked_up_at = timezone.now()
            fields.append("picked_up_at")
        if target == "inspected":
            request.inspected_at = timezone.now()
            fields.append("inspected_at")
        request.save(update_fields=fields)
        descriptions = {
            "approved": "Return request approved by administrator.",
            "rejected": response,
            "pickup_scheduled": "Pickup scheduled administratively; no courier booking was made.",
            "picked_up": "Return collection confirmed by administrator.",
            "inspected": "Returned items inspected; resellable quantities recorded.",
            "cancelled": "Return or exchange cancelled by administrator.",
            "replacement_preparing": "Replacement preparation started.",
            "replacement_shipped": "Replacement marked dispatched; no courier booking was made.",
            "replacement_delivered": "Replacement delivery confirmed by administrator.",
            "completed": "Return or exchange completed.",
        }
        ReturnTracking.objects.create(return_request=request, status=target,
                                      description=descriptions.get(target, response))
        from referrals.eligibility import schedule_referral_evaluation
        schedule_referral_evaluation(order.user_id)
        return _return_queryset().get(pk=request.pk)


def eligible_refund_amount(return_request):
    eligible = return_request.items.aggregate(total=Sum("refund_amount"))["total"] or Decimal("0.00")
    if return_request.refund_method == "wallet":
        succeeded = return_request.refunded_amount or Decimal("0.00")
    else:
        from payments.models import RefundAttempt, ReturnRefundBatch, ReturnRefundPortion
        batches = ReturnRefundBatch.objects.filter(return_request=return_request)
        if batches.exists():
            succeeded = ReturnRefundPortion.objects.filter(
                batch__in=batches, status="successful"
            ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            succeeded += RefundAttempt.objects.filter(
                return_request=return_request, status="successful", portion__isnull=True
            ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        else:
            succeeded = RefundAttempt.objects.filter(
                return_request=return_request, status="successful"
            ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    succeeded = succeeded or Decimal("0.00")
    return max(Decimal("0.00"), eligible - succeeded).quantize(Decimal("0.01"))
