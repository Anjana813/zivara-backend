from rest_framework import serializers


# ==========================================
# 1. CREATE ONLINE PAYMENT
# ==========================================

class DirectPurchaseInputSerializer(serializers.Serializer):
    variant_id = serializers.IntegerField(min_value=1)
    quantity = serializers.IntegerField(min_value=1, max_value=20)


class CreateOnlinePaymentSerializer(serializers.Serializer):

    address_id = serializers.IntegerField(
        min_value=1,
        required=True
    )

    idempotency_key = serializers.UUIDField(
        required=True
    )

    coupon_code = serializers.CharField(required=False, allow_blank=True, max_length=100, trim_whitespace=True)
    wallet_amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0, required=False, default=0)
    direct_purchase = DirectPurchaseInputSerializer(required=False)


# ==========================================
# 2. VERIFY ONLINE PAYMENT
# ==========================================

class VerifyOnlinePaymentSerializer(serializers.Serializer):

    order_id = serializers.IntegerField(
        min_value=1,
        required=True
    )

    razorpay_order_id = serializers.CharField(
        max_length=255,
        required=True
    )

    razorpay_payment_id = serializers.CharField(
        max_length=255,
        required=True
    )

    razorpay_signature = serializers.RegexField(
        regex=r"^[a-fA-F0-9]{64}$",
        required=True
    )


# ==========================================
# 3. CANCEL ONLINE PAYMENT
# ==========================================

class CancelOnlinePaymentSerializer(serializers.Serializer):

    idempotency_key = serializers.UUIDField(
        required=True
    )
    confirm_cancel = serializers.BooleanField(required=True)

    def validate_confirm_cancel(self, value):
        if not value:
            raise serializers.ValidationError("Confirm cancellation of the order.")
        return value


class RetryOnlinePaymentSerializer(serializers.Serializer):
    order_id = serializers.IntegerField(min_value=1)
    retry_token = serializers.UUIDField()
