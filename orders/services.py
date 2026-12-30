from config.public_media import image_url as public_image_url
from decimal import Decimal
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction, IntegrityError
from django.db.models import Sum
from django.utils import timezone

from accounts.models import Address, User
from cart.models import Cart, CartItem
from products.models import ProductVariant
from products.inventory import adjust_stock, get_reserved_quantity
from payments.models import Payment
from adminpanel.models import ShippingSettings

from rest_framework.exceptions import NotFound, ValidationError

from .models import (
    Order,
    OrderItem,
    ShippingAddress,
    OrderTracking,
    ReturnRequest,
)



# ==========================================
# SHIPPING CHARGE CALCULATION
# ==========================================

def calculate_shipping_charge(subtotal):

    settings, _ = ShippingSettings.objects.get_or_create(
        id=1
    )

    # Shipping charges disabled
    if not settings.is_enabled:
        return Decimal("0.00")

    # Check free shipping eligibility
    if (
        settings.free_shipping_enabled
        and subtotal >= settings.free_shipping_min_amount
    ):
        return Decimal("0.00")

    # Apply standard shipping charge
    return settings.shipping_charge

# ==========================================
# 1. CHECKOUT SUMMARY
# ==========================================

def _direct_purchase_lines(user, direct_purchase, *, lock=False):
    """Build a one-item checkout selection without touching the customer's cart."""
    if not direct_purchase:
        return None
    variant_id = direct_purchase.get("variant_id")
    quantity = direct_purchase.get("quantity")
    if not isinstance(variant_id, int) or variant_id < 1 or not isinstance(quantity, int) or not 1 <= quantity <= 20:
        raise ValidationError({"direct_purchase": "Select a valid product variant and quantity (1–20)."})
    queryset = ProductVariant.objects.select_related("product", "product__category")
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    variant = queryset.filter(pk=variant_id).first()
    if not variant:
        raise ValidationError({"direct_purchase": "This product variant is unavailable."})
    product = variant.product
    if not product.is_active or product.is_deleted or not variant.is_active or not product.category.is_active or product.category.is_deleted:
        raise ValidationError({"direct_purchase": "This product variant is unavailable."})
    available = variant.stock - get_reserved_quantity(variant.pk)
    if quantity > available:
        raise ValidationError({"direct_purchase": f"Only {max(0, available)} items are currently available."})
    return [SimpleNamespace(id=-variant.pk, variant=variant, variant_id=variant.pk, quantity=quantity)]


def _checkout_lines(user, direct_purchase=None, *, lock=False):
    if direct_purchase:
        return _direct_purchase_lines(user, direct_purchase, lock=lock), None
    cart_queryset = Cart.objects
    if lock:
        cart_queryset = cart_queryset.select_for_update()
    cart = cart_queryset.filter(user=user).first()
    if not cart:
        return [], None
    items_queryset = CartItem.objects
    if lock:
        items_queryset = items_queryset.select_for_update()
    items = list(items_queryset.filter(cart=cart).select_related("variant", "variant__product", "variant__product__category").order_by("id"))
    return items, cart


def _idempotent_order_matches_direct_purchase(order, direct_purchase):
    if not direct_purchase:
        return True
    rows = list(order.items.order_by("variant_id").values_list("variant_id", "quantity"))
    return rows == [(direct_purchase["variant_id"], direct_purchase["quantity"])]


