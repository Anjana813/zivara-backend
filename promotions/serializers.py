import re

from django.utils import timezone
from rest_framework import serializers

from .models import Coupon


class CouponAdminSerializer(serializers.ModelSerializer):
    reserved_count = serializers.IntegerField(read_only=True, default=0)
    remaining_uses = serializers.SerializerMethodField()

    class Meta:
        model = Coupon
        fields = [
            "id", "code", "description", "discount_type", "discount_value",
            "min_order_amount", "max_discount", "usage_limit", "used_count",
            "customer_type", "per_user_limit", "start_date", "expiry_date",
            "is_active", "created_at", "updated_at", "reserved_count", "remaining_uses",
        ]
        read_only_fields = ["id", "used_count", "created_at", "updated_at", "reserved_count", "remaining_uses"]

    def get_remaining_uses(self, obj):
        if obj.usage_limit is None:
            return None
        return max(0, obj.usage_limit - obj.used_count - getattr(obj, "reserved_count", 0))

    def validate_code(self, value):
        code = value.strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{3,100}", code):
            raise serializers.ValidationError("Use 3–100 letters, numbers, hyphens or underscores.")
        qs = Coupon.objects.filter(code__iexact=code)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A coupon with this code already exists.")
        return code

    def validate_discount_value(self, value):
        if value <= 0:
            raise serializers.ValidationError("Discount value must be greater than zero.")
        return value

    def validate_min_order_amount(self, value):
        if value < 0:
            raise serializers.ValidationError("Minimum purchase amount cannot be negative.")
        return value

    def validate_max_discount(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError("Maximum discount must be greater than zero.")
        return value

    def validate_usage_limit(self, value):
        if value is not None and value < 1:
            raise serializers.ValidationError("Total usage limit must be at least one.")
        return value

    def validate_per_user_limit(self, value):
        if value < 1:
            raise serializers.ValidationError("Per-customer limit must be at least one.")
        return value

    def validate(self, attrs):
        discount_type = attrs.get("discount_type", getattr(self.instance, "discount_type", None))
        discount_value = attrs.get("discount_value", getattr(self.instance, "discount_value", None))
        if discount_type == "percentage" and discount_value is not None and discount_value > 100:
            raise serializers.ValidationError({"discount_value": "Percentage cannot exceed 100."})
        if discount_type == "fixed":
            attrs["max_discount"] = None
        start = attrs.get("start_date", getattr(self.instance, "start_date", None))
        expiry = attrs.get("expiry_date", getattr(self.instance, "expiry_date", None))
        if start and expiry and expiry <= start:
            raise serializers.ValidationError({"expiry_date": "Expiry must be later than the start date."})
        return attrs


class CouponPreviewInputSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=100, trim_whitespace=True, allow_blank=False)
    direct_variant_id = serializers.IntegerField(min_value=1, required=False)
    direct_quantity = serializers.IntegerField(min_value=1, max_value=20, required=False)

    def validate(self, attrs):
        has_variant = "direct_variant_id" in attrs
        has_quantity = "direct_quantity" in attrs
        if has_variant != has_quantity:
            raise serializers.ValidationError({
                "direct_purchase": "Both direct variant and quantity are required."
            })
        return attrs


class PublicCouponSerializer(serializers.ModelSerializer):
    eligible = serializers.SerializerMethodField()
    eligibility_message = serializers.SerializerMethodField()

    class Meta:
        model = Coupon
        fields = ["id", "code", "description", "discount_type", "discount_value", "min_order_amount", "max_discount", "customer_type", "start_date", "expiry_date", "eligible", "eligibility_message"]

    def _eligibility(self, obj):
        user = self.context.get("request").user
        if not user.is_authenticated:
            return False, "Sign in to check your eligibility."
        from .services import customer_has_qualifying_purchase
        has_purchase = customer_has_qualifying_purchase(user)
        if obj.customer_type == "new" and has_purchase:
            return False, "For first-time customers."
        if obj.customer_type == "returning" and not has_purchase:
            return False, "For returning customers."
        if obj.expiry_date and obj.expiry_date <= timezone.now():
            return False, "Expired."
        if obj.start_date and obj.start_date > timezone.now():
            return False, "Available soon."
        from .models import CouponUsage
        usages = CouponUsage.objects.filter(coupon=obj).exclude(status="released")
        if usages.filter(user=user).count() >= obj.per_user_limit:
            return False, "You have reached this offer's usage limit."
        reserved = CouponUsage.objects.filter(coupon=obj, status="reserved").count()
        if obj.usage_limit is not None and obj.used_count + reserved >= obj.usage_limit:
            return False, "This offer is no longer available."
        return True, "Eligible; minimum subtotal applies."

    def get_eligible(self, obj):
        return self._eligibility(obj)[0]

    def get_eligibility_message(self, obj):
        return self._eligibility(obj)[1]

