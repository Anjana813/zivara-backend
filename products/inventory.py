from django.db import IntegrityError, transaction
from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from .models import ProductVariant, StockMovement


def get_reserved_quantity(variant_id):
    reserved = StockMovement.objects.filter(
        variant_id=variant_id
    ).aggregate(total=Sum("reserved_quantity_delta"))["total"] or 0
    if reserved < 0:
        raise ValidationError({"stock": "Stock reservations require reconciliation."})
    return reserved


@transaction.atomic
def record_stock_change(*, variant, previous, updated, reference, kind,
                        reason, administrator=None, order=None,
                        return_request=None, reserved_delta=0):
    """Persist a stock ledger entry for an already locked variant."""
    locked_variant = ProductVariant.objects.select_for_update().get(pk=variant.pk)
    if not reference or len(reference) > 255 or kind not in dict(StockMovement.MOVEMENT_TYPES):
        raise ValidationError({"operation_reference": "A valid movement type and reference are required."})
    changed = updated - previous
    valid = {
        "opening": changed >= 0 and reserved_delta == 0,
        "adjustment": reserved_delta == 0,
        "addition": changed > 0 and reserved_delta == 0,
        "reduction": changed < 0 and reserved_delta == 0,
        "deduction": changed < 0 and reserved_delta == 0,
        "restoration": changed > 0 and reserved_delta == 0,
        "reservation": changed == 0 and reserved_delta > 0,
        "reservation_release": changed == 0 and reserved_delta < 0,
        "reservation_deduction": changed < 0 and reserved_delta == changed,
    }
    if not valid[kind]:
        raise ValidationError({"movement_type": "Movement quantities do not match the movement type."})
    existing = StockMovement.objects.filter(operation_reference=reference).first()
    if existing:
        if (existing.variant_id, existing.previous_quantity, existing.updated_quantity,
                existing.changed_quantity, existing.movement_type, existing.reserved_quantity_delta,
                existing.order_id, existing.return_request_id) != (
                variant.pk, previous, updated, changed, kind, reserved_delta,
                getattr(order, "pk", None), getattr(return_request, "pk", None)):
            raise ValidationError({"operation_reference": "This operation reference was already used for a different stock change."})
        return existing
    if locked_variant.stock != updated:
        raise ValidationError({"stock": "Stock quantity does not match the recorded movement."})
    if previous < 0 or updated < 0:
        raise ValidationError({"stock": "Stock cannot be negative."})
    reserved = get_reserved_quantity(variant.pk) + reserved_delta
    if reserved < 0 or updated < reserved:
        raise ValidationError({"stock": "Stock cannot be lower than reserved units."})
    try:
        with transaction.atomic():
            return StockMovement.objects.create(
                variant=variant, previous_quantity=previous,
                changed_quantity=changed, updated_quantity=updated,
                reserved_quantity_delta=reserved_delta, movement_type=kind,
                reason=reason[:500], administrator=administrator, order=order,
                return_request=return_request, operation_reference=reference,
            )
    except IntegrityError:
        raise ValidationError({"operation_reference": "Stock reference requires reconciliation."}) from None


@transaction.atomic
def adjust_stock(*, variant_id, change, reference, kind, reason,
                 administrator=None, order=None, return_request=None,
                 reserved_delta=0):
    variant = ProductVariant.objects.select_for_update().filter(pk=variant_id).first()
    if not variant:
        raise ValidationError({"variant": "Variant not found."})
    existing = StockMovement.objects.filter(operation_reference=reference).first()
    if existing:
        if (existing.variant_id != variant.pk or existing.changed_quantity != change
                or existing.movement_type != kind or existing.reserved_quantity_delta != reserved_delta
                or existing.order_id != getattr(order, "pk", None)
                or existing.return_request_id != getattr(return_request, "pk", None)):
            raise ValidationError({"operation_reference": "This reference was already used for a different stock change."})
        return existing
    previous = variant.stock
    updated = previous + change
    if updated < 0:
        raise ValidationError({"stock": "Stock cannot be reduced below zero."})
    if updated < get_reserved_quantity(variant.pk) + reserved_delta:
        raise ValidationError({"stock": "Stock cannot be reduced below reserved units."})
    variant.stock = updated
    variant.save(update_fields=["stock", "updated_at"])
    return record_stock_change(
        variant=variant, previous=previous, updated=updated,
        reference=reference, kind=kind, reason=reason,
        administrator=administrator, order=order,
        return_request=return_request, reserved_delta=reserved_delta,
    )