def get_checkout_summary(user, coupon_code=None, direct_purchase=None):

    cart_items, _ = _checkout_lines(user, direct_purchase)

    if not cart_items:
        raise ValidationError({
            "detail": "Your cart is empty."
        })

    items = []
    subtotal = Decimal("0.00")
    total_quantity = 0

    for item in cart_items:

        variant = item.variant
        product = variant.product

        # Validate product availability
        if (
            not product.is_active
            or product.is_deleted
            or not variant.is_active
            or not product.category.is_active
        ):
            raise ValidationError({
                "detail": (
                    f"{product.name} - "
                    f"{variant.colour} is unavailable."
                )
            })

        # Validate available stock
        available_stock = variant.stock - get_reserved_quantity(variant.pk)
        if item.quantity > available_stock:
            raise ValidationError({
                "detail": (
                    f"Insufficient stock for "
                    f"{product.name} - {variant.colour}. "
                    f"Available stock: {available_stock}."
                )
            })

        # Calculate actual selling price
        unit_price = variant.selling_price

        item_total = unit_price * item.quantity

        subtotal += item_total
        total_quantity += item.quantity

        # ==================================
        # GET PRODUCT IMAGE
        # ==================================

        # Get selected colour variant image
        product_image = variant.images.order_by(
            "-is_primary",
            "id"
        ).first()

        # Fall back to common product image
        if not product_image:

            product_image = product.images.filter(
                variant__isnull=True
            ).order_by(
                "-is_primary",
                "id"
            ).first()

        # Prepare checkout item
        items.append({
            "cart_item_id": item.id,

            "product_id": product.id,

            "variant_id": variant.id,

            "product_name": product.name,

            "product_image": (
                public_image_url(product_image.image)
                if product_image and product_image.image
                else None
            ),

            "colour": variant.colour,

            "quantity": item.quantity,

            "unit_price": unit_price,

            "item_total": item_total,

            "available_stock": max(0, available_stock),
        })

    # ======================================
    # CHECKOUT CHARGES
    # ======================================

    shipping_charge = calculate_shipping_charge(subtotal)

    tax_amount = Decimal("0.00")

    coupon_discount = Decimal("0.00")
    applied_coupon = None
    if coupon_code:
        from promotions.services import validate_coupon
        applied_coupon, coupon_discount = validate_coupon(coupon_code, subtotal, user)

    final_amount = (
        subtotal
        + shipping_charge
        + tax_amount
        - coupon_discount
    )

    return {
        "items": items,

        "unique_items": len(items),

        "total_quantity": total_quantity,

        "subtotal": subtotal,

        "shipping_charge": shipping_charge,

        "tax_amount": tax_amount,

        "coupon_discount": coupon_discount,

        "coupon_code": applied_coupon.code if applied_coupon else "",

        "final_amount": final_amount,
    }


# ==========================================
# 2. CREATE CASH ON DELIVERY ORDER
# ==========================================

