from config.public_media import image_url as public_image_url
from decimal import Decimal
from django.urls import reverse

from rest_framework import serializers

from accounts.models import Address

from .models import (
    Order,
    OrderItem,
    ShippingAddress,
    OrderTracking,
    ReturnRequest,
    ReturnItem,
    ReturnImage,
    ReturnTracking,
)

from payments.models import Payment, ReturnRefundBatch, ReturnRefundPortion
from products.models import ProductVariant


# ==========================================
# 1. CHECKOUT ADDRESS SERIALIZER
# ==========================================

class CheckoutAddressSerializer(
    serializers.ModelSerializer
):

    class Meta:
        model = Address

        fields = [
            "id",
            "full_name",
            "mobile",
            "street_address",
            "city",
            "state",
            "postal_code",
            "is_default",
        ]

        read_only_fields = fields


# ==========================================
# 2. CHECKOUT ITEM SERIALIZER
# ==========================================

class CheckoutItemSerializer(serializers.Serializer):

    cart_item_id = serializers.IntegerField()

    product_id = serializers.IntegerField()

    variant_id = serializers.IntegerField()

    product_name = serializers.CharField()

    product_image = serializers.CharField(
        allow_null=True
    )

    colour = serializers.CharField()

    quantity = serializers.IntegerField()

    unit_price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    item_total = serializers.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    available_stock = serializers.IntegerField()


# ==========================================
# 3. CHECKOUT SUMMARY SERIALIZER
# ==========================================

class CheckoutSummarySerializer(
    serializers.Serializer
):

    items = CheckoutItemSerializer(many=True)

    unique_items = serializers.IntegerField()

    total_quantity = serializers.IntegerField()

    subtotal = serializers.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    shipping_charge = serializers.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    tax_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    coupon_discount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    coupon_code = serializers.CharField(read_only=True)

    final_amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2
    )


# ==========================================
# 4. PLACE COD ORDER SERIALIZER
# ==========================================

class DirectPurchaseSerializer(serializers.Serializer):
    variant_id = serializers.IntegerField(min_value=1)
    quantity = serializers.IntegerField(min_value=1, max_value=20)


class PlaceCODOrderSerializer(serializers.Serializer):

    address_id = serializers.IntegerField(
        min_value=1
    )

    idempotency_key = serializers.UUIDField()

    coupon_code = serializers.CharField(required=False, allow_blank=True, max_length=100, trim_whitespace=True)
    wallet_amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0, required=False, default=Decimal("0.00"))
    payment_method = serializers.ChoiceField(choices=[("COD", "COD"), ("Wallet", "Wallet")], required=False, default="COD")
    direct_purchase = DirectPurchaseSerializer(required=False)


# ==========================================
# 5. ORDER ITEM SERIALIZER
# ==========================================

class OrderItemSerializer(serializers.ModelSerializer):

    product_id = serializers.IntegerField(
        source="variant.product_id",
        read_only=True
    )

    variant_id = serializers.IntegerField(
        read_only=True
    )

    product_image = serializers.SerializerMethodField()

    def get_product_image(self, obj):

        variant = obj.variant

        image = variant.images.filter(
            is_primary=True
        ).first()

        if not image:

            image = variant.images.first()

        if not image:

            image = variant.product.images.filter(
                variant__isnull=True,
                is_primary=True
            ).first()

        if not image:

            image = variant.product.images.filter(
                variant__isnull=True
            ).first()

        if not image or not image.image:

            return None

        return public_image_url(image.image, self.context.get("request"))

    class Meta:

        model = OrderItem

        fields = [
            "id",
            "product_id",
            "variant_id",
            "product_name",
            "product_image",
            "variant_details",
            "quantity",
            "unit_price",
            "total_price",
        ]

        read_only_fields = fields


