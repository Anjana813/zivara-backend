from rest_framework import serializers
from orders.models import Order, ReturnRequest, ReturnItem, ReturnImage, ReturnTracking
from products.models import ProductVariant, StockMovement
from orders.serializers import (
    OrderItemSerializer, ShippingAddressSerializer, OrderTrackingSerializer,
    ReturnRequestSerializer,
)
from shipping.serializers import ShipmentSerializer

from accounts.models import User
from accounts.serializers import PrivateProfileImageField
from payments.models import RefundAttempt, ReturnRefundBatch, ReturnRefundPortion
from django.urls import reverse
from decimal import Decimal

from .models import ShippingSettings

class CustomerListSerializer(serializers.ModelSerializer):
    profile_photo = PrivateProfileImageField(read_only=True)

    status = serializers.SerializerMethodField()

    class Meta:
        model = User

        fields = [
            "id",
            "full_name",
            "email",
            "phone",
            "profile_photo",
            "is_active",
            "is_blocked",
            "status",
            "created_at",
        ]

        read_only_fields = fields

    def get_status(self, obj):

        if obj.is_blocked:
            return "Blocked"

        if not obj.is_active:
            return "Unverified"

        return "Active"


class AdminOrderListSerializer(serializers.ModelSerializer):
    order_number = serializers.CharField(read_only=True)
    customer_name = serializers.CharField(source="user.full_name", read_only=True)
    customer_email = serializers.EmailField(source="user.email", read_only=True)
    payment_method = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()
    cash_collection_reference = serializers.SerializerMethodField()
    item_count = serializers.SerializerMethodField()

    def _payment(self, obj):
        return next(iter(obj.payments.all()), None)

    def _cod_payment(self, obj):
        return next((payment for payment in obj.payments.all() if payment.payment_method == "COD"), None)

    def get_payment_method(self, obj):
        return " + ".join(dict.fromkeys(p.payment_method for p in obj.payments.all() if p.payment_method)) or None

    def get_payment_status(self, obj):
        return " + ".join(dict.fromkeys(p.payment_status for p in obj.payments.all())) or None

    def get_cash_collection_reference(self, obj):
        payment = self._cod_payment(obj)
        return payment.cash_collection_reference if payment else None

    def get_item_count(self, obj):
        return sum(item.quantity for item in obj.items.all())

    class Meta:
        model = Order
        fields = ["id", "order_number", "customer_name", "customer_email", "order_status", "final_amount", "payment_method", "payment_status", "cash_collection_reference", "item_count", "created_at", "updated_at"]
        read_only_fields = fields