def create_cod_order(
    user,
    address_id,
    idempotency_key,
    coupon_code=None,
    wallet_amount=Decimal("0.00"),
    payment_method="COD",
    direct_purchase=None,
):

    try:
        wallet_amount = Decimal(str(wallet_amount)).quantize(Decimal("0.01"))
    except Exception:
        raise ValidationError({"wallet_amount": "Enter a valid wallet amount."})
    if wallet_amount < 0 or payment_method not in ("COD", "Wallet"):
        raise ValidationError({"wallet_amount": "Invalid wallet payment selection."})

    try:

        with transaction.atomic():

            # ==================================
            # LOCK CUSTOMER
            # ==================================

            User.objects.select_for_update().get(
                pk=user.pk
            )

            # ==================================
            # PREVENT DUPLICATE ORDERS
            # ==================================

            existing_order = Order.objects.filter(
                idempotency_key=idempotency_key
            ).first()

            if existing_order:

                if existing_order.user_id != user.id:

                    raise ValidationError({
                        "detail": "Invalid order request."
                    })

                if existing_order.is_direct_purchase != bool(direct_purchase):
                    raise ValidationError({"direct_purchase": "This order request cannot be reused for a different checkout type."})

                if not _idempotent_order_matches_direct_purchase(existing_order, direct_purchase):
                    raise ValidationError({"direct_purchase": "This order request is already tied to different products."})

                if (coupon_code or "").strip().upper() != existing_order.coupon_code_snapshot:
                    raise ValidationError({"coupon_code": "This order request is already tied to a different coupon selection."})

                existing_wallet_paid = existing_order.payments.filter(payment_method="Wallet", payment_status="paid").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
                if existing_wallet_paid != wallet_amount:
                    raise ValidationError({"wallet_amount": "This idempotency key is already tied to a different wallet selection."})

                return existing_order, False

            # ==================================
            # VALIDATE SELECTED ADDRESS
            # ==================================

            address = (
                Address.objects.select_for_update()
                .filter(
                    id=address_id,
                    user=user
                )
                .first()
            )

            if not address:

                raise ValidationError({
                    "address_id": (
                        "Invalid shipping address."
                    )
                })

            if len(address.street_address) > 255:

                raise ValidationError({
                    "address_id": (
                        "Street address must not exceed "
                        "255 characters."
                    )
                })

            # ==================================
            # LOCK CUSTOMER CART
            # ==================================

            cart_items, cart = _checkout_lines(user, direct_purchase, lock=True)

            if not cart_items:

                raise ValidationError({
                    "detail": "Your cart is empty."
                })

            variant_ids = [
                item.variant_id
                for item in cart_items
            ]

            # ==================================
            # LOCK PRODUCT VARIANTS
            # ==================================

            variants = (
                ProductVariant.objects
                .select_for_update(of=("self",))
                .select_related(
                    "product",
                    "product__category"
                )
                .filter(id__in=variant_ids)
                .order_by("id")
            )

            variant_map = {
                variant.id: variant
                for variant in variants
            }

            subtotal = Decimal("0.00")

            order_items_data = []

            # ==================================
            # VALIDATE STOCK AND PRICES
            # ==================================

            for cart_item in cart_items:

                variant = variant_map.get(
                    cart_item.variant_id
                )

                if not variant:

                    raise ValidationError({
                        "detail": (
                            "A product is unavailable."
                        )
                    })

                product = variant.product

                # Validate product availability
                if (
                    not product.is_active
                    or product.is_deleted
                    or not variant.is_active
                    or not product.category.is_active
                ):

                    raise ValidationError({
                        "detail": (
                            f"{product.name} is unavailable."
                        )
                    })

                # Validate available stock
                if cart_item.quantity > variant.stock - get_reserved_quantity(variant.pk):

                    raise ValidationError({
                        "detail": (
                            f"Insufficient stock for "
                            f"{product.name} - "
                            f"{variant.colour}."
                        )
                    })

                # Calculate selling price
                unit_price = variant.selling_price

                total_price = (
                    unit_price * cart_item.quantity
                )

                subtotal += total_price

                order_items_data.append({
                    "variant": variant,

                    "product_name": product.name,

                    "variant_details": variant.colour,

                    "quantity": cart_item.quantity,

                    "unit_price": unit_price,

                    "total_price": total_price,
                })

            # ==================================
            # CALCULATE FINAL AMOUNT
            # ==================================

            shipping_charge = calculate_shipping_charge(subtotal)

            tax_amount = Decimal("0.00")

            coupon_discount = Decimal("0.00")

            final_amount = (
                subtotal
                + shipping_charge
                + tax_amount
                - coupon_discount
            )

            if final_amount > Decimal("99999999.99"):

                raise ValidationError({
                    "detail": (
                        "Order amount exceeds the limit."
                    )
                })

            # ==================================
            # CREATE ORDER
            # ==================================

            order = Order.objects.create(
                user=user,

                total_amount=subtotal,

                coupon_discount=coupon_discount,

                shipping_charge=shipping_charge,

                tax_amount=tax_amount,

                final_amount=final_amount,

                order_status="confirmed",

                stock_deducted=False,

                idempotency_key=idempotency_key,
                is_direct_purchase=bool(direct_purchase),
            )

            if coupon_code:
                from promotions.services import reserve_coupon_for_order
                _, coupon_discount = reserve_coupon_for_order(
                    order, coupon_code, subtotal, consume=True
                )
                final_amount = subtotal + shipping_charge + tax_amount - coupon_discount
                order.final_amount = final_amount
                order.save(update_fields=["final_amount", "updated_at"])

            if wallet_amount > order.final_amount:
                raise ValidationError({"wallet_amount": "Wallet payment cannot exceed the order total."})
            if payment_method == "Wallet" and wallet_amount != order.final_amount:
                raise ValidationError({"wallet_amount": "Use wallet checkout only when the wallet covers the complete amount."})

            # ==================================
            # SAVE SHIPPING ADDRESS SNAPSHOT
            # ==================================

            ShippingAddress.objects.create(
                order=order,

                full_name=address.full_name,

                mobile=address.mobile,

                street_address=address.street_address,

                city=address.city,

                state=address.state,

                postal_code=address.postal_code,
            )

            # ==================================
            # CREATE ORDER ITEMS & REDUCE STOCK
            # ==================================

            for item_data in order_items_data:

                variant = item_data["variant"]

                OrderItem.objects.create(
                    order=order,
                    **item_data
                )

                # Reduce available stock
                adjust_stock(
                    variant_id=variant.pk, change=-item_data["quantity"],
                    reference=f"order:{order.pk}:deduction:variant:{variant.pk}",
                    kind="deduction",
                    reason="Stock deducted when COD order was placed.",
                    order=order,
                )

            # ==================================
            # RECORD STOCK DEDUCTION
            # ==================================

            order.stock_deducted = True

            order.save(
                update_fields=[
                    "stock_deducted",
                    "updated_at"
                ]
            )

            # ==================================
            # CREATE COD PAYMENT RECORD
            # ==================================

            if wallet_amount:
                from wallet.services import debit_wallet
                debit_wallet(user, wallet_amount, purpose="order_payment",
                    operation_reference=f"order:{order.pk}:wallet-payment",
                    description=f"Wallet payment for {order.order_number}.", order=order)
                Payment.objects.create(order=order, payment_method="Wallet", payment_status="paid", amount=wallet_amount,
                    transaction_id=f"wallet:{order.pk}", paid_at=timezone.now())
            external_amount = final_amount - wallet_amount
            if external_amount > 0:
                Payment.objects.create(order=order, payment_method="COD", payment_status="pending", amount=external_amount)

            # ==================================
            # CREATE ORDER TRACKING HISTORY
            # ==================================

            OrderTracking.objects.create(
                order=order,

                status="confirmed",

                description=(
                    "Order placed successfully "
                    "using wallet and Cash on Delivery." if wallet_amount else "using Cash on Delivery."
                ),
            )

            # ==================================
            # CLEAR PURCHASED CART ITEMS
            # ==================================

            if cart is not None:
                CartItem.objects.filter(
                    cart=cart,
                    id__in=[item.id for item in cart_items]
                ).delete()

            return order, True

    except IntegrityError:

        # Handle concurrent duplicate requests
        existing_order = Order.objects.filter(
            user=user,
            idempotency_key=idempotency_key
        ).first()

        if existing_order:

            return existing_order, False

        raise