class CustomerOrderItemSerializer(OrderItemSerializer):
    review_action = serializers.SerializerMethodField()

    def get_review_action(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if not user or not user.is_authenticated or obj.order.order_status not in ("delivered", "returned"):
            return None
        from products.reviews import order_review_actions
        root = self.root
        if not hasattr(root, "_order_review_actions"):
            root._order_review_actions = {}
        if obj.order_id not in root._order_review_actions:
            root._order_review_actions[obj.order_id] = order_review_actions(obj.order, user, obj.order.items.all())
        return root._order_review_actions[obj.order_id].get(obj.pk)

    class Meta(OrderItemSerializer.Meta):
        fields = OrderItemSerializer.Meta.fields + ["review_action"]
        read_only_fields = fields


# ==========================================
# 6. SHIPPING ADDRESS SERIALIZER
# ==========================================

class ShippingAddressSerializer(
    serializers.ModelSerializer
):

    class Meta:

        model = ShippingAddress

        fields = [
            "full_name",
            "mobile",
            "street_address",
            "city",
            "state",
            "postal_code",
        ]

        read_only_fields = fields


# ==========================================
# 7. ORDER PAYMENT SERIALIZER
# ==========================================

class OrderPaymentSerializer(
    serializers.ModelSerializer
):

    class Meta:

        model = Payment

        fields = [
            "id",
            "payment_method",
            "payment_status",
            "amount",
            "transaction_id",
            "razorpay_payment_id",
            "razorpay_refund_id",
            "cash_collection_reference",
            "cash_collected_at",
            "paid_at",
            "created_at",
        ]

        read_only_fields = fields


# ==========================================
# 8. ORDER TRACKING SERIALIZER
# ==========================================

class OrderTrackingSerializer(
    serializers.ModelSerializer
):

    class Meta:

        model = OrderTracking

        fields = [
            "id",
            "status",
            "description",
            "updated_at",
        ]

        read_only_fields = fields


# ==========================================
# 9. RETURN REQUEST SERIALIZER
# ==========================================

class ReturnItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="order_item.product_name", read_only=True)
    variant_details = serializers.CharField(source="order_item.variant_details", read_only=True)
    product_image = serializers.SerializerMethodField()
    unit_price = serializers.DecimalField(source="order_item.unit_price", max_digits=10, decimal_places=2, read_only=True)

    def get_product_image(self, obj):
        return OrderItemSerializer(context=self.context).get_product_image(obj.order_item)

    class Meta:
        model = ReturnItem
        fields = ["id", "order_item", "product_name", "variant_details", "product_image", "unit_price", "quantity", "refund_amount", "replacement_variant", "replacement_colour"]
        read_only_fields = fields


class ReturnImageSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()

    def get_url(self, obj):
        return reverse("private-return-evidence", kwargs={"image_id": obj.pk})

    class Meta:
        model = ReturnImage
        fields = ["id", "url", "created_at"]
        read_only_fields = fields


class ReturnTrackingSerializer(serializers.ModelSerializer):
    class Meta:
        model = ReturnTracking
        fields = ["id", "status", "description", "created_at"]
        read_only_fields = fields


class ReturnRefundPortionSerializer(serializers.ModelSerializer):
    gateway_refund_reference = serializers.SerializerMethodField()

    def get_gateway_refund_reference(self, obj):
        attempt = obj.gateway_attempts.filter(gateway_refund_id__isnull=False).order_by("-created_at", "-id").first()
        return attempt.gateway_refund_id if attempt else None

    class Meta:
        model = ReturnRefundPortion
        fields = ["source", "amount", "status", "wallet_transaction_reference", "gateway_refund_reference", "updated_at"]
        read_only_fields = fields


class ReturnRefundBatchSerializer(serializers.ModelSerializer):
    portions = ReturnRefundPortionSerializer(many=True, read_only=True)

    class Meta:
        model = ReturnRefundBatch
        fields = ["amount", "status", "portions", "created_at", "updated_at"]
        read_only_fields = fields


