
from django.db import models
from django.db.models.functions import Lower


class Coupon(models.Model):

    DISCOUNT_TYPE = [
        ("percentage", "Percentage"),
        ("fixed", "Fixed"),
    ]

    CUSTOMER_TYPE = [
    ("all", "All Customers"),
    ("new", "New Customers"),
    ("returning", "Returning Customers"),
]

    code = models.CharField(
        max_length=100,
        unique=True
    )

    description = models.TextField(
        null=True,
        blank=True
    )

    discount_type = models.CharField(
        max_length=20,
        choices=DISCOUNT_TYPE
    )

    discount_value = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    min_order_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0
    )

    max_discount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True
    )

    usage_limit = models.PositiveIntegerField(
        null=True,
        blank=True
    )

    used_count = models.PositiveIntegerField(default=0)

    customer_type = models.CharField(
    max_length=20,
    choices=CUSTOMER_TYPE,
    default="all"
    )

    per_user_limit = models.PositiveIntegerField(
    default=1
    )

    start_date = models.DateTimeField(
        null=True,
        blank=True
    )

    expiry_date = models.DateTimeField(
        null=True,
        blank=True
    )

    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "coupons"
        constraints = [
            models.UniqueConstraint(Lower("code"), name="coupon_code_case_insensitive_unique"),
        ]

    def save(self, *args, **kwargs):
        self.code = (self.code or "").strip().upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.code


class CouponUsage(models.Model):
    STATUS = [("reserved", "Reserved"), ("redeemed", "Redeemed"), ("released", "Released")]

    coupon = models.ForeignKey(Coupon, on_delete=models.PROTECT, related_name="usages")
    user = models.ForeignKey("accounts.User", on_delete=models.PROTECT, related_name="coupon_usages")
    order = models.OneToOneField("orders.Order", on_delete=models.PROTECT, related_name="coupon_usage")
    status = models.CharField(max_length=12, choices=STATUS)
    reserved_until = models.DateTimeField(null=True, blank=True)
    redeemed_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "coupon_usages"
        ordering = ["-created_at", "-id"]