# ==========================================
# 3. CANCEL CUSTOMER ORDER
# ==========================================

def cancel_customer_order(user, order_id, reason=""):
    # Local imports avoid circular imports between the apps.
    from payments.services import (
        cancel_online_payment,
        process_online_refund,
    )

    refund_payment_id = None
    cancelled_now = False
    reason = reason.strip() or "Cancelled by customer."

    with transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)

        order = Order.objects.select_for_update().filter(
            pk=order_id,
            user=user,
        ).first()

        if not order:
            from rest_framework.exceptions import NotFound
            raise NotFound("Order not found.")

        if order.order_status not in (
            "pending", "confirmed", "cancelled"
        ):
            raise ValidationError({
                "detail": "This order cannot be cancelled."
            })

        payments = list(
            Payment.objects.select_for_update()
            .filter(order=order).order_by("id")
        )

        if not payments or sum((payment.amount for payment in payments), Decimal("0.00")) != order.final_amount:
            raise ValidationError({
                "detail": "Payment reconciliation required."
            })

        # Repeated cancellation must never restore stock again.
        if order.order_status == "cancelled":
            if order.stock_deducted:
                raise ValidationError({
                    "detail": "Cancelled order requires stock reconciliation."
                })
            refund_payment_id = next((payment.id for payment in payments if payment.payment_status == "refund_pending" and payment.payment_method == "Online"), None)

        elif (
            order.order_status == "pending"
            and any(payment.payment_method == "Online" and payment.payment_status in ("pending", "failed") for payment in payments)
        ):
            # Reuse gateway checks; do not assume an unpaid payment.
            if not order.idempotency_key:
                raise ValidationError({
                    "detail": "Payment reconciliation required."
                })

            cancel_online_payment(user, order.idempotency_key, intent="cancel_order")
            order.refresh_from_db()
            order.cancellation_reason = reason
            order.save(update_fields=["cancellation_reason", "updated_at"])

            # Replace the payment-method-switch wording for this action.
            tracking = order.tracking_history.filter(
                status="cancelled"
            ).first()
            if tracking:
                tracking.description = "Order cancelled by customer."
                tracking.save(update_fields=["description"])
            cancelled_now = True

        else:
            # Reject unexpected payment states rather than guessing.
            if any(payment.payment_method not in ("COD", "Online", "Wallet") for payment in payments):
                raise ValidationError({
                    "detail": "Unsupported payment method."
                })
            for payment in payments:
                if payment.payment_method == "COD" and payment.payment_status != "pending":
                    raise ValidationError({"detail": "COD payment requires verified cash collection or reconciliation."})
                if payment.payment_method == "Online" and payment.payment_status == "paid":
                    if not payment.razorpay_payment_id:
                        raise ValidationError({"detail": "Online payment requires reconciliation."})
                    refund_payment_id = payment.id
                elif payment.payment_method == "Online" and payment.payment_status not in ("pending", "failed"):
                    raise ValidationError({"detail": "Online payment requires reconciliation."})
                if payment.payment_method == "Wallet" and payment.payment_status not in ("paid", "pending"):
                    raise ValidationError({"detail": "Wallet payment requires reconciliation."})

            paid = [p for p in payments if p.payment_status == "paid"]
            if paid:
                from payments.services import get_verified_order_payment_totals
                verified, capacity, _ = get_verified_order_payment_totals(order, paid)
                paid_amount = sum((p.amount for p in paid), Decimal("0.00"))
                if verified != paid_amount or capacity < paid_amount:
                    raise ValidationError({"detail": "Paid tender or refund history requires reconciliation."})

            # Restore previously deducted stock exactly once.
            if order.stock_deducted:
                quantities = {}
                for item in OrderItem.objects.filter(order=order):
                    quantities[item.variant_id] = (
                        quantities.get(item.variant_id, 0) + item.quantity
                    )

                variants = list(
                    ProductVariant.objects.select_for_update()
                    .filter(id__in=quantities).order_by("id")
                )

                if not quantities or len(variants) != len(quantities):
                    raise ValidationError({
                        "detail": "Order stock reconciliation required."
                    })

                for variant in variants:
                    adjust_stock(
                        variant_id=variant.pk, change=quantities[variant.pk],
                        reference=f"order:{order.pk}:cancellation-restoration:variant:{variant.pk}",
                        kind="restoration",
                        reason="Stock restored after order cancellation.",
                        order=order,
                    )

                order.stock_deducted = False

            order.order_status = "cancelled"
            order.cancellation_reason = reason
            order.save(update_fields=[
                "order_status", "cancellation_reason",
                "stock_deducted", "updated_at",
            ])

            from wallet.services import credit_wallet
            for payment in payments:
                if payment.payment_method == "COD":
                    payment.payment_status = "cancelled"
                elif payment.payment_method == "Online":
                    if payment.payment_status == "paid":
                        payment.payment_status = "refund_pending"
                    else:
                        payment.payment_status = "cancelled"
                elif payment.payment_method == "Wallet":
                    if payment.payment_status == "paid":
                        credit_wallet(user, payment.amount, purpose="cancellation_refund",
                            operation_reference=f"order:{order.pk}:wallet-cancellation-refund:{payment.pk}",
                            description=f"Wallet payment restored after cancellation of {order.order_number}.", order=order)
                        payment.payment_status = "refunded"
                    else:
                        payment.payment_status = "cancelled"
                payment.save(update_fields=["payment_status", "updated_at"])

            if not refund_payment_id:
                from promotions.services import release_order_coupon
                release_order_coupon(order)

            OrderTracking.objects.create(
                order=order,
                status="cancelled",
                description=(
                    "Order cancelled by customer. Refund required."
                    if refund_payment_id else "Order cancelled by customer."
                ),
            )
            cancelled_now = True

    # Attempt refund after the cancellation transaction commits.
    # If the gateway is unavailable, keep the saved refund_pending state.
    if refund_payment_id is not None:
        try:
            process_online_refund(payment_id=refund_payment_id)
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "Order cancellation refund requires reconciliation: %s",
                refund_payment_id,
            )

    order.refresh_from_db()
    return order, cancelled_now