class ReturnRequestSerializer(serializers.ModelSerializer):
    return_number = serializers.CharField(read_only=True)
    items = ReturnItemSerializer(many=True, read_only=True)
    images = ReturnImageSerializer(many=True, read_only=True)
    tracking_history = serializers.SerializerMethodField()
    refund_status = serializers.SerializerMethodField()
    eligible_refund_amount = serializers.SerializerMethodField()
    refund_batches = ReturnRefundBatchSerializer(many=True, read_only=True)

    def get_eligible_refund_amount(self, obj):
        from orders.return_admin import eligible_refund_amount
        return str(eligible_refund_amount(obj))

    def get_refund_status(self, obj):
        # Existing pending requests from the item-level service have no refund yet.
        # Unknown historical states remain null; never infer a successful refund.
        if obj.refund_status is not None:
            return obj.refund_status
        if obj.status == "pending" and obj.declaration_accepted and obj.refund_amount is not None:
            return "not_initiated"
        return None

    def get_tracking_history(self, obj):
        events = ReturnTrackingSerializer(obj.tracking_history.all(), many=True).data
        if not any(event["status"] == "submitted" for event in events):
            # Historical submission is evidenced by the request creation timestamp.
            events = [{"id": None, "status": "submitted", "description": "Return request submitted.", "created_at": serializers.DateTimeField().to_representation(obj.created_at)}] + list(events)
        return events

    class Meta:
        model = ReturnRequest
        fields = [
            "id", "return_number", "return_type", "reason", "product_condition", "refund_method",
            "refund_amount", "approved_refund_amount", "refunded_amount", "refund_status",
            "eligible_refund_amount",
            "refund_transaction_id", "refund_initiated_at", "refunded_at",
            "refund_batches",
            "declaration_accepted", "status", "pickup_scheduled_at", "picked_up_at",
            "wallet_refund_agreement",
            "inspected_at", "admin_response", "items", "images", "tracking_history",
            "created_at", "updated_at",
        ]
        read_only_fields = fields


# ==========================================
# 10. MY ORDERS LIST SERIALIZER
# ==========================================

class MyOrderListSerializer(
    serializers.ModelSerializer
):

    order_number = serializers.CharField(
        read_only=True
    )

    coupon_code = serializers.CharField(source="coupon_code_snapshot", read_only=True)

    items = CustomerOrderItemSerializer(
        many=True,
        read_only=True
    )

    total_quantity = serializers.SerializerMethodField()

    payment_method = serializers.SerializerMethodField()

    payment_status = serializers.SerializerMethodField()

    can_cancel = serializers.SerializerMethodField()
    retry_payment_amount = serializers.SerializerMethodField()

    can_return = serializers.SerializerMethodField()
    return_deadline = serializers.SerializerMethodField()
    return_exception_approved = serializers.SerializerMethodField()
    has_return_request = serializers.SerializerMethodField()
    return_status = serializers.SerializerMethodField()
    return_type = serializers.SerializerMethodField()

    def _return_window(self, obj):
        from .return_policy import get_return_window
        if not hasattr(self, "_return_windows"):
            self._return_windows = {}
        if obj.pk not in self._return_windows:
            self._return_windows[obj.pk] = get_return_window(obj)
        return self._return_windows[obj.pk]

    def get_return_type(self, obj):
        request = getattr(obj, "return_request", None)
        return request.return_type if request else None

    def get_has_return_request(self, obj):
        return hasattr(obj, "return_request")

    def get_return_status(self, obj):
        request = getattr(obj, "return_request", None)
        return request.status if request else None

    def get_total_quantity(self, obj):

        return sum(
            item.quantity
            for item in obj.items.all()
        )

    def get_payment_method(self, obj):
        methods = list(dict.fromkeys(payment.payment_method for payment in obj.payments.all()))
        return " + ".join(methods) if methods else None

    def get_payment_status(self, obj):
        statuses = list(dict.fromkeys(payment.payment_status for payment in obj.payments.all()))
        return " + ".join(statuses) if statuses else None

    def get_can_cancel(self, obj):

        return obj.order_status in [
            "pending",
            "confirmed",
        ]

    def get_retry_payment_amount(self, obj):
        from payments.services import get_order_retry_amount
        amount = get_order_retry_amount(obj, list(obj.payments.all()))
        return str(amount) if amount is not None else None

    def get_can_return(self, obj):

        if obj.order_status != "delivered":

            return False

        return not hasattr(obj, "return_request") and self._return_window(obj).allows_submission

    def get_return_deadline(self, obj):
        if obj.order_status not in ("delivered", "returned"):
            return None
        deadline = self._return_window(obj).deadline
        return deadline.isoformat() if deadline else None

    def get_return_exception_approved(self, obj):
        if obj.order_status != "delivered":
            return False
        return self._return_window(obj).exception_approved

    class Meta:

        model = Order

        fields = [
            "id",
            "order_number",
            "order_status",
            "items",
            "total_quantity",
            "final_amount",
            "coupon_code",
            "coupon_discount",
            "payment_method",
            "payment_status",
            "can_cancel",
            "retry_payment_amount",
            "can_return",
            "return_deadline",
            "return_exception_approved",
            "has_return_request",
            "return_status",
            "return_type",
            "created_at",
            "updated_at",
        ]

        read_only_fields = fields


