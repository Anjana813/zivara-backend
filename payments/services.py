import logging
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

import razorpay

from django.conf import settings
from django.db import transaction, IntegrityError
from django.db.models import Sum

from rest_framework.exceptions import (
    ValidationError,
    APIException,
)

from accounts.models import Address, User
from cart.models import Cart, CartItem
from products.models import ProductVariant
from products.inventory import adjust_stock, get_reserved_quantity

from orders.models import (
    Order,
    OrderItem,
    ShippingAddress,
    OrderTracking,
)
from orders.services import calculate_shipping_charge

from .models import Payment, GatewayPaymentAttempt, RefundAttempt, ReturnRefundBatch, ReturnRefundPortion
from .verification import matches_gateway_capture, verified_payment_queryset

from django.utils import timezone


logger = logging.getLogger(__name__)


class DuplicateCapturedPayment(ValidationError):
    pass


def get_verified_order_payment_totals(order, payments):
    """Return originally verified tender and its remaining refundable capacity.

    Pending/failed/cancelled payments and wallet reservations are excluded.
    COD must have an audited collection record; wallet tender must have a
    committed order-payment debit; online tender must have a captured attempt.
    No gateway calls are made here. Legacy captures require independent
    reconciliation and are not implicitly trusted.
    """
    from wallet.models import WalletTransaction

    payment_ids = {p.pk for p in payments if p.pk}
    verified = list(verified_payment_queryset().filter(order=order, pk__in=payment_ids))
    verified_methods = {p.payment_method for p in verified}
    remaining_online = Decimal("0.00")
    remaining_non_online = Decimal("0.00")
    for payment in verified:
        if payment.payment_method == "Online":
            committed = payment.refund_attempts.filter(
                status__in=("successful", "processing", "uncertain")
            ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            capacity = (Decimal("0.00") if payment.payment_status in ("refunded", "refund_pending")
                        else max(Decimal("0.00"), payment.amount - committed))
            remaining_online += capacity
        elif payment.payment_method == "Wallet":
            capacity = Decimal("0.00") if payment.payment_status == "refunded" else payment.amount
            remaining_non_online += capacity
        elif payment.payment_method == "COD":
            capacity = Decimal("0.00") if payment.payment_status == "refunded" else payment.amount
            remaining_non_online += capacity
        else:
            continue

    # Merchant wallet credits are a refund destination, not an original tender.
    # Subtract them from combined verified capacity so an online payment that
    # was refunded to Wallet cannot later be refunded again through Razorpay.
    # Source-specific Wallet + Online refunds remain separately constrained by
    # their batch portions and successful gateway attempts.
    wallet_credits = WalletTransaction.objects.filter(
        order=order, transaction_type="credit",
        purpose__in=("return_refund", "cancellation_refund", "payment_reversal"),
    ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    if WalletTransaction.objects.filter(
        order=order, transaction_type="credit",
        purpose__in=("return_refund", "cancellation_refund", "payment_reversal"),
    ).exclude(wallet__user_id=order.user_id).exists():
        # A mismatched refund ledger must be reconciled before any further refund.
        return sum((p.amount for p in verified), Decimal("0.00")), Decimal("0.00"), verified_methods
    remaining_capacity = max(Decimal("0.00"), remaining_online + remaining_non_online - wallet_credits)
    return (
        sum((p.amount for p in verified), Decimal("0.00")),
        remaining_capacity,
        verified_methods,
    )


def _release_wallet_for_order(order):
    reservation = getattr(order, "wallet_reservation", None)
    if reservation and reservation.status == "reserved":
        from wallet.services import release_wallet_reservation
        release_wallet_reservation(reservation.pk)
        Payment.objects.filter(order=order, payment_method="Wallet", payment_status="pending").update(payment_status="cancelled")


def _capture_wallet_for_order(order):
    reservation = getattr(order, "wallet_reservation", None)
    if not reservation:
        return
    from wallet.services import capture_wallet_reservation
    capture_wallet_reservation(reservation.pk)
    Payment.objects.filter(order=order, payment_method="Wallet", payment_status="pending").update(
        payment_status="paid", paid_at=timezone.now())


# ==========================================
# 1. INITIALIZE RAZORPAY CLIENT
# ==========================================

def get_razorpay_client():

    if (
        not settings.RAZORPAY_KEY_ID
        or not settings.RAZORPAY_KEY_SECRET
    ):

        raise APIException(
            "Payment gateway is not configured."
        )

    return razorpay.Client(
        auth=(
            settings.RAZORPAY_KEY_ID,
            settings.RAZORPAY_KEY_SECRET,
        )
    )


# ==========================================
# 2. CONVERT RUPEES TO PAISE
# ==========================================

def convert_to_paise(amount):

    return int(
        Decimal(str(amount)) * Decimal("100")
    )


def _ensure_gateway_order_retryable(client, gateway_order):
    """An attempted order is reusable only when every attempt has failed."""
    if gateway_order.get("status") == "paid" or gateway_order.get("amount_paid", 0):
        raise ValidationError({"detail": "Payment was received. Payment verification is required."})
    if gateway_order.get("status") not in ("created", "attempted"):
        raise ValidationError({"detail": "Gateway status is uncertain. Please retry verification later."})
    if gateway_order.get("status") == "created" and not gateway_order.get("attempts", 0):
        return
    try:
        result = client.order.payments(gateway_order["id"], {"count": 100})
        attempts = result.get("items")
    except Exception as exc:
        raise APIException("Unable to reconcile payment attempts. Please try again later.") from exc
    if (not isinstance(attempts, list) or not attempts or gateway_order.get("attempts", 0) > len(attempts)
            or any(a.get("order_id") != gateway_order["id"] or a.get("status") != "failed" for a in attempts)):
        raise ValidationError({"detail": "A payment may still be processing. Please check your orders before retrying."})


def get_order_retry_amount(order, payments):
    """Return the outstanding online amount for a locally eligible order."""
    if order.order_status != "pending" or order.stock_deducted or not order.idempotency_key:
        return None
    online = [p for p in payments if p.payment_method == "Online"]
    wallet = [p for p in payments if p.payment_method == "Wallet"]
    if len(online) != 1 or len(wallet) > 1 or len(online) + len(wallet) != len(payments):
        return None
    if online[0].payment_status not in ("pending", "failed") or online[0].paid_at or online[0].razorpay_payment_id or online[0].amount <= 0:
        return None
    reservation = getattr(order, "wallet_reservation", None)
    if wallet:
        if (not reservation or reservation.status not in ("reserved", "released")
                or wallet[0].payment_status not in ("pending", "cancelled")
                or wallet[0].paid_at or wallet[0].amount != reservation.amount
                or reservation.wallet.user_id != order.user_id):
            return None
    elif reservation:
        return None
    if sum((p.amount for p in payments), Decimal("0.00")) != order.final_amount:
        return None
    return online[0].amount


@transaction.atomic
def record_failed_online_attempt(entity):
    """Record an authenticated failed event without overwriting a settled payment."""
    gateway_order_id = entity.get("order_id")
    if not gateway_order_id or not entity.get("id") or entity.get("status") != "failed":
        return False
    payment = Payment.objects.filter(razorpay_order_id=gateway_order_id, payment_method="Online").first()
    if not payment:
        return False
    Order.objects.select_for_update().get(pk=payment.order_id)
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    if entity.get("amount") != convert_to_paise(payment.amount) or entity.get("currency") != "INR":
        return False
    attempt, created = GatewayPaymentAttempt.objects.get_or_create(
        gateway_payment_id=entity["id"], defaults={"payment": payment, "amount": payment.amount, "status": "failed"})
    if attempt.payment_id != payment.pk:
        return False
    if attempt.status != "failed":
        return True
    if payment.payment_status == "pending" and not payment.paid_at and not payment.razorpay_payment_id:
        payment.payment_status = "failed"
        payment.save(update_fields=["payment_status", "updated_at"])
    return True


@transaction.atomic
def record_verified_gateway_capture(payment_id, gateway_payment_id, *, gateway_response, source="checkout"):
    """Persist verified captures, including unexpected second captures for review."""
    payment = Payment.objects.select_for_update().get(pk=payment_id)
    if source not in ("checkout", "reconciliation"):
        raise ValidationError({"detail": "Invalid verification source."})
    if source == "reconciliation":
        from .verification import SETTLED_PAYMENT_STATES
        if (not payment.paid_at or not payment.razorpay_payment_id
                or payment.payment_status not in SETTLED_PAYMENT_STATES):
            raise ValidationError({"detail": "Only previously settled payments can be reconciled."})
    if (payment.payment_method != "Online" or
            (source == "reconciliation" and payment.razorpay_payment_id != gateway_payment_id) or
            not matches_gateway_capture(payment_id=gateway_payment_id, gateway_order_id=payment.razorpay_order_id,
                                        amount=payment.amount, response=gateway_response,
                                        allow_refunded=source == "reconciliation")):
        raise ValidationError({"detail": "Gateway capture evidence does not match the payment."})
    duplicate = bool(
        (payment.razorpay_payment_id and payment.razorpay_payment_id != gateway_payment_id)
        or GatewayPaymentAttempt.objects.filter(payment=payment, status="captured")
            .exclude(gateway_payment_id=gateway_payment_id).exists()
    )
    if duplicate and source == "reconciliation":
        return False
    attempt, _ = GatewayPaymentAttempt.objects.get_or_create(
        gateway_payment_id=gateway_payment_id,
        defaults={"payment": payment, "amount": payment.amount, "status": "duplicate" if duplicate else "captured"},
    )
    if (attempt.payment_id != payment.pk or attempt.status == "duplicate"
            or attempt.amount != payment.amount
            or (attempt.verified_order_id and attempt.verified_order_id != payment.razorpay_order_id)
            or (attempt.verified_at and (attempt.verified_currency != "INR"
                or attempt.verification_source not in ("checkout", "reconciliation")))):
        return False
    attempt.status = "duplicate" if duplicate else "captured"
    if not duplicate and not attempt.verified_at:
        attempt.verified_order_id = payment.razorpay_order_id
        attempt.verified_currency = gateway_response["currency"]
        attempt.verified_at = timezone.now()
        attempt.verification_source = source
    attempt.save(update_fields=["status", "verified_order_id", "verified_currency", "verified_at",
                                "verification_source", "updated_at"])
    if duplicate:
        logger.error("Duplicate captured payment requires reconciliation for payment %s", payment.pk)
    return not duplicate


# ==========================================
# 3. CREATE PENDING ONLINE ORDER
# ==========================================

def create_pending_online_order(
    user,
    address_id,
    idempotency_key,
    coupon_code=None,
    wallet_amount=Decimal("0.00"),
    direct_purchase=None,
):

    try:
        wallet_amount = Decimal(str(wallet_amount)).quantize(Decimal("0.01"))
    except Exception:
        raise ValidationError({"wallet_amount": "Enter a valid wallet amount."})
    if wallet_amount < 0:
        raise ValidationError({"wallet_amount": "Wallet amount cannot be negative."})

    try:

        with transaction.atomic():

            # Lock customer
            User.objects.select_for_update().get(
                pk=user.pk
            )

            # Prevent duplicate order creation
            existing_order = Order.objects.filter(
                idempotency_key=idempotency_key
            ).first()

            if existing_order:

                if existing_order.user_id != user.id:

                    raise ValidationError({
                        "detail": "Invalid order request."
                    })

                if existing_order.is_direct_purchase != bool(direct_purchase):
                    raise ValidationError({"direct_purchase": "This payment attempt cannot be reused for a different checkout type."})

                if direct_purchase:
                    from orders.services import _idempotent_order_matches_direct_purchase
                    if not _idempotent_order_matches_direct_purchase(existing_order, direct_purchase):
                        raise ValidationError({"direct_purchase": "This payment attempt is already tied to different products."})

                if (coupon_code or "").strip().upper() != existing_order.coupon_code_snapshot:
                    raise ValidationError({"coupon_code": "This payment attempt is already tied to a different coupon selection."})

                payment = existing_order.payments.filter(
                    payment_method="Online"
                ).first()

                if not payment:

                    raise ValidationError({
                        "detail": "Invalid payment method."
                    })

                existing_reservation = getattr(existing_order, "wallet_reservation", None)
                if (existing_reservation.amount if existing_reservation else Decimal("0.00")) != wallet_amount:
                    raise ValidationError({"wallet_amount": "This payment attempt is already tied to a different wallet selection."})

                return existing_order, payment

            # ==================================
            # VALIDATE DELIVERY ADDRESS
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
                    "address_id": "Invalid delivery address."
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

            from orders.services import _checkout_lines
            cart_items, cart = _checkout_lines(user, direct_purchase, lock=True)

            if not cart_items:

                raise ValidationError({
                    "detail": "Your cart is empty."
                })

            # ==================================
            # LOCK PRODUCT VARIANTS
            # ==================================

            variant_ids = [
                item.variant_id
                for item in cart_items
            ]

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
            # VALIDATE PRODUCT AND STOCK
            # ==================================

            for cart_item in cart_items:

                variant = variant_map.get(
                    cart_item.variant_id
                )

                if not variant:

                    raise ValidationError({
                        "detail": "Product is unavailable."
                    })

                product = variant.product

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

                if cart_item.quantity > variant.stock - get_reserved_quantity(variant.pk):

                    raise ValidationError({
                        "detail": (
                            f"Insufficient stock for "
                            f"{product.name} - "
                            f"{variant.colour}."
                        )
                    })

                # Use actual backend selling price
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

            if final_amount < Decimal("1.00"):

                raise ValidationError({
                    "detail": "Invalid payment amount."
                })

            if final_amount > Decimal("99999999.99"):

                raise ValidationError({
                    "detail": "Order amount exceeds the limit."
                })

            # ==================================
            # CREATE PENDING ORDER
            # ==================================

            order = Order.objects.create(
                user=user,

                total_amount=subtotal,

                coupon_discount=coupon_discount,

                shipping_charge=shipping_charge,

                tax_amount=tax_amount,

                final_amount=final_amount,

                order_status="pending",

                stock_deducted=False,

                idempotency_key=idempotency_key,
                is_direct_purchase=bool(direct_purchase),
            )

            if coupon_code:
                from promotions.services import reserve_coupon_for_order
                _, coupon_discount = reserve_coupon_for_order(
                    order, coupon_code, subtotal, consume=False
                )
                final_amount = subtotal + shipping_charge + tax_amount - coupon_discount
                if final_amount < Decimal("1.00"):
                    raise ValidationError({"detail": "Invalid payment amount."})
                order.final_amount = final_amount
                order.save(update_fields=["final_amount", "updated_at"])

            if wallet_amount > order.final_amount or (wallet_amount and order.final_amount - wallet_amount < Decimal("1.00")):
                raise ValidationError({"wallet_amount": "Wallet use must leave at least ₹1 for Razorpay, or cover the full total using wallet checkout."})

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
            # SAVE ORDER ITEMS
            # ==================================

            for item_data in order_items_data:

                OrderItem.objects.create(
                    order=order,
                    **item_data
                )

            # ==================================
            # CREATE PENDING PAYMENT
            # ==================================

            payment = Payment.objects.create(
                order=order,

                payment_method="Online",

                payment_status="pending",

                amount=final_amount - wallet_amount,
            )
            if wallet_amount:
                from wallet.services import reserve_wallet_balance
                from datetime import timedelta
                reservation = reserve_wallet_balance(user, wallet_amount, order=order,
                    operation_reference=f"order:{order.pk}:wallet-reservation",
                    expires_at=timezone.now() + timedelta(minutes=30))
                Payment.objects.create(order=order, payment_method="Wallet", payment_status="pending",
                    amount=wallet_amount, transaction_id=f"wallet-reservation:{reservation.pk}")

            # ==================================
            # CREATE ORDER TRACKING
            # ==================================

            OrderTracking.objects.create(
                order=order,

                status="pending",

                description=(
                    "Order created. "
                    "Waiting for online payment."
                ),
            )

            return order, payment

    except IntegrityError:

        existing_order = Order.objects.filter(
            user=user,

            idempotency_key=idempotency_key,
        ).first()

        if existing_order:

            payment = existing_order.payments.filter(
                payment_method="Online"
            ).first()

            if payment:

                return existing_order, payment

        raise


# ==========================================
# 4. CREATE RAZORPAY ORDER
# ==========================================

def create_razorpay_order(
    user,
    address_id,
    idempotency_key,
    coupon_code=None,
    wallet_amount=Decimal("0.00"),
    direct_purchase=None,
):

    # Create or retrieve pending ZIVARA order
    order, payment = create_pending_online_order(
        user=user,

        address_id=address_id,

        idempotency_key=idempotency_key,

        coupon_code=coupon_code,
        wallet_amount=wallet_amount,
        direct_purchase=direct_purchase,
    )

    # Initialize Razorpay client
    client = get_razorpay_client()

    with transaction.atomic():

        # Lock order and payment to avoid
        # concurrent gateway order creation

        order = Order.objects.select_for_update().get(
            pk=order.pk
        )

        payment = Payment.objects.select_for_update().get(
            pk=payment.pk
        )

        # Validate order status
        if order.order_status != "pending":

            raise ValidationError({
                "detail": (
                    "This order is no longer "
                    "available for payment."
                )
            })

        # Validate payment status
        if payment.payment_status not in (
            "pending",
            "failed"
        ):

            raise ValidationError({
                "detail": (
                    "This payment cannot be retried."
                )
            })

        # Convert amount into paise
        amount_in_paise = convert_to_paise(
            payment.amount
        )

        # Unique gateway receipt
        receipt = f"zivara_{order.id}"

        # ==================================
        # REUSE EXISTING RAZORPAY ORDER
        # ==================================

        if payment.razorpay_order_id:

            try:

                gateway_order = client.order.fetch(
                    payment.razorpay_order_id
                )

            except Exception:

                logger.exception(
                    "Unable to fetch Razorpay order."
                )

                raise APIException(
                    "Unable to check payment status. "
                    "Please retry."
                )

        else:

            # ==============================
            # RECOVER EXISTING GATEWAY ORDER
            # ==============================

            try:

                existing_gateway_orders = client.order.all({
                    "receipt": receipt,
                    "count": 10,
                })

                matching_orders = [
                    item
                    for item in existing_gateway_orders.get(
                        "items", []
                    )
                    if item.get("receipt") == receipt
                ]

                if len(matching_orders) > 1:

                    raise APIException(
                        "Payment reconciliation required."
                    )

                if matching_orders:

                    gateway_order = matching_orders[0]

                else:

                    # ======================
                    # CREATE RAZORPAY ORDER
                    # ======================

                    gateway_order = client.order.create(
                        data={
                            "amount": amount_in_paise,

                            "currency": "INR",

                            "receipt": receipt,

                            "partial_payment": False,

                            "notes": {
                                "zivara_order_id": str(
                                    order.id
                                ),

                                "order_number": (
                                    order.order_number
                                ),
                            },
                        }
                    )

            except APIException:

                raise

            except Exception:

                logger.exception(
                    "Razorpay order creation failed."
                )

                raise APIException(
                    "Unable to initialize online payment. "
                    "Please retry the same order."
                )

        # ==================================
        # VALIDATE RAZORPAY RESPONSE
        # ==================================

        if (
            not gateway_order.get("id")
            or (payment.razorpay_order_id and gateway_order.get("id") != payment.razorpay_order_id)
            or gateway_order.get("amount") != amount_in_paise
            or gateway_order.get("currency") != "INR"
            or gateway_order.get("receipt") != receipt
        ):

            raise APIException(
                "Invalid payment gateway response."
            )

        # Save Razorpay order ID
        payment.razorpay_order_id = gateway_order["id"]

        payment.save(
            update_fields=[
                "razorpay_order_id",
                "updated_at",
            ]
        )

    _ensure_gateway_order_retryable(client, gateway_order)

    # Do not reopen checkout for an already paid
    # gateway order. It needs payment verification.

    if gateway_order.get("status") == "paid":

        raise ValidationError({
            "detail": (
                "Payment has already been received. "
                "Payment verification is required."
            )
        })

    if gateway_order.get("status") not in (
        "created",
        "attempted",
    ):

        raise ValidationError({
            "detail": "Payment is not available."
        })

    # ==================================
    # RETURN PAYMENT DETAILS
    # ==================================

    return {
        "order_id": order.id,

        "order_number": order.order_number,

        "payment_id": payment.id,

        "razorpay_order_id": payment.razorpay_order_id,

        "razorpay_key_id": settings.RAZORPAY_KEY_ID,

        "amount": amount_in_paise,

        "currency": "INR",

        "final_amount": str(order.final_amount),

        "customer": {
            "name": user.full_name,

            "email": user.email,

            "contact": user.phone or "",
        },
    }


@transaction.atomic
def retry_online_payment(user, order_id, *, retry_token):
    """Prepare the same order for checkout after reconciling gateway and local holds."""
    User.objects.select_for_update().get(pk=user.pk)
    order = Order.objects.select_for_update().filter(pk=order_id, user=user).first()
    if not order:
        from rest_framework.exceptions import NotFound
        raise NotFound("Order not found.")
    payments = list(Payment.objects.select_for_update().filter(order=order).order_by("pk"))
    amount = get_order_retry_amount(order, payments)
    if amount is None:
        raise ValidationError({"detail": "This order is not eligible for payment retry."})
    online_payment = next(p for p in payments if p.payment_method == "Online")
    now = timezone.now()
    if (online_payment.retry_token and online_payment.retry_token != retry_token
            and online_payment.retry_expires_at and online_payment.retry_expires_at > now):
        raise ValidationError({"detail": "A payment window is already active. Close it or wait before retrying."})

    items = list(order.items.all())
    if (not items or sum((item.total_price for item in items), Decimal("0.00")) != order.total_amount
            or any(item.quantity < 1 or item.unit_price * item.quantity != item.total_price for item in items)
            or order.total_amount - order.coupon_discount + order.tax_amount + order.shipping_charge != order.final_amount):
        raise ValidationError({"detail": "Order amount requires reconciliation."})
    quantities = {}
    for item in items:
        quantities[item.variant_id] = quantities.get(item.variant_id, 0) + item.quantity
    variants = list(ProductVariant.objects.select_for_update(of=("self",))
        .select_related("product__category").filter(pk__in=quantities).order_by("pk"))
    if len(variants) != len(quantities) or any(
        not v.is_active or not v.product.is_active or v.product.is_deleted or not v.product.category.is_active
        or v.stock - get_reserved_quantity(v.pk) < quantities[v.pk] for v in variants
    ):
        raise ValidationError({"detail": "Stock is no longer available for this order."})

    wallet_payment = next((p for p in payments if p.payment_method == "Wallet"), None)
    # Reuse the receipt and gateway order. The initializer checks all gateway attempts.
    result = create_razorpay_order(user, None, order.idempotency_key,
        coupon_code=order.coupon_code_snapshot or None,
        wallet_amount=wallet_payment.amount if wallet_payment else Decimal("0.00"))
    if wallet_payment:
        from wallet.services import restore_wallet_reservation_for_retry
        try:
            restore_wallet_reservation_for_retry(order, expires_at=timezone.now() + timedelta(minutes=30))
        except ValueError as exc:
            raise ValidationError({"wallet_amount": str(exc)}) from exc
        if wallet_payment.payment_status == "cancelled":
            wallet_payment.payment_status = "pending"
            wallet_payment.save(update_fields=["payment_status", "updated_at"])
    from promotions.services import restore_order_coupon_for_retry
    restore_order_coupon_for_retry(order)
    Payment.objects.filter(order=order, payment_method="Online", payment_status="failed").update(payment_status="pending")
    online_payment.retry_token = retry_token
    online_payment.retry_expires_at = now + timedelta(minutes=10)
    online_payment.save(update_fields=["retry_token", "retry_expires_at", "updated_at"])
    return result


@transaction.atomic
def release_online_retry(user, order_id, retry_token):
    User.objects.select_for_update().get(pk=user.pk)
    order = Order.objects.select_for_update().filter(pk=order_id, user=user).first()
    if not order:
        from rest_framework.exceptions import NotFound
        raise NotFound("Order not found.")
    payment = Payment.objects.select_for_update().filter(order=order, payment_method="Online").first()
    if not payment or not payment.retry_token:
        return
    if payment.retry_token != retry_token:
        raise ValidationError({"detail": "This payment window is no longer active."})
    if payment.payment_status not in ("pending", "failed") or not payment.razorpay_order_id:
        raise ValidationError({"detail": "Payment status requires reconciliation."})
    client = get_razorpay_client()
    try:
        gateway_order = client.order.fetch(payment.razorpay_order_id)
    except Exception as exc:
        raise APIException("Unable to reconcile payment status.") from exc
    if (gateway_order.get("id") != payment.razorpay_order_id
            or gateway_order.get("receipt") != f"zivara_{order.pk}"
            or gateway_order.get("amount") != convert_to_paise(payment.amount)
            or gateway_order.get("currency") != "INR"):
        raise ValidationError({"detail": "Gateway order requires reconciliation."})
    _ensure_gateway_order_retryable(client, gateway_order)
    payment.retry_token = None
    payment.retry_expires_at = None
    payment.save(update_fields=["retry_token", "retry_expires_at", "updated_at"])

# ==========================================
# 5. VERIFY ONLINE PAYMENT
# ==========================================

def verify_online_payment(
    user,
    order_id,
    razorpay_order_id,
    razorpay_payment_id,
    razorpay_signature=None
):

    # ======================================
    # VALIDATE ORDER OWNERSHIP
    # ======================================

    order = Order.objects.filter(
        id=order_id,
        user=user
    ).first()

    if not order:

        raise ValidationError({
            "detail": "Invalid order."
        })

    payment = Payment.objects.filter(
        order=order,
        payment_method="Online"
    ).first()

    if not payment:

        raise ValidationError({
            "detail": "Payment record not found."
        })

    # ======================================
    # VALIDATE RAZORPAY ORDER ID
    # ======================================

    if (
        not payment.razorpay_order_id
        or payment.razorpay_order_id != razorpay_order_id
    ):

        raise ValidationError({
            "detail": "Invalid Razorpay order ID."
        })

    client = get_razorpay_client()

    # ======================================
    # VERIFY PAYMENT SIGNATURE
    # ======================================

    try:

        client.utility.verify_payment_signature({
            "razorpay_order_id": payment.razorpay_order_id,

            "razorpay_payment_id": razorpay_payment_id,

            "razorpay_signature": razorpay_signature,
        })

    except razorpay.errors.SignatureVerificationError:

        raise ValidationError({
            "detail": "Payment signature verification failed."
        })
    return process_captured_payment(
        user=user,
        order=order,
        payment=payment,
        razorpay_payment_id=razorpay_payment_id,
    )


def process_captured_payment(
    user,
    order,
    payment,
    razorpay_payment_id
):

    client = get_razorpay_client()
    # ======================================
    # FETCH ACTUAL PAYMENT FROM RAZORPAY
    # ======================================

    try:

        gateway_payment = client.payment.fetch(
            razorpay_payment_id
        )

    except Exception:

        logger.exception(
            "Unable to fetch Razorpay payment."
        )

        raise APIException(
            "Unable to verify payment status. "
            "Please retry verification."
        )

    if not matches_gateway_capture(payment_id=razorpay_payment_id,
            gateway_order_id=payment.razorpay_order_id, amount=payment.amount, response=gateway_payment):
        raise ValidationError({"detail": "Gateway payment details do not match a captured payment."})

    if not record_verified_gateway_capture(payment.pk, razorpay_payment_id, gateway_response=gateway_payment):
        raise DuplicateCapturedPayment({"detail": "An additional captured payment requires reconciliation. Contact support."})

    # ======================================
    # ATOMIC DATABASE TRANSACTION
    # ======================================

    with transaction.atomic():

        # Lock customer
        User.objects.select_for_update().get(
            pk=user.pk
        )

        # Lock order
        order = Order.objects.select_for_update().get(
            pk=order.pk
        )

        # Lock payment
        payment = Payment.objects.select_for_update().get(
            pk=payment.pk
        )

        # ==================================
        # PREVENT DUPLICATE VERIFICATION
        # ==================================

        if (
            payment.razorpay_payment_id
            and payment.razorpay_payment_id
            != razorpay_payment_id
        ):

            raise ValidationError({
                "detail": (
                    "A different payment is already "
                    "associated with this order."
                )
            })

        if payment.payment_status in (
            "paid",
            "refund_pending",
            "refund_failed",
            "refunded",
        ):

            return get_payment_result(
                order,
                payment
            )

        # Prevent payment ID reuse
        duplicate_payment = Payment.objects.filter(
            razorpay_payment_id=razorpay_payment_id
        ).exclude(
            pk=payment.pk
        ).exists()

        if duplicate_payment:

            raise ValidationError({
                "detail": "Payment already used."
            })

        # ==================================
        # RECORD VERIFIED PAYMENT DETAILS
        # ==================================

        payment.razorpay_payment_id = (
            razorpay_payment_id
        )

        payment.transaction_id = (
            razorpay_payment_id
        )

        payment.paid_at = timezone.now()

        # ==================================
        # VALIDATE ORDER STATUS
        # ==================================

        if (
            order.order_status != "pending"
            or order.stock_deducted
        ):

            _release_wallet_for_order(order)

            from promotions.services import release_order_coupon
            release_order_coupon(order)

            payment.payment_status = "refund_pending"

            payment.save(
                update_fields=[
                    "razorpay_payment_id",
                    "transaction_id",
                    "paid_at",
                    "payment_status",
                    "updated_at",
                ]
            )

            return get_payment_result(
                order,
                payment
            )

        # ==================================
        # LOCK CUSTOMER CART
        # ==================================

        cart = (
            Cart.objects.select_for_update()
            .filter(user=user)
            .first()
        )

        cart_items = []

        if cart:

            cart_items = list(
                CartItem.objects.select_for_update()
                .filter(cart=cart)
                .order_by("id")
            )

        # ==================================
        # FETCH ORDER ITEMS
        # ==================================

        order_items = list(
            OrderItem.objects.filter(
                order=order
            ).order_by("id")
        )

        # Calculate required stock per variant
        required_stock = {}

        for item in order_items:

            required_stock[item.variant_id] = (
                required_stock.get(
                    item.variant_id,
                    0
                )
                + item.quantity
            )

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
            .filter(
                id__in=required_stock.keys()
            )
            .order_by("id")
        )

        variant_map = {
            variant.id: variant
            for variant in variants
        }

        stock_available = bool(order_items)

        unavailable_product = None

        # ==================================
        # VALIDATE AVAILABLE STOCK
        # ==================================

        for variant_id, quantity in required_stock.items():

            variant = variant_map.get(
                variant_id
            )

            if not variant:

                stock_available = False

                unavailable_product = (
                    "Product unavailable"
                )

                break

            product = variant.product

            if (
                not product.is_active
                or product.is_deleted
                or not variant.is_active
                or not product.category.is_active
                or variant.stock - get_reserved_quantity(variant.pk) < quantity
            ):

                stock_available = False

                unavailable_product = (
                    f"{product.name} - "
                    f"{variant.colour}"
                )

                break

        if stock_available:
            # A delayed capture may arrive after a hold was released. Reacquire
            # the original holds atomically or refund the captured online leg.
            try:
                with transaction.atomic():
                    from wallet.services import restore_wallet_reservation_for_retry
                    from promotions.services import restore_order_coupon_for_retry
                    restore_wallet_reservation_for_retry(order, expires_at=timezone.now() + timedelta(minutes=30))
                    restore_order_coupon_for_retry(order)
                    Payment.objects.filter(order=order, payment_method="Wallet", payment_status="cancelled").update(payment_status="pending")
            except (ValueError, ValidationError):
                stock_available = False
                unavailable_product = "Payment reservation requires reconciliation."

        # ==================================
        # STOCK UNAVAILABLE — REFUND REQUIRED
        # ==================================

        if not stock_available:

            _release_wallet_for_order(order)

            order.order_status = "cancelled"

            order.cancellation_reason = (
                "Order could not be fulfilled after payment. "
                f"{unavailable_product or ''}"
            )

            order.save(
                update_fields=[
                    "order_status",
                    "cancellation_reason",
                    "updated_at",
                ]
            )

            from promotions.services import release_order_coupon
            release_order_coupon(order)

            payment.payment_status = "refund_pending"

            payment.save(
                update_fields=[
                    "razorpay_payment_id",
                    "transaction_id",
                    "paid_at",
                    "payment_status",
                    "updated_at",
                ]
            )

            OrderTracking.objects.create(
                order=order,

                status="cancelled",

                description=(
                    "Payment received, but the order could not be fulfilled. Refund required."
                ),
            )

            return get_payment_result(
                order,
                payment
            )

        # ==================================
        # DEDUCT STOCK
        # ==================================

        for variant_id, quantity in required_stock.items():

            variant = variant_map[variant_id]

            adjust_stock(
                variant_id=variant.pk, change=-quantity,
                reference=f"order:{order.pk}:deduction:variant:{variant.pk}",
                kind="deduction",
                reason="Stock deducted after online payment was verified.",
                order=order,
            )

        # ==================================
        # CONFIRM ORDER
        # ==================================

        _capture_wallet_for_order(order)

        order.order_status = "confirmed"

        order.stock_deducted = True

        order.save(
            update_fields=[
                "order_status",
                "stock_deducted",
                "updated_at",
            ]
        )

        from promotions.services import redeem_order_coupon
        redeem_order_coupon(order)

        # ==================================
        # MARK PAYMENT AS PAID
        # ==================================

        payment.payment_status = "paid"

        payment.save(
            update_fields=[
                "razorpay_payment_id",
                "transaction_id",
                "paid_at",
                "payment_status",
                "updated_at",
            ]
        )

        # ==================================
        # UPDATE ORDER TRACKING
        # ==================================

        OrderTracking.objects.create(
            order=order,

            status="confirmed",

            description=(
                "Online payment verified successfully. "
                "Order confirmed."
            ),
        )

        from referrals.eligibility import schedule_referral_evaluation
        schedule_referral_evaluation(order.user_id)

        # ==================================
        # REMOVE PURCHASED QUANTITY FROM CART
        # ==================================

        for cart_item in ([] if order.is_direct_purchase else cart_items):

            purchased_quantity = required_stock.get(
                cart_item.variant_id,
                0
            )

            if purchased_quantity == 0:

                continue

            remaining_quantity = (
                cart_item.quantity
                - purchased_quantity
            )

            if remaining_quantity <= 0:

                cart_item.delete()

            else:

                cart_item.quantity = (
                    remaining_quantity
                )

                cart_item.save(
                    update_fields=["quantity"]
                )

        # ==================================
        # RETURN VERIFIED PAYMENT RESULT
        # ==================================

        return get_payment_result(
            order,
            payment
        )


# ==========================================
# 6. PAYMENT RESULT RESPONSE
# ==========================================

def get_payment_result(order, payment):

    payments = list(order.payments.order_by("id"))
    settled_states = ("paid", "partially_refunded", "refunded")
    wallet_paid = sum((item.amount for item in payments if item.payment_method == "Wallet" and item.payment_status in settled_states), Decimal("0.00"))
    razorpay_paid = sum((item.amount for item in payments if item.payment_method == "Online" and item.payment_status in settled_states), Decimal("0.00"))
    cod_collected = sum((item.amount for item in payments if item.payment_method == "COD" and item.payment_status in settled_states), Decimal("0.00"))
    cod_due = sum((item.amount for item in payments if item.payment_method == "COD" and item.payment_status == "pending"), Decimal("0.00"))
    outstanding = sum((item.amount for item in payments if item.payment_status == "pending"), Decimal("0.00"))

    return {
        "order_id": order.id,

        "order_number": order.order_number,

        "order_status": order.order_status,

        "payment_id": payment.id,

        "payment_status": payment.payment_status,

        "payment_method": payment.payment_method,

        "razorpay_payment_id": (
            payment.razorpay_payment_id
        ),

        "final_amount": str(
            order.final_amount
        ),

        "coupon_code": order.coupon_code_snapshot,
        "coupon_discount": str(order.coupon_discount),

        "stock_deducted": order.stock_deducted,

        "paid_at": payment.paid_at,

        "payments": [{"id": item.pk, "payment_method": item.payment_method, "payment_status": item.payment_status,
                      "amount": str(item.amount), "paid_at": item.paid_at,
                      "cash_collection_reference": item.cash_collection_reference} for item in payments],
        "wallet_amount_paid": str(wallet_paid),
        "razorpay_amount_paid": str(razorpay_paid),
        "cod_amount_payable": str(cod_due),
        "cod_amount_collected": str(cod_collected),
        "total_amount_paid": str(wallet_paid + razorpay_paid + cod_collected),
        "outstanding_amount": str(outstanding),
    }


# ==========================================
# 7. PROCESS ONLINE PAYMENT REFUND
# ==========================================

def process_online_refund(payment_id):

    client = get_razorpay_client()

    with transaction.atomic():

        # Find payment
        payment_record = Payment.objects.filter(
            id=payment_id,
            payment_method="Online"
        ).first()

        if not payment_record:

            raise ValidationError({
                "detail": "Online payment not found."
            })

        # Lock order
        order = Order.objects.select_for_update().get(
            pk=payment_record.order_id
        )

        # Lock payment
        payment = Payment.objects.select_for_update().get(
            pk=payment_record.pk
        )

        # ==================================
        # VALIDATE REFUND ELIGIBILITY
        # ==================================

        if payment.payment_status == "refunded":

            return get_payment_result(
                order,
                payment
            )

        if payment.payment_status != "refund_pending":

            raise ValidationError({
                "detail": (
                    "This payment is not eligible "
                    "for automatic refund."
                )
            })

        if order.order_status not in (
            "cancelled",
            "returned",
        ):

            raise ValidationError({
                "detail": (
                    "Order is not eligible for refund."
                )
            })

        if not payment.razorpay_payment_id:

            raise ValidationError({
                "detail": (
                    "Razorpay payment ID is missing."
                )
            })

        # Calculate full refund amount
        refund_amount = convert_to_paise(
            payment.amount
        )

        # Stable receipt for duplicate prevention
        receipt = f"zivara_refund_{payment.id}"

        try:

            # ==================================
            # FETCH EXISTING REFUND
            # ==================================

            if payment.razorpay_refund_id:

                refund = client.refund.fetch(
                    payment.razorpay_refund_id
                )

            else:

                # ==================================
                # VERIFY ORIGINAL PAYMENT
                # ==================================

                gateway_payment = client.payment.fetch(
                    payment.razorpay_payment_id
                )

                if (
                    gateway_payment.get("id")
                    != payment.razorpay_payment_id

                    or gateway_payment.get("order_id")
                    != payment.razorpay_order_id

                    or gateway_payment.get("amount")
                    != refund_amount

                    or gateway_payment.get("currency")
                    != "INR"
                ):

                    raise ValidationError({
                        "detail": (
                            "Payment details do not match."
                        )
                    })

                # ==================================
                # CHECK PREVIOUS REFUND REQUESTS
                # ==================================

                existing_refunds = (
                    client.payment.fetch_multiple_refund(
                        payment.razorpay_payment_id,
                        {"count": 100}
                    )
                )

                refunds = existing_refunds.get(
                    "items", []
                )

                matching_refunds = [

                    item

                    for item in refunds

                    if item.get("receipt") == receipt

                ]

                if len(matching_refunds) > 1:

                    raise ValidationError({
                        "detail": (
                            "Refund reconciliation required."
                        )
                    })

                if matching_refunds:

                    refund = matching_refunds[0]

                else:

                    # Prevent accidental additional refunds
                    if refunds:

                        raise ValidationError({
                            "detail": (
                                "An existing refund requires "
                                "manual reconciliation."
                            )
                        })

                    if (
                        gateway_payment.get("status")
                        != "captured"
                    ):

                        raise ValidationError({
                            "detail": (
                                "Payment is not captured."
                            )
                        })

                    if int(
                        gateway_payment.get(
                            "amount_refunded", 0
                        )
                    ) != 0:

                        raise ValidationError({
                            "detail": (
                                "Payment has already been "
                                "partially or fully refunded."
                            )
                        })

                    # ==================================
                    # INITIATE FULL REFUND
                    # ==================================

                    refund = client.payment.refund(
                        payment.razorpay_payment_id,
                        {
                            "amount": refund_amount,

                            "speed": "normal",

                            "receipt": receipt,

                            "notes": {
                                "order_number": (
                                    order.order_number
                                ),

                                "reason": (
                                    "ZIVARA order refund"
                                ),
                            },
                        }
                    )

        except ValidationError:

            raise

        except Exception:

            logger.exception(
                "Razorpay refund request failed."
            )

            # Keep refund pending because the
            # gateway may have accepted the request.

            raise APIException(
                "Unable to confirm refund status. "
                "Please retry reconciliation."
            )

        # ==================================
        # VALIDATE REFUND RESPONSE
        # ==================================

        if (
            not refund.get("id")

            or refund.get("payment_id")
            != payment.razorpay_payment_id

            or refund.get("amount")
            != refund_amount

            or refund.get("currency")
            != "INR"

            or refund.get("receipt")
            != receipt
        ):

            raise APIException(
                "Invalid refund gateway response."
            )

        # Save Razorpay refund ID
        payment.razorpay_refund_id = refund["id"]

        refund_status = refund.get("status")

        # ==================================
        # UPDATE PAYMENT STATUS
        # ==================================

        if refund_status == "processed":

            payment.payment_status = "refunded"

        elif refund_status == "failed":

            payment.payment_status = "refund_failed"

        else:

            payment.payment_status = "refund_pending"

        payment.save(
            update_fields=[
                "razorpay_refund_id",
                "payment_status",
                "updated_at",
            ]
        )

        if payment.payment_status == "refunded" and order.order_status == "cancelled":
            from promotions.services import release_order_coupon
            release_order_coupon(order)

        # ==================================
        # RETURN REFUND DETAILS
        # ==================================

        result = get_payment_result(
            order,
            payment
        )

        result["razorpay_refund_id"] = (
            payment.razorpay_refund_id
        )

        result["refund_status"] = refund_status

        return result


def start_return_refund(*, return_id, amount, operation_reference, administrator):
    """Approve an eligible return refund, then submit or reconcile with Razorpay."""
    from orders.models import Order, ReturnRequest, ReturnTracking
    from orders.return_admin import eligible_refund_amount

    if not settings.RAZORPAY_KEY_ID.startswith("rzp_test_"):
        raise ValidationError({"detail": "Return refunds are restricted to Razorpay test credentials."})
    amount = Decimal(str(amount)).quantize(Decimal("0.01"))
    if amount <= 0:
        raise ValidationError({"amount": "Refund amount must be greater than zero."})

    # Wallet + Razorpay orders use a source-specific batch so both legs can be
    # reconciled and retried independently without repeating a successful leg.
    return_request = ReturnRequest.objects.select_related("order").filter(pk=return_id).first()
    if return_request and return_request.refund_method == "original_payment":
        source_methods = set(return_request.order.payments.filter(
            payment_status__in=("paid", "partially_refunded", "refunded", "refund_failed")
        ).values_list("payment_method", flat=True))
        if source_methods == {"Wallet", "Online"}:
            return _start_mixed_return_refund(
                return_id=return_id, amount=amount,
                operation_reference=operation_reference, administrator=administrator,
            )

    with transaction.atomic():
        return_request = ReturnRequest.objects.select_for_update().filter(pk=return_id).first()
        if not return_request:
            from rest_framework.exceptions import NotFound
            raise NotFound("Return request not found.")
        order = Order.objects.select_for_update().get(pk=return_request.order_id)
        payment_rows = list(Payment.objects.select_for_update().filter(order=order).order_by("id"))
        if return_request.return_type != "refund":
            raise ValidationError({"detail": "Exchanges cannot receive a refund through this action."})
        if len(payment_rows) != 1 or payment_rows[0].payment_method != "Online":
            raise ValidationError({"detail": "Unsupported payment method. Only verified online payments can be refunded."})
        payment = payment_rows[0]
        if payment.payment_status not in ("paid", "partially_refunded", "refund_failed") or not payment.razorpay_payment_id:
            raise ValidationError({"detail": "Payment is not eligible for a Razorpay return refund."})
        existing = RefundAttempt.objects.filter(operation_reference=operation_reference).first()
        created = False
        if existing:
            if existing.return_request_id != return_request.pk or existing.amount != amount:
                raise ValidationError({"operation_reference": "This reference belongs to a different refund operation."})
            attempt = existing
        else:
            if return_request.status not in ("inspected", "partially_refunded", "refund_failed"):
                raise ValidationError({"detail": "Refunds require completed product inspection."})
            if RefundAttempt.objects.filter(return_request=return_request, status__in=("processing", "uncertain")).exists():
                raise ValidationError({"detail": "A refund is already processing or requires gateway reconciliation."})
            if amount > eligible_refund_amount(return_request):
                raise ValidationError({"amount": "Refund amount exceeds the remaining eligible amount."})
            from uuid import uuid4
            receipt = f"ret{return_request.pk}-{uuid4().hex[:24]}"
            prior_success = return_request.refund_attempts.filter(status="successful").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            attempt = RefundAttempt.objects.create(
                payment=payment, return_request=return_request, amount=amount,
                receipt=receipt, operation_reference=operation_reference,
                administrator=administrator,
            )
            created = True
            return_request.approved_refund_amount = prior_success + amount
            return_request.refund_status = "processing"
            return_request.refund_initiated_at = timezone.now()
            return_request.status = "refund_processing"
            return_request.save(update_fields=["approved_refund_amount", "refund_status", "refund_initiated_at", "status", "updated_at"])
            ReturnTracking.objects.create(return_request=return_request, status="refund_processing",
                                          description=f"Approved refund of INR {amount} is being processed.")

    return _submit_or_reconcile_return_refund(attempt.pk, allow_submit=created)


def _mixed_refund_status(batch):
    statuses = list(batch.portions.values_list("status", flat=True))
    if statuses and all(value == "successful" for value in statuses):
        return "successful"
    if "uncertain" in statuses:
        return "uncertain"
    if "processing" in statuses:
        return "processing"
    if "successful" in statuses:
        return "partially_refunded"
    return "failed"


def _sync_mixed_return_state(return_request):
    """Reconcile parent return/payment statuses from verified source portions."""
    from orders.models import ReturnTracking

    portions = ReturnRefundPortion.objects.filter(batch__return_request=return_request)
    successful = portions.filter(status="successful").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    successful += RefundAttempt.objects.filter(
        return_request=return_request, portion__isnull=True, status="successful"
    ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    approved = ReturnRefundBatch.objects.filter(return_request=return_request).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    return_request.refunded_amount = successful
    return_request.approved_refund_amount = approved
    return_request.refund_transaction_id = str(
        portions.filter(status="successful").order_by("-updated_at").values_list("operation_reference", flat=True).first() or ""
    ) or return_request.refund_transaction_id
    return_request.refunded_at = timezone.now() if successful else None
    candidate = return_request.items.aggregate(total=Sum("refund_amount"))["total"] or Decimal("0.00")
    open_statuses = set(portions.exclude(status__in=("successful", "failed")).values_list("status", flat=True))
    if successful >= candidate and candidate > 0:
        new_status = "refunded"
    elif open_statuses:
        new_status = "refund_processing"
    elif successful > 0:
        new_status = "partially_refunded"
    else:
        new_status = "refund_failed"
    changed = return_request.status != new_status
    return_request.status = new_status
    return_request.refund_status = "refunded" if new_status == "refunded" else (
        "processing" if new_status == "refund_processing" else
        "partially_refunded" if new_status == "partially_refunded" else "failed"
    )
    return_request.save(update_fields=[
        "approved_refund_amount", "refunded_amount", "refund_transaction_id", "refunded_at",
        "refund_status", "status", "updated_at",
    ])
    # Payment status reflects refunds successfully completed against that
    # specific original funding source, never the other leg's gateway state.
    for payment in return_request.order.payments.select_for_update().order_by("id"):
        source_success = portions.filter(payment=payment, status="successful").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        source_success += payment.refund_attempts.filter(portion__isnull=True, status="successful").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        if source_success >= payment.amount:
            payment.payment_status = "refunded"
        elif source_success > 0:
            payment.payment_status = "partially_refunded"
        elif portions.filter(payment=payment, status="failed").exists():
            payment.payment_status = "refund_failed"
        else:
            payment.payment_status = "paid"
        payment.save(update_fields=["payment_status", "updated_at"])
    if changed:
        ReturnTracking.objects.create(return_request=return_request, status=new_status,
                                      description=f"Mixed payment refund status: {return_request.refund_status}.")
    from referrals.eligibility import schedule_referral_evaluation
    schedule_referral_evaluation(return_request.order.user_id)
    return return_request


def _allocate_mixed_refund(amount, wallet_payment, online_payment, wallet_capacity, online_capacity):
    """Split cents by original tender ratio and shift cents only for source caps."""
    total_paid = wallet_payment.amount + online_payment.amount
    wallet_part = (amount * wallet_payment.amount / total_paid).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    online_part = amount - wallet_part
    if wallet_part > wallet_capacity:
        online_part += wallet_part - wallet_capacity
        wallet_part = wallet_capacity
    if online_part > online_capacity:
        wallet_part += online_part - online_capacity
        online_part = online_capacity
    if wallet_part > wallet_capacity or online_part > online_capacity or wallet_part + online_part != amount:
        raise ValidationError({"amount": "The requested refund exceeds the amount available through the original payment sources."})
    return wallet_part, online_part


def _new_mixed_gateway_attempt(portion, administrator):
    from uuid import uuid4
    attempt = RefundAttempt.objects.create(
        payment=portion.payment, return_request=portion.batch.return_request,
        portion=portion, amount=portion.amount,
        receipt=f"ret{portion.batch.return_request_id}-{uuid4().hex[:24]}",
        operation_reference=uuid4(), administrator=administrator, status="processing",
    )
    portion.status = "processing"
    portion.response_message = ""
    portion.save(update_fields=["status", "response_message", "updated_at"])
    return attempt


def _start_mixed_return_refund(*, return_id, amount, operation_reference, administrator):
    from orders.models import Order, ReturnRequest
    from orders.return_admin import eligible_refund_amount

    if not settings.RAZORPAY_KEY_ID.startswith("rzp_test_"):
        raise ValidationError({"detail": "Return refunds are restricted to Razorpay test credentials."})
    reference = str(operation_reference)
    with transaction.atomic():
        return_request = ReturnRequest.objects.select_for_update().filter(pk=return_id).first()
        if not return_request:
            from rest_framework.exceptions import NotFound
            raise NotFound("Return request not found.")
        order = Order.objects.select_for_update().get(pk=return_request.order_id)
        payments = list(Payment.objects.select_for_update().filter(
            order=order, payment_status__in=("paid", "partially_refunded", "refunded", "refund_failed")
        ).order_by("id"))
        existing = ReturnRefundBatch.objects.filter(operation_reference=operation_reference).first()
        if existing:
            if existing.return_request_id != return_request.pk or existing.amount != amount:
                raise ValidationError({"operation_reference": "This reference belongs to a different refund operation."})
            batch = existing
        else:
            if return_request.return_type != "refund" or return_request.status not in ("inspected", "partially_refunded", "refund_failed"):
                raise ValidationError({"detail": "Mixed payment refunds require a completed product inspection."})
            if len(payments) != 2 or {p.payment_method for p in payments} != {"Wallet", "Online"}:
                raise ValidationError({"detail": "Unsupported mixed payment configuration."})
            wallet_payment = next(p for p in payments if p.payment_method == "Wallet")
            online_payment = next(p for p in payments if p.payment_method == "Online")
            verified_paid_total, _, verified_methods = get_verified_order_payment_totals(order, payments)
            if verified_paid_total != order.final_amount or verified_methods != {"Wallet", "Online"}:
                raise ValidationError({"detail": "Original Wallet and Razorpay payment portions are not fully verified."})
            if (wallet_payment.payment_status not in ("paid", "partially_refunded")
                    or online_payment.payment_status not in ("paid", "partially_refunded", "refund_failed")
                    or not online_payment.razorpay_payment_id):
                raise ValidationError({"detail": "Both original payment portions must be verified before refunding."})
            if ReturnRefundPortion.objects.filter(batch__return_request=return_request).exclude(status="successful").exists():
                raise ValidationError({"detail": "An earlier mixed refund is pending or requires reconciliation. Retry or reconcile it first."})
            if amount > eligible_refund_amount(return_request):
                raise ValidationError({"amount": "Refund amount exceeds the remaining eligible amount."})
            wallet_refunded = ReturnRefundPortion.objects.filter(
                batch__return_request=return_request, payment=wallet_payment, status="successful"
            ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            portion_references = ReturnRefundPortion.objects.filter(
                batch__return_request=return_request
            ).values_list("operation_reference", flat=True)
            wallet_refunded += return_request.order.wallet_transactions.filter(
                purpose="return_refund", transaction_type="credit"
            ).exclude(operation_reference__in=portion_references).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            online_refunded = online_payment.refund_attempts.filter(status="successful").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            wallet_capacity = max(Decimal("0.00"), wallet_payment.amount - wallet_refunded)
            online_capacity = max(Decimal("0.00"), online_payment.amount - online_refunded)
            wallet_part, online_part = _allocate_mixed_refund(
                amount, wallet_payment, online_payment, wallet_capacity, online_capacity
            )
            batch = ReturnRefundBatch.objects.create(
                return_request=return_request, administrator=administrator, amount=amount,
                operation_reference=operation_reference, status="processing",
            )
            if wallet_part:
                ReturnRefundPortion.objects.create(
                    batch=batch, payment=wallet_payment, source="Wallet", amount=wallet_part,
                    status="processing", operation_reference=f"mixed:{batch.pk}:wallet:{wallet_payment.pk}",
                )
            if online_part:
                ReturnRefundPortion.objects.create(
                    batch=batch, payment=online_payment, source="Online", amount=online_part,
                    status="processing", operation_reference=f"mixed:{batch.pk}:online:{online_payment.pk}",
                )
            return_request.approved_refund_amount = (return_request.approved_refund_amount or Decimal("0.00")) + amount
            return_request.refund_status = "processing"
            return_request.refund_initiated_at = return_request.refund_initiated_at or timezone.now()
            return_request.status = "refund_processing"
            return_request.save(update_fields=["approved_refund_amount", "refund_status", "refund_initiated_at", "status", "updated_at"])

    return _process_mixed_refund_batch(batch.pk, administrator=administrator)


def _process_mixed_refund_batch(batch_id, *, administrator=None):
    from orders.models import ReturnRequest

    batch = ReturnRefundBatch.objects.select_related("return_request__order").get(pk=batch_id)
    latest_attempt = None
    for portion_id in batch.portions.order_by("id").values_list("id", flat=True):
        attempt_to_reconcile = None
        should_submit = False
        with transaction.atomic():
            portion = ReturnRefundPortion.objects.select_for_update().select_related("payment", "batch").get(pk=portion_id)
            if portion.status == "successful":
                continue
            if portion.source == "Wallet":
                try:
                    from wallet.services import credit_wallet
                    tx = credit_wallet(
                        batch.return_request.order.user, portion.amount, purpose="return_refund",
                        operation_reference=portion.operation_reference,
                        description=f"Mixed payment return refund for {batch.return_request.return_number}.",
                        order=batch.return_request.order,
                    )
                    portion.status = "successful"
                    portion.wallet_transaction_reference = tx.operation_reference
                    portion.response_message = "Wallet credit recorded."
                except Exception as exc:
                    portion.status = "failed"
                    portion.response_message = str(exc)[:500]
                portion.save(update_fields=["status", "wallet_transaction_reference", "response_message", "updated_at"])
                continue
            attempt = portion.gateway_attempts.order_by("-created_at", "-id").first()
            if portion.status in ("uncertain", "processing") and attempt:
                attempt_to_reconcile = attempt
            else:
                latest_attempt = _new_mixed_gateway_attempt(portion, administrator or batch.administrator)
                should_submit = True
                attempt_to_reconcile = latest_attempt
        if attempt_to_reconcile:
            _submit_or_reconcile_return_refund(attempt_to_reconcile.pk, allow_submit=should_submit)

    with transaction.atomic():
        batch_info = ReturnRefundBatch.objects.only("return_request_id").get(pk=batch_id)
        return_request = ReturnRequest.objects.select_for_update().select_related("order").get(pk=batch_info.return_request_id)
        Order.objects.select_for_update().get(pk=return_request.order_id)
        list(return_request.order.payments.select_for_update().order_by("id"))
        batch = ReturnRefundBatch.objects.select_for_update().get(pk=batch_id)
        batch.status = _mixed_refund_status(batch)
        batch.save(update_fields=["status", "updated_at"])
        _sync_mixed_return_state(return_request)
        latest_attempt = batch.portions.filter(source="Online").first()
        latest_attempt = latest_attempt.gateway_attempts.order_by("-created_at", "-id").first() if latest_attempt else None
        return {"batch": batch, "refund_attempt": latest_attempt}


def _record_return_refund_response(attempt_id, refund):
    from orders.models import ReturnRequest, ReturnTracking
    attempt_keys = RefundAttempt.objects.only("return_request_id", "payment_id", "portion_id").get(pk=attempt_id)
    with transaction.atomic():
        return_request = ReturnRequest.objects.select_for_update().select_related("order").get(pk=attempt_keys.return_request_id)
        Order.objects.select_for_update().get(pk=return_request.order_id)
        payment = Payment.objects.select_for_update().get(pk=attempt_keys.payment_id)
        batch = None
        portion = None
        if attempt_keys.portion_id:
            portion_keys = ReturnRefundPortion.objects.only("batch_id").get(pk=attempt_keys.portion_id)
            batch = ReturnRefundBatch.objects.select_for_update().get(pk=portion_keys.batch_id)
            portion = ReturnRefundPortion.objects.select_for_update().get(pk=attempt_keys.portion_id)
        attempt = RefundAttempt.objects.select_for_update().select_related("payment").get(pk=attempt_id)
        if (refund.get("id") is None or refund.get("payment_id") != payment.razorpay_payment_id
                or refund.get("amount") != convert_to_paise(attempt.amount)
                or refund.get("currency") != "INR" or refund.get("receipt") != attempt.receipt):
            attempt.status = "uncertain"
            attempt.response_message = "Gateway response did not match the approved refund; reconciliation required."
            attempt.save(update_fields=["status", "response_message", "updated_at"])
            if attempt.portion_id:
                portion.status = "uncertain"
                portion.response_message = attempt.response_message
                portion.save(update_fields=["status", "response_message", "updated_at"])
                batch.status = _mixed_refund_status(batch)
                batch.save(update_fields=["status", "updated_at"])
                _sync_mixed_return_state(return_request)
            return attempt
        gateway_status = str(refund.get("status") or "")
        if gateway_status == "processed":
            new_status = "successful"
        elif gateway_status == "failed":
            new_status = "failed"
        else:
            new_status = "processing"
        if attempt.status == "successful" and new_status != "successful":
            return attempt
        changed = attempt.status != new_status
        attempt.status = new_status
        attempt.gateway_refund_id = refund["id"]
        attempt.gateway_status = gateway_status[:30]
        attempt.response_message = ""
        if new_status in ("successful", "failed"):
            attempt.completed_at = timezone.now()
        attempt.save(update_fields=["status", "gateway_refund_id", "gateway_status", "response_message", "completed_at", "updated_at"])
        if attempt.portion_id:
            portion.status = new_status
            portion.response_message = attempt.response_message
            portion.save(update_fields=["status", "response_message", "updated_at"])
            batch.status = _mixed_refund_status(batch)
            batch.save(update_fields=["status", "updated_at"])
            _sync_mixed_return_state(return_request)
            return attempt
        successful_total = return_request.refund_attempts.filter(status="successful").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        candidate = return_request.items.aggregate(total=Sum("refund_amount"))["total"] or Decimal("0.00")
        return_request.refunded_amount = successful_total
        return_request.refund_transaction_id = attempt.gateway_refund_id
        return_request.refunded_at = timezone.now() if successful_total else None
        if successful_total >= candidate:
            return_request.refund_status = "refunded"
            return_request.status = "refunded"
            tracking_status = "refunded"
        elif successful_total > 0:
            return_request.refund_status = "partially_refunded"
            return_request.status = "partially_refunded"
            tracking_status = "partially_refunded"
        elif new_status == "failed":
            return_request.refund_status = "failed"
            return_request.status = "refund_failed"
            tracking_status = "refund_failed"
        else:
            return_request.refund_status = "processing"
            return_request.status = "refund_processing"
            tracking_status = "refund_processing"
        return_request.save(update_fields=["refunded_amount", "refund_transaction_id", "refunded_at", "refund_status", "status", "updated_at"])
        payment_successes = payment.refund_attempts.filter(status="successful").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        if payment_successes >= payment.amount:
            payment.payment_status = "refunded"
        elif payment_successes > 0:
            payment.payment_status = "partially_refunded"
        elif new_status == "failed":
            payment.payment_status = "refund_failed"
        else:
            payment.payment_status = "paid"
        payment.save(update_fields=["payment_status", "updated_at"])
        from referrals.eligibility import schedule_referral_evaluation
        schedule_referral_evaluation(return_request.order.user_id)
        if changed:
            description = {
                "successful": f"Razorpay confirmed INR {attempt.amount} refund.",
                "failed": "Razorpay reported the refund failed.",
                "processing": "Razorpay refund remains pending.",
                "uncertain": "Razorpay response requires reconciliation.",
            }.get(new_status, "Refund status updated.")
            ReturnTracking.objects.create(return_request=return_request, status=tracking_status, description=description)
        return attempt


def _submit_or_reconcile_return_refund(attempt_id, *, allow_submit=False):
    attempt = RefundAttempt.objects.select_related("payment", "return_request__order").get(pk=attempt_id)
    if attempt.status in ("successful", "failed"):
        return attempt
    try:
        client = get_razorpay_client()
        if attempt.status == "uncertain" or not allow_submit:
            refunds = client.payment.fetch_multiple_refund(attempt.payment.razorpay_payment_id, {"count": 100}).get("items", [])
            matches = [row for row in refunds if row.get("receipt") == attempt.receipt]
            if len(matches) == 1:
                return _record_return_refund_response(attempt.pk, matches[0])
            if len(matches) > 1:
                raise ValueError("Multiple gateway refunds use the same receipt.")
            if matches:
                return _record_return_refund_response(attempt.pk, matches[0])
            if attempt.status == "processing":
                with transaction.atomic():
                    from orders.models import Order, ReturnRequest
                    attempt_keys = RefundAttempt.objects.only("return_request_id", "payment_id", "portion_id").get(pk=attempt.pk)
                    return_request = ReturnRequest.objects.select_for_update().select_related("order").get(pk=attempt_keys.return_request_id)
                    Order.objects.select_for_update().get(pk=return_request.order_id)
                    Payment.objects.select_for_update().get(pk=attempt_keys.payment_id)
                    batch = None
                    portion = None
                    if attempt_keys.portion_id:
                        portion_keys = ReturnRefundPortion.objects.only("batch_id").get(pk=attempt_keys.portion_id)
                        batch = ReturnRefundBatch.objects.select_for_update().get(pk=portion_keys.batch_id)
                        portion = ReturnRefundPortion.objects.select_for_update().get(pk=attempt_keys.portion_id)
                    attempt = RefundAttempt.objects.select_for_update().get(pk=attempt.pk)
                    attempt.status = "uncertain"
                    attempt.response_message = "No matching gateway refund was found. Manual gateway reconciliation is required; no new refund was submitted."
                    attempt.save(update_fields=["status", "response_message", "updated_at"])
                    if attempt.portion_id:
                        portion.status = "uncertain"
                        portion.response_message = attempt.response_message
                        portion.save(update_fields=["status", "response_message", "updated_at"])
                        batch.status = _mixed_refund_status(batch)
                        batch.save(update_fields=["status", "updated_at"])
                        _sync_mixed_return_state(return_request)
            return attempt

        payment_data = client.payment.fetch(attempt.payment.razorpay_payment_id)
        if (payment_data.get("id") != attempt.payment.razorpay_payment_id
                or payment_data.get("order_id") != attempt.payment.razorpay_order_id
                or payment_data.get("amount") != convert_to_paise(attempt.payment.amount)
                or payment_data.get("currency") != "INR"
                or payment_data.get("status") != "captured"):
            raise ValueError("Original payment could not be verified as captured.")
        existing = client.payment.fetch_multiple_refund(attempt.payment.razorpay_payment_id, {"count": 100}).get("items", [])
        matches = [row for row in existing if row.get("receipt") == attempt.receipt]
        known_ids = set(attempt.payment.refund_attempts.exclude(gateway_refund_id__isnull=True).values_list("gateway_refund_id", flat=True))
        unknown = [row for row in existing if row.get("id") not in known_ids and row.get("receipt") != attempt.receipt]
        if len(matches) > 1 or unknown:
            raise ValueError("Existing gateway refunds require manual reconciliation.")
        if matches:
            refund = matches[0]
        else:
            refund = client.payment.refund(attempt.payment.razorpay_payment_id, {
                "amount": convert_to_paise(attempt.amount), "speed": "normal",
                "receipt": attempt.receipt,
                "notes": {"return_number": attempt.return_request.return_number,
                          "operation_reference": str(attempt.operation_reference)},
            })
        return _record_return_refund_response(attempt.pk, refund)
    except Exception:
        logger.exception("Razorpay return refund requires reconciliation: %s", attempt.pk)
        from orders.models import Order, ReturnRequest
        attempt_keys = RefundAttempt.objects.only("return_request_id", "payment_id", "portion_id").get(pk=attempt_id)
        with transaction.atomic():
            return_request = ReturnRequest.objects.select_for_update().select_related("order").get(pk=attempt_keys.return_request_id)
            Order.objects.select_for_update().get(pk=return_request.order_id)
            Payment.objects.select_for_update().get(pk=attempt_keys.payment_id)
            batch = None
            portion = None
            if attempt_keys.portion_id:
                portion_keys = ReturnRefundPortion.objects.only("batch_id").get(pk=attempt_keys.portion_id)
                batch = ReturnRefundBatch.objects.select_for_update().get(pk=portion_keys.batch_id)
                portion = ReturnRefundPortion.objects.select_for_update().get(pk=attempt_keys.portion_id)
            attempt = RefundAttempt.objects.select_for_update().get(pk=attempt_id)
            if attempt.status not in ("successful", "failed"):
                attempt.status = "uncertain"
                attempt.response_message = "Gateway result could not be verified. Retry will only reconcile; it will not submit a second refund."
                attempt.save(update_fields=["status", "response_message", "updated_at"])
                if attempt.portion_id:
                    portion.status = "uncertain"
                    portion.response_message = attempt.response_message
                    portion.save(update_fields=["status", "response_message", "updated_at"])
                    batch.status = _mixed_refund_status(batch)
                    batch.save(update_fields=["status", "updated_at"])
                    _sync_mixed_return_state(return_request)
                else:
                    return_request.refund_status = "processing"
                    return_request.status = "refund_processing"
                    return_request.save(update_fields=["refund_status", "status", "updated_at"])
        return attempt


def apply_verified_refund_webhook(refund, *, event):
    """Reconcile signed cancellation and product-return refund events.

    Cancellation refunds are stored directly on Payment and use the stable
    ``zivara_refund_{payment.id}`` receipt. Return refunds use RefundAttempt.
    Neither path calls Razorpay or initiates a new financial operation.
    """
    expected_status = {
        "refund.processed": "processed",
        "refund.failed": "failed",
    }.get(event)
    refund_id = refund.get("id")
    payment_id = refund.get("payment_id")
    receipt = refund.get("receipt")
    amount = refund.get("amount")
    if (not expected_status or refund.get("status") != expected_status
            or not isinstance(refund_id, str) or not refund_id
            or not isinstance(payment_id, str) or not payment_id
            or not isinstance(receipt, str) or not receipt
            or type(amount) is not int or amount <= 0
            or refund.get("currency") != "INR"):
        return False

    # Product-return refunds have a per-operation receipt and are reconciled
    # through their RefundAttempt. Reject a changed gateway ID even if the
    # receipt still identifies the local attempt.
    attempt = RefundAttempt.objects.filter(gateway_refund_id=refund_id).select_related("payment").first()
    if not attempt:
        attempt = RefundAttempt.objects.filter(receipt=receipt).select_related("payment").first()
    if attempt:
        if (attempt.gateway_refund_id and attempt.gateway_refund_id != refund_id
                or payment_id != attempt.payment.razorpay_payment_id
                or amount != convert_to_paise(attempt.amount)
                or receipt != attempt.receipt):
            return False
        _record_return_refund_response(attempt.pk, refund)
        return True

    # Cancellation refunds have no RefundAttempt. Resolve the original tender
    # first, then acquire locks in the same Order -> Payment order used by the
    # cancellation and refund services.
    payment_key = Payment.objects.filter(
        payment_method="Online", razorpay_payment_id=payment_id,
    ).values("pk", "order_id", "razorpay_refund_id").first()
    if not payment_key:
        return False
    expected_receipt = f"zivara_refund_{payment_key['pk']}"
    if receipt != expected_receipt:
        return False

    try:
        with transaction.atomic():
            order = Order.objects.select_for_update().filter(pk=payment_key["order_id"]).first()
            if not order:
                return False
            payment = Payment.objects.select_for_update().filter(
                pk=payment_key["pk"], order=order, payment_method="Online",
            ).first()
            if not payment:
                return False
            if (payment.razorpay_payment_id != payment_id
                    or not payment.razorpay_order_id
                    or not payment.paid_at
                    or order.order_status not in ("cancelled", "returned")
                    or payment.payment_status not in ("refund_pending", "refund_failed", "refunded")
                    or amount != convert_to_paise(payment.amount)
                    or receipt != f"zivara_refund_{payment.pk}"):
                return False
            if (payment.razorpay_refund_id
                    and payment.razorpay_refund_id != refund_id):
                return False
            if Payment.objects.filter(razorpay_refund_id=refund_id).exclude(pk=payment.pk).exists():
                return False

            was_refunded = payment.payment_status == "refunded"
            payment.razorpay_refund_id = refund_id
            # A late failure must never downgrade a refund already confirmed
            # as processed. A later processed event may resolve a prior failure.
            if not (was_refunded and expected_status == "failed"):
                payment.payment_status = (
                    "refunded" if expected_status == "processed" else "refund_failed"
                )
            payment.save(update_fields=["razorpay_refund_id", "payment_status", "updated_at"])

            if (expected_status == "processed" and not was_refunded
                    and order.order_status == "cancelled"):
                from promotions.services import release_order_coupon
                release_order_coupon(order)
        return True
    except IntegrityError:
        # A concurrent event may have associated this globally unique refund
        # ID with another local payment. Leave the conflict visible as HTTP 409.
        return False


    # ==========================================
# 8. CANCEL ONLINE PAYMENT
# ==========================================

def cancel_online_payment(user, idempotency_key, *, intent):
    if intent not in ("change_method", "cancel_order"):
        raise ValidationError({"detail": "Explicit cancellation intent is required."})

    with transaction.atomic():

        # ==================================
        # LOCK CUSTOMER
        # ==================================

        User.objects.select_for_update().get(
            pk=user.pk
        )

        # ==================================
        # FIND CUSTOMER ORDER
        # ==================================

        order = (
            Order.objects.select_for_update()
            .filter(
                user=user,
                idempotency_key=idempotency_key
            )
            .first()
        )

        if not order:

            raise ValidationError({
                "detail": (
                    "Order not found. "
                    "Payment reconciliation required."
                )
            })

        # ==================================
        # FIND ONLINE PAYMENT
        # ==================================

        payment = (
            Payment.objects.select_for_update()
            .filter(
                order=order,
                payment_method="Online"
            )
            .first()
        )

        if not payment:

            raise ValidationError({
                "detail": "Online payment not found."
            })

        # ==================================
        # VALIDATE CANCELLATION ELIGIBILITY
        # ==================================

        if payment.payment_status in (
            "paid",
            "refund_pending",
            "refund_failed",
            "refunded",
        ):

            raise ValidationError({
                "detail": (
                    "Payment has already been received. "
                    "You cannot change the payment method."
                )
            })

        already_cancelled = (
            order.order_status == "cancelled"
            and payment.payment_status == "cancelled"
        )

        if not already_cancelled:

            if order.order_status != "pending":

                raise ValidationError({
                    "detail": (
                        "Only pending orders can be cancelled."
                    )
                })

            if payment.payment_status not in (
                "pending",
                "failed",
            ):

                raise ValidationError({
                    "detail": (
                        "Payment cannot be cancelled."
                    )
                })

        if order.stock_deducted:

            raise ValidationError({
                "detail": (
                    "Order stock has already been deducted."
                )
            })

        # ==================================
        # VERIFY RAZORPAY PAYMENT STATUS
        # ==================================

        client = get_razorpay_client()

        try:

            gateway_order_id = (
                payment.razorpay_order_id
            )

            # Recover gateway order if the
            # initialization response was lost

            if not gateway_order_id:

                receipt = f"zivara_{order.id}"

                gateway_orders = client.order.all({
                    "receipt": receipt,
                    "count": 10,
                })

                matching_orders = [

                    item

                    for item in gateway_orders.get(
                        "items", []
                    )

                    if item.get("receipt") == receipt

                ]

                if len(matching_orders) != 1:

                    raise ValidationError({
                        "detail": (
                            "Unable to confirm gateway order. "
                            "Payment reconciliation required."
                        )
                    })

                gateway_order_id = (
                    matching_orders[0]["id"]
                )

            # Fetch Razorpay order

            gateway_order = client.order.fetch(
                gateway_order_id
            )

            # Validate gateway order details

            if (
                gateway_order.get("id")
                != gateway_order_id

                or gateway_order.get("receipt")
                != f"zivara_{order.id}"

                or gateway_order.get("amount")
                != convert_to_paise(payment.amount)

                or gateway_order.get("currency")
                != "INR"
            ):

                raise ValidationError({
                    "detail": (
                        "Gateway order details do not match."
                    )
                })

            # Check whether payment was received

            if (
                gateway_order.get("status") == "paid"

                or gateway_order.get("amount_paid", 0) > 0
            ):

                raise ValidationError({
                    "detail": (
                        "Payment has already been received. "
                        "Please verify your payment."
                    )
                })

            if gateway_order.get("status") not in (
                "created",
                "attempted",
            ):

                raise ValidationError({
                    "detail": (
                        "Gateway order status is uncertain."
                    )
                })

            # Fetch payment attempts

            gateway_payments = client.order.payments(
                gateway_order_id,
                {"count": 100}
            )

            payment_attempts = gateway_payments.get(
                "items"
            )

            if not isinstance(payment_attempts, list):

                raise ValidationError({
                    "detail": (
                        "Unable to confirm payment attempts."
                    )
                })

            if gateway_order.get(
                "attempts", 0
            ) > len(payment_attempts):

                raise ValidationError({
                    "detail": (
                        "Payment reconciliation required."
                    )
                })

            # Allow cancellation only when all
            # existing payment attempts have failed

            for attempt in payment_attempts:

                if attempt.get("status") != "failed":

                    raise ValidationError({
                        "detail": (
                            "A payment is still active or "
                            "has already been processed. "
                            "Please verify your payment."
                        )
                    })

            payment.razorpay_order_id = (
                gateway_order_id
            )

        except ValidationError:

            raise

        except Exception:

            logger.exception(
                "Unable to verify cancellation eligibility."
            )

            raise APIException(
                "Unable to confirm payment status. "
                "Please try again."
            )

        # ==================================
        # PREVENT DUPLICATE CANCELLATION
        # ==================================

        if already_cancelled:

            return get_payment_result(
                order,
                payment
            )

        # ==================================
        # CANCEL LOCAL ORDER
        # ==================================

        order.order_status = "cancelled"

        order.cancellation_reason = ("Customer changed payment method." if intent == "change_method"
                                     else "Cancelled by customer.")

        order.save(
            update_fields=[
                "order_status",
                "cancellation_reason",
                "updated_at",
            ]
        )

        from promotions.services import release_order_coupon
        release_order_coupon(order)

        # ==================================
        # CANCEL LOCAL PAYMENT
        # ==================================

        payment.payment_status = "cancelled"

        payment.save(
            update_fields=[
                "razorpay_order_id",
                "payment_status",
                "updated_at",
            ]
        )

        _release_wallet_for_order(order)

        # ==================================
        # UPDATE ORDER TRACKING
        # ==================================

        OrderTracking.objects.create(

            order=order,

            status="cancelled",

            description=("Order cancelled because customer changed the payment method."
                         if intent == "change_method" else "Order cancelled by customer."),

        )

        # ==================================
        # RETURN CANCELLATION RESULT
        # ==================================

        return get_payment_result(
            order,
            payment
        )
