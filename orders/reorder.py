import hashlib
import json

from django.db import IntegrityError, transaction
from rest_framework.exceptions import NotFound, ValidationError

from accounts.models import User
from cart.models import Cart, CartItem
from cart.serializers import MAX_CART_QUANTITY
from cart.services import get_available_stock, validate_variant_availability
from products.models import ProductVariant
from .models import Order, ReorderRequest


def _signature(quantities):
    return hashlib.sha256(json.dumps(sorted(quantities.items()), separators=(",", ":")).encode()).hexdigest()


def _record_request(order, request_key, signature, result):
    try:
        with transaction.atomic():
            ReorderRequest.objects.create(order=order, request_key=request_key, cart_signature=signature, result=result)
    except IntegrityError as exc:
        raise ValidationError({"detail": "This request reference is already in use."}) from exc


@transaction.atomic
def reorder_to_cart(user, order_id, request_key):
    # Serialize reorder requests for this customer, including requests from different tabs.
    User.objects.select_for_update().get(pk=user.pk)
    order = Order.objects.filter(pk=order_id, user=user).first()
    if not order:
        raise NotFound("Order not found.")
    if order.order_status not in ("delivered", "cancelled", "returned"):
        raise ValidationError({"detail": "Only delivered, cancelled or returned orders can be reordered."})
    prior = ReorderRequest.objects.filter(request_key=request_key).first()
    if prior:
        if prior.order_id != order.pk:
            raise ValidationError({"detail": "This request reference is already in use."})
        return {**prior.result, "replayed": True}

    requested = {}
    for item in order.items.order_by("pk"):
        row = requested.setdefault(item.variant_id, {"quantity": 0, "name": item.product_name, "price": item.unit_price})
        row["quantity"] += item.quantity
    variants = {v.pk: v for v in ProductVariant.objects.select_for_update(of=("self",))
                .select_related("product__category").filter(pk__in=requested).order_by("pk")}
    cart, _ = Cart.objects.get_or_create(user=user)
    cart = Cart.objects.select_for_update().get(pk=cart.pk)
    cart_items = {item.variant_id: item for item in CartItem.objects.select_for_update().filter(cart=cart).order_by("pk")}
    quantities = {pk: item.quantity for pk, item in cart_items.items()}
    signature = _signature(quantities)
    previous = ReorderRequest.objects.filter(order=order, cart_signature=signature).first()
    if previous and (previous.result.get("added_quantity", 0) or previous.result.get("status") == "already_added"):
        result = {"status": "already_added", "added_quantity": 0, "items": [], "replayed": False,
                  "message": "These items were already added. Review your cart."}
        _record_request(order, request_key, signature, result)
        return result

    rows = []
    added = 0
    for variant_id, row in requested.items():
        variant = variants.get(variant_id)
        reason = validate_variant_availability(variant) if variant else "This colour is no longer available."
        existing = quantities.get(variant_id, 0)
        allowed = 0 if reason else min(row["quantity"], max(0, min(MAX_CART_QUANTITY, get_available_stock(variant)) - existing))
        if not reason and allowed < row["quantity"]:
            reason = "Available stock or cart quantity limit reached."
        if allowed:
            if variant_id in cart_items:
                item = cart_items[variant_id]
                item.quantity += allowed
                item.save(update_fields=["quantity", "updated_at"])
            else:
                CartItem.objects.create(cart=cart, variant=variant, quantity=allowed)
            quantities[variant_id] = existing + allowed
            added += allowed
        rows.append({"variant_id": variant_id, "name": row["name"], "requested": row["quantity"],
                     "added": allowed, "message": reason,
                     "selling_price": str(variant.selling_price) if variant else None,
                     "price_changed": bool(variant and variant.selling_price != row["price"])})
    if added:
        cart.save(update_fields=["updated_at"])
    complete = added and all(row["added"] == row["requested"] for row in rows)
    result = {"status": "success" if complete else "partial" if added else "unavailable",
              "added_quantity": added, "items": rows, "replayed": False,
              "message": "Items added to your cart." if complete else
                         "Some items were added to your cart." if added else "No items could be added to your cart."}
    _record_request(order, request_key, _signature(quantities), result)
    return result