# ==========================================
# 11. ORDER DETAILS SERIALIZER
# ==========================================

class OrderDetailSerializer(
    MyOrderListSerializer
):

    shipping_address = ShippingAddressSerializer(
        read_only=True
    )

    payments = OrderPaymentSerializer(
        many=True,
        read_only=True
    )

    tracking_history = OrderTrackingSerializer(
        many=True,
        read_only=True
    )

    return_request = ReturnRequestSerializer(
        read_only=True,
        allow_null=True
    )

    exchange_options = serializers.SerializerMethodField()
    return_eligibility = serializers.SerializerMethodField()

    def get_return_eligibility(self, obj):
        """Expose the same verified tender rules enforced when a return is submitted."""
        if obj.order_status != "delivered":
            return {"eligible": False, "refund_methods": [], "wallet_agreement_required": False,
                    "message": "Only delivered orders can be returned."}
        if hasattr(obj, "return_request"):
            return {"eligible": False, "refund_methods": [], "wallet_agreement_required": False,
                    "message": "A return request already exists for this order."}

        if not self._return_window(obj).allows_submission:
            return {"eligible": False, "refund_methods": [], "wallet_agreement_required": False,
                    "message": "The standard return period has ended or confirmed delivery time is unavailable. Contact support for an approved exception."}

        payments = list(obj.payments.all())
        from payments.services import get_verified_order_payment_totals
        verified_total, remaining_capacity, methods = get_verified_order_payment_totals(obj, payments)
        supported_tenders = (
            {"Online"}, {"Wallet"}, {"COD"}, {"Online", "Wallet"}, {"COD", "Wallet"},
        )
        if not payments or verified_total != obj.final_amount or methods not in supported_tenders:
            return {"eligible": False, "refund_methods": [], "wallet_agreement_required": False,
                    "message": "Payment collection could not be verified for this order."}
        if remaining_capacity <= 0:
            return {"eligible": False, "refund_methods": [], "wallet_agreement_required": False,
                    "message": "No verified payment amount remains available for a refund."}

        refund_methods = []
        if "Online" in methods:
            refund_methods.append("original_payment")
            from django.conf import settings
            if settings.ONLINE_WALLET_RETURN_REFUNDS_ENABLED:
                refund_methods.append("wallet")
        else:
            refund_methods.append("wallet")
        return {"eligible": True, "refund_methods": refund_methods,
                "wallet_agreement_required": "wallet" in refund_methods,
                "wallet_consent_text": (
                    "I voluntarily choose to receive this refund as ZIVARA Wallet balance for future purchases instead of returning it to my original payment source."
                    if "Online" in methods else
                    "I agree to receive the eligible refund as ZIVARA Wallet balance for future purchases."
                ), "message": ""}

    def get_exchange_options(self, obj):
        if obj.order_status != "delivered" or hasattr(obj, "return_request"):
            return {}
        payments = list(obj.payments.all())
        if not payments or any(payment.payment_status != "paid" for payment in payments) or sum((payment.amount for payment in payments), Decimal("0.00")) != obj.final_amount:
            return {}
        if any(payment.payment_method not in ("Online", "COD", "Wallet") or (payment.payment_method == "Online" and not payment.razorpay_payment_id) for payment in payments):
            return {}
        result = {}
        for item in obj.items.all():
            variants = ProductVariant.objects.filter(
                product_id=item.variant.product_id, is_active=True, stock__gt=0,
                product__is_active=True, product__is_deleted=False, product__category__is_active=True,
            ).order_by("id")
            result[str(item.id)] = [
                {"id": v.id, "colour": v.colour, "available_stock": v.stock}
                for v in variants if v.selling_price == item.unit_price
            ]
        return result

    class Meta(MyOrderListSerializer.Meta):

        fields = (
            MyOrderListSerializer.Meta.fields
            + [
                "exchange_options",
                "return_eligibility",
                "shipping_address",
                "payments",
                "tracking_history",
                "return_request",
                "total_amount",
                "shipping_charge",
                "tax_amount",
                "cancellation_reason",
            ]
        )

        read_only_fields = fields


# ==========================================
# 12. CANCEL ORDER INPUT SERIALIZER
# ==========================================