# ==========================================
# 5. REQUEST RETURN & REFUND (ITEM LEVEL)
# ==========================================

def request_order_refund(user, order_id, validated_data):
    """Create a pending return from ReturnRefundInputSerializer.validated_data."""
    from .models import ReturnItem, ReturnImage, ReturnTracking

    return_type = validated_data.get("return_type", "refund")
    if return_type not in ("refund", "exchange"):
        raise ValidationError({"return_type": "Invalid return type."})
    saved_files = []

    try:
        with transaction.atomic():

            # Follow existing lock order: customer, order, payment.
            User.objects.select_for_update().get(pk=user.pk)

            order = Order.objects.select_for_update().filter(
                pk=order_id,
                user=user,
            ).first()

            if not order:
                raise NotFound("Order not found.")

            if order.order_status != "delivered":
                raise ValidationError({
                    "detail": "Only delivered orders can be returned."
                })

            if ReturnRequest.objects.filter(order=order).exists():
                raise ValidationError({
                    "detail": "A return request already exists for this order."
                })

            from .return_policy import get_return_window
            if not get_return_window(order).allows_submission:
                raise ValidationError({"detail": "The standard return period has ended or confirmed delivery time is unavailable. Contact support for an approved exception."})

            payments = list(
                Payment.objects.select_for_update()
                .filter(order=order)
                .order_by("id")
            )

            if not payments:
                raise ValidationError({
                    "detail": "Payment reconciliation required."
                })
            from payments.services import get_verified_order_payment_totals
            verified_paid_total, remaining_refundable_capacity, payment_methods = get_verified_order_payment_totals(order, payments)
            if verified_paid_total != order.final_amount:
                raise ValidationError({"detail": "Payment reconciliation required."})
            supported_tenders = (
                {"Online"}, {"COD"}, {"Wallet"}, {"Online", "Wallet"}, {"COD", "Wallet"},
            )
            if payment_methods not in supported_tenders:
                raise ValidationError({"detail": "Unsupported payment method."})
            refund_method = validated_data.get("refund_method")
            if return_type == "refund" and "Online" in payment_methods and refund_method not in ("original_payment", "wallet"):
                raise ValidationError({"refund_method": "Choose the original payment source or ZIVARA Wallet."})
            if (return_type == "refund" and "Online" in payment_methods and refund_method == "wallet"
                    and not settings.ONLINE_WALLET_RETURN_REFUNDS_ENABLED):
                raise ValidationError({"refund_method": "Wallet refunds for online payments are not enabled for this payment provider."})
            if return_type == "refund" and "Online" not in payment_methods:
                if refund_method != "wallet":
                    raise ValidationError({"refund_method": "Wallet funded returns must be credited to the wallet."})
            if return_type == "refund" and refund_method == "wallet" and not validated_data.get("wallet_refund_agreement"):
                raise ValidationError({"wallet_refund_agreement": "Explicitly agree to receive this refund as ZIVARA Wallet balance for future purchases."})

            order_items = list(
                OrderItem.objects.select_for_update()
                .filter(order=order)
                .order_by("id")
            )

            item_map = {item.id: item for item in order_items}
            selected = {}

            for entry in validated_data["items"]:
                item_id = entry["order_item_id"]
                quantity = entry["quantity"]
                item = item_map.get(item_id)

                if item is None:
                    raise ValidationError({
                        "items": "A selected item does not belong to this order."
                    })

                if item_id in selected:
                    raise ValidationError({
                        "items": "Duplicate order items are not allowed."
                    })

                if quantity < 1 or quantity > item.quantity:
                    raise ValidationError({
                        "items": (
                            f"Invalid return quantity for {item.product_name}."
                        )
                    })

                selected[item_id] = quantity

            if not selected:
                raise ValidationError({
                    "items": "Select at least one item."
                })

            replacements = {}
            if return_type == "exchange":
                requested = {entry["order_item_id"]: entry.get("replacement_variant_id")
                             for entry in validated_data["items"]}
                variants = {v.pk: v for v in ProductVariant.objects
                    .select_for_update(of=("self",))
                    .select_related("product__category")
                    .filter(pk__in=[v for v in requested.values() if v is not None])
                    .order_by("pk")}
                required_stock = {}
                for item_id, quantity in selected.items():
                    item = item_map[item_id]
                    variant = variants.get(requested[item_id])
                    if (variant is None or variant.product_id != item.variant.product_id
                        or not variant.is_active or not variant.product.is_active
                        or variant.product.is_deleted or not variant.product.category.is_active
                        or variant.selling_price != item.unit_price):
                        raise ValidationError({"items": "Choose an active, equal-price replacement of the same product."})
                    required_stock[variant.pk] = required_stock.get(variant.pk, 0) + quantity
                    replacements[item_id] = variant
                for variant_id, quantity in required_stock.items():
                    if variants[variant_id].stock - get_reserved_quantity(variant_id) < quantity:
                        raise ValidationError({"items": "Insufficient replacement stock."})

            # Use stored order prices, not current product prices.
            subtotal = sum(
                (item.total_price for item in order_items),
                Decimal("0.00"),
            )

            # Policy for this implementation: refund the merchandise,
            # proportional discount and tax; exclude shipping charges.
            refundable_pool = (
                order.total_amount - order.coupon_discount + order.tax_amount
            )

            if (
                subtotal <= 0
                or subtotal != order.total_amount
                or order.coupon_discount < 0
                or order.coupon_discount > subtotal
                or order.tax_amount < 0
                or order.shipping_charge < 0
                or refundable_pool < 0
                or refundable_pool + order.shipping_charge != order.final_amount
                or any(
                    item.quantity < 1
                    or item.unit_price < 0
                    or item.total_price != item.unit_price * item.quantity
                    for item in order_items
                )
            ):
                raise ValidationError({
                    "detail": "Order amount reconciliation required."
                })

            # Allocate integer paise across ALL order items in ID order.
            # Cumulative allocation avoids rounding the total above the pool.
            subtotal_paise = int(subtotal * 100)
            pool_paise = int(refundable_pool * 100)
            cumulative_paise = 0
            previous_allocation = 0
            return_items = []
            total_refund = Decimal("0.00")

            for item in order_items:
                cumulative_paise += int(item.total_price * 100)

                allocated = (
                    pool_paise * cumulative_paise // subtotal_paise
                )
                item_paise = allocated - previous_allocation
                previous_allocation = allocated

                if item.id not in selected:
                    continue

                quantity = selected[item.id]
                refund_paise = item_paise * quantity // item.quantity
                refund_amount = Decimal(refund_paise) / Decimal("100")

                if return_type == "exchange":
                    refund_amount = Decimal("0.00")
                total_refund += refund_amount

                return_items.append({
                    "order_item": item,
                    "quantity": quantity,
                    "refund_amount": refund_amount,
                    "replacement_variant": replacements.get(item.id),
                    "replacement_colour": replacements[item.id].colour if item.id in replacements else "",
                })

            if return_type == "refund" and total_refund > remaining_refundable_capacity:
                raise ValidationError({
                    "detail": "The selected products exceed the remaining amount verified as paid through the original payment sources."
                })

            return_request = ReturnRequest.objects.create(
                order=order,
                reason=validated_data["reason"],
                product_condition=validated_data["product_condition"],
                return_type=return_type,
                refund_method=validated_data.get("refund_method") if return_type == "refund" else None,
                refund_amount=total_refund if return_type == "refund" else None,
                refund_status="not_initiated" if return_type == "refund" else "not_applicable",
                declaration_accepted=validated_data["declaration_accepted"],
                wallet_refund_agreement=validated_data.get("wallet_refund_agreement", False),
                status="pending",
            )

            ReturnTracking.objects.create(
                return_request=return_request, status="submitted",
                description="Exchange request submitted." if return_type == "exchange" else "Return request submitted.",
            )

            ReturnItem.objects.bulk_create([
                ReturnItem(return_request=return_request, **entry)
                for entry in return_items
            ])

            for uploaded_image in validated_data.get("images", []):
                evidence = ReturnImage(return_request=return_request)
                evidence.image.save(
                    uploaded_image.name,
                    uploaded_image,
                    save=False,
                )
                saved_files.append(
                    (evidence.image.storage, evidence.image.name)
                )
                evidence.save()

            from referrals.eligibility import schedule_referral_evaluation
            schedule_referral_evaluation(order.user_id)

        return return_request

    except Exception:
        # File storage is not automatically rolled back with the database.
        # Best-effort cleanup for files saved by this service on failure.
        import logging

        for storage, name in saved_files:
            try:
                storage.delete(name)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Return evidence cleanup failed."
                )

        raise