class AdminOrderDetailSerializer(AdminOrderListSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    shipping_address = ShippingAddressSerializer(read_only=True)
    payments = serializers.SerializerMethodField()
    gateway_attempts = serializers.SerializerMethodField()
    tracking_history = OrderTrackingSerializer(many=True, read_only=True)
    return_request = ReturnRequestSerializer(read_only=True, allow_null=True)
    shipments = ShipmentSerializer(many=True, read_only=True)
    coupon_code = serializers.CharField(source="coupon_code_snapshot", read_only=True)

    def get_gateway_attempts(self, obj):
        from payments.models import GatewayPaymentAttempt
        return [{"payment_id": a.gateway_payment_id, "status": a.status, "amount": str(a.amount),
                 "created_at": a.created_at} for a in GatewayPaymentAttempt.objects.filter(payment__order=obj)]

    def get_payments(self, obj):
        return [{
            "id": payment.id, "payment_method": payment.payment_method,
            "payment_status": payment.payment_status,
            "amount": str(payment.amount), "transaction_id": payment.transaction_id,
            "cash_collection_reference": payment.cash_collection_reference,
            "cash_collected_at": payment.cash_collected_at,
            "cash_collected_by": payment.cash_collected_by_id,
            "razorpay_refund_id": payment.razorpay_refund_id,
            "paid_at": payment.paid_at, "created_at": payment.created_at,
        } for payment in obj.payments.all()]

    class Meta(AdminOrderListSerializer.Meta):
        fields = AdminOrderListSerializer.Meta.fields + [
            "user", "cancellation_reason", "stock_deducted", "total_amount",
            "coupon_code", "coupon_discount", "shipping_charge", "tax_amount",
            "items", "shipping_address", "payments", "tracking_history",
            "return_request", "shipments", "gateway_attempts",
        ]


class StockMovementSerializer(serializers.ModelSerializer):
    administrator_name = serializers.CharField(source="administrator.full_name", read_only=True, allow_null=True)
    order_number = serializers.CharField(source="order.order_number", read_only=True, allow_null=True)
    variant_label = serializers.SerializerMethodField()

    def get_variant_label(self, obj):
        return f"{obj.variant.product.name} · {obj.variant.colour}"

    class Meta:
        model = StockMovement
        fields = ["id", "variant", "variant_label", "previous_quantity", "changed_quantity", "updated_quantity", "reserved_quantity_delta", "movement_type", "reason", "administrator_name", "order", "order_number", "return_request", "operation_reference", "created_at"]
        read_only_fields = fields


class InventoryVariantSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.name", read_only=True)
    category_name = serializers.CharField(source="product.category.name", read_only=True)
    available_quantity = serializers.IntegerField(read_only=True)
    reserved_quantity = serializers.IntegerField(read_only=True)
    is_low_stock = serializers.SerializerMethodField()

    def get_is_low_stock(self, obj):
        return 0 < obj.available_quantity <= obj.low_stock_threshold

    class Meta:
        model = ProductVariant
        fields = ["id", "product", "product_name", "category_name", "colour", "price", "discount_price", "stock", "available_quantity", "reserved_quantity", "low_stock_threshold", "is_active", "is_low_stock"]
        read_only_fields = fields


class RefundAttemptAdminSerializer(serializers.ModelSerializer):
    administrator_name = serializers.CharField(source="administrator.full_name", read_only=True, allow_null=True)
    class Meta:
        model = RefundAttempt
        fields = ["id", "amount", "status", "receipt", "operation_reference", "gateway_refund_id", "gateway_status", "response_message", "administrator_name", "created_at", "updated_at", "completed_at"]
        read_only_fields = fields


class ReturnRefundPortionAdminSerializer(serializers.ModelSerializer):
    gateway_attempts = RefundAttemptAdminSerializer(many=True, read_only=True)

    class Meta:
        model = ReturnRefundPortion
        fields = ["id", "payment", "source", "amount", "status", "operation_reference", "wallet_transaction_reference", "response_message", "gateway_attempts", "created_at", "updated_at"]
        read_only_fields = fields


class ReturnRefundBatchAdminSerializer(serializers.ModelSerializer):
    portions = ReturnRefundPortionAdminSerializer(many=True, read_only=True)
    administrator_name = serializers.CharField(source="administrator.full_name", read_only=True, allow_null=True)

    class Meta:
        model = ReturnRefundBatch
        fields = ["id", "amount", "operation_reference", "status", "administrator_name", "portions", "created_at", "updated_at"]
        read_only_fields = fields


class AdminReturnItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="order_item.product_name", read_only=True)
    variant_details = serializers.CharField(source="order_item.variant_details", read_only=True)
    unit_price = serializers.DecimalField(source="order_item.unit_price", max_digits=10, decimal_places=2, read_only=True)
    original_variant_id = serializers.IntegerField(source="order_item.variant_id", read_only=True)
    replacement_product = serializers.CharField(source="replacement_variant.product.name", read_only=True, allow_null=True)
    replacement_variant_id = serializers.IntegerField(read_only=True, allow_null=True)

    class Meta:
        model = ReturnItem
        fields = ["id", "order_item", "product_name", "variant_details", "original_variant_id", "unit_price", "quantity", "refund_amount", "replacement_variant_id", "replacement_colour", "replacement_product", "resellable_quantity"]
        read_only_fields = fields


class AdminReturnImageSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()

    def get_url(self, obj):
        request = self.context.get("request")
        path = reverse("admin_return_evidence", kwargs={"image_id": obj.pk})
        return request.build_absolute_uri(path) if request else path

    class Meta:
        model = ReturnImage
        fields = ["id", "url", "created_at"]
        read_only_fields = fields