class CancelOrderSerializer(serializers.Serializer):

    reason = serializers.CharField(
        required=True,
        allow_blank=False,
        trim_whitespace=True,
        max_length=500,
        error_messages={
            "required": "Please select a cancellation reason.",
            "blank": "Cancellation reason cannot be empty.",
            "max_length": "Cancellation reason cannot exceed 500 characters."
        }
    )




# ==========================================
# 14. RETURN ITEM INPUT SERIALIZER
# ==========================================

class ReturnItemInputSerializer(serializers.Serializer):

    replacement_variant_id = serializers.IntegerField(min_value=1, required=False)

    order_item_id = serializers.IntegerField(
        min_value=1
    )

    quantity = serializers.IntegerField(
        min_value=1,
        max_value=2147483647
    )


# ==========================================
# 15. RETURN & REFUND INPUT SERIALIZER
# ==========================================

class ReturnRefundInputSerializer(serializers.Serializer):

    return_type = serializers.ChoiceField(choices=ReturnRequest.RETURN_TYPE, default="refund")

    items = ReturnItemInputSerializer(
        many=True,
        allow_empty=False
    )

    reason = serializers.CharField(
        required=True,
        allow_blank=False,
        trim_whitespace=True,
        min_length=5,
        max_length=1000
    )

    product_condition = serializers.ChoiceField(
        choices=ReturnRequest.PRODUCT_CONDITION
    )

    refund_method = serializers.ChoiceField(
        choices=ReturnRequest.REFUND_METHOD, required=False, allow_null=True
    )

    wallet_refund_agreement = serializers.BooleanField(required=False, default=False)

    images = serializers.ListField(
        child=serializers.ImageField(
            allow_empty_file=False
        ),
        required=False,
        default=list,
        max_length=5
    )

    declaration_accepted = serializers.BooleanField(
        required=True
    )


    # ======================================
    # VALIDATE SELECTED ITEMS
    # ======================================

    def validate_items(self, items):

        item_ids = [
            item["order_item_id"]
            for item in items
        ]

        if len(item_ids) != len(set(item_ids)):

            raise serializers.ValidationError(
                "Duplicate order items are not allowed."
            )

        return items


    # ======================================
    # VALIDATE EVIDENCE IMAGES
    # ======================================

    def validate_images(self, images):

        max_size = 5 * 1024 * 1024

        allowed_formats = [
            "JPEG",
            "PNG",
            "WEBP",
        ]

        for image in images:

            if image.size > max_size:

                raise serializers.ValidationError(
                    "Each image must be 5 MB or smaller."
                )

            image_format = getattr(
                getattr(image, "image", None),
                "format",
                None
            )

            if image_format not in allowed_formats:

                raise serializers.ValidationError(
                    "Only JPEG, PNG and WEBP images are allowed."
                )

        return images


    # ======================================
    # VALIDATE DECLARATION
    # ======================================

    def validate_declaration_accepted(self, value):

        if not value:

            raise serializers.ValidationError(
                "Please accept the return declaration."
            )

        return value


    # ======================================
    # VALIDATE REFUND METHOD
    # ======================================

    def validate(self, attrs):
        exchange = attrs["return_type"] == "exchange"
        if exchange:
            if attrs.get("refund_method") is not None:
                raise serializers.ValidationError({"refund_method": "Not applicable to exchanges."})
            if any("replacement_variant_id" not in item for item in attrs["items"]):
                raise serializers.ValidationError({"items": "Select a replacement for each item."})
        else:
            method = attrs.get("refund_method")
            if method not in ("original_payment", "wallet"):
                raise serializers.ValidationError({"refund_method": "Select a refund destination."})
            if method != "wallet" and attrs.get("wallet_refund_agreement"):
                raise serializers.ValidationError({"wallet_refund_agreement": "Agreement applies only to wallet refunds."})
            if any("replacement_variant_id" in item for item in attrs["items"]):
                raise serializers.ValidationError({"items": "Replacement is only allowed for exchanges."})
        return attrs

    def validate_refund_method(self, value):
        return value

class ReturnStatusSerializer(serializers.ModelSerializer):
    order_number = serializers.CharField(read_only=True)
    return_request = ReturnRequestSerializer(read_only=True)
    shipping_address = ShippingAddressSerializer(read_only=True, allow_null=True)

    class Meta:
        model = Order
        fields = ["id", "order_number", "order_status", "created_at", "shipping_address", "return_request"]
        read_only_fields = fields