class AdminReturnTrackingSerializer(serializers.ModelSerializer):
    class Meta:
        model = ReturnTracking
        fields = ["id", "status", "description", "created_at"]
        read_only_fields = fields


class AdminReturnSerializer(serializers.ModelSerializer):
    return_number = serializers.CharField(read_only=True)
    order_number = serializers.CharField(source="order.order_number", read_only=True)
    customer_name = serializers.CharField(source="order.user.full_name", read_only=True)
    customer_email = serializers.EmailField(source="order.user.email", read_only=True)
    order_total = serializers.DecimalField(source="order.final_amount", max_digits=10, decimal_places=2, read_only=True)
    order_subtotal = serializers.DecimalField(source="order.total_amount", max_digits=10, decimal_places=2, read_only=True)
    coupon_discount = serializers.DecimalField(source="order.coupon_discount", max_digits=10, decimal_places=2, read_only=True)
    tax_amount = serializers.DecimalField(source="order.tax_amount", max_digits=10, decimal_places=2, read_only=True)
    shipping_charge = serializers.DecimalField(source="order.shipping_charge", max_digits=10, decimal_places=2, read_only=True)
    items = AdminReturnItemSerializer(many=True, read_only=True)
    images = AdminReturnImageSerializer(many=True, read_only=True)
    tracking_history = AdminReturnTrackingSerializer(many=True, read_only=True)
    refund_attempts = RefundAttemptAdminSerializer(many=True, read_only=True)
    refund_batches = ReturnRefundBatchAdminSerializer(many=True, read_only=True)
    payment_method = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()
    cash_collection_reference = serializers.SerializerMethodField()
    eligible_refund_amount = serializers.SerializerMethodField()

    def get_payment(self, obj):
        return list(obj.order.payments.all())

    def get_payment_method(self, obj):
        payments = self.get_payment(obj)
        return " + ".join(dict.fromkeys(payment.payment_method for payment in payments)) or None

    def get_payment_status(self, obj):
        payments = self.get_payment(obj)
        return " + ".join(dict.fromkeys(payment.payment_status for payment in payments)) or None

    def get_cash_collection_reference(self, obj):
        payment = next((p for p in self.get_payment(obj) if p.payment_method == "COD"), None)
        return payment.cash_collection_reference if payment else None

    def get_eligible_refund_amount(self, obj):
        from orders.return_admin import eligible_refund_amount
        return str(eligible_refund_amount(obj))

    class Meta:
        model = ReturnRequest
        fields = ["id", "return_number", "order", "order_number", "customer_name", "customer_email", "order_total", "order_subtotal", "coupon_discount", "tax_amount", "shipping_charge", "payment_method", "payment_status", "cash_collection_reference", "wallet_refund_agreement", "return_type", "reason", "product_condition", "refund_method", "refund_amount", "eligible_refund_amount", "approved_refund_amount", "refunded_amount", "refund_status", "refund_transaction_id", "refund_initiated_at", "refunded_at", "status", "pickup_scheduled_at", "picked_up_at", "inspected_at", "admin_response", "items", "images", "tracking_history", "refund_attempts", "refund_batches", "created_at", "updated_at"]
        read_only_fields = fields


class AdminReturnTransitionSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=[
        "approved", "rejected", "pickup_scheduled", "picked_up", "inspected",
        "cancelled", "replacement_preparing", "replacement_shipped",
        "replacement_delivered", "completed",
    ])
    admin_response = serializers.CharField(required=False, allow_blank=True, max_length=1000)
    pickup_scheduled_at = serializers.DateTimeField(required=False)
    items = serializers.ListField(child=serializers.DictField(), required=False)


class AdminReturnRefundSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0.01"))
    operation_reference = serializers.UUIDField()


class ShippingSettingsSerializer(serializers.ModelSerializer):

    class Meta:
        model = ShippingSettings

        fields = [
            "id",
            "is_enabled",
            "shipping_charge",
            "free_shipping_enabled",
            "free_shipping_min_amount",
            "updated_at",
        ]
