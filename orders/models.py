from django.db import models
from config.private_media import PrivateImageStorage
from django.utils import timezone
from accounts.models import User


# ==========================================
# 1. ORDER MODEL
# ==========================================

class Order(models.Model):

    ORDER_STATUS = [
        ("pending", "Pending"),
        ("confirmed", "Confirmed"),
        ("shipped", "Shipped"),
        ("out_for_delivery", "Out for Delivery"),
        ("delivered", "Delivered"),
        ("cancelled", "Cancelled"),
        ("returned", "Returned"),
    ]

    user = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="orders"
    )

    coupon = models.ForeignKey(
        "promotions.Coupon",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="orders"
    )

    coupon_code_snapshot = models.CharField(max_length=100, blank=True, default="")

    total_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    coupon_discount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0
    )

    shipping_charge = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0
    )

    tax_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0
    )

    final_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    order_status = models.CharField(
        max_length=20,
        choices=ORDER_STATUS,
        default="pending"
    )

    cancellation_reason = models.TextField(
        null=True,
        blank=True
    )

    stock_deducted = models.BooleanField(
        default=False
    )

    # Direct purchases must not consume or alter unrelated cart lines when
    # their payment is captured. This is immutable order provenance.
    is_direct_purchase = models.BooleanField(default=False)

    idempotency_key = models.UUIDField(
        unique=True,
        null=True,
        blank=True
    )

    created_at = models.DateTimeField(
        auto_now_add=True
    )

    updated_at = models.DateTimeField(
        auto_now=True
    )

    class Meta:
        db_table = "orders"
        ordering = ["-created_at", "-id"]

    @property
    def order_number(self):
        if self.pk is None:
            return None

        return f"ZIV-{self.pk:08d}"

    def __str__(self):
        return self.order_number or "Unsaved Order"


# ==========================================
# 2. SHIPPING ADDRESS MODEL
# ==========================================

class ShippingAddress(models.Model):

    order = models.OneToOneField(
        Order,
        on_delete=models.CASCADE,
        related_name="shipping_address"
    )

    full_name = models.CharField(
        max_length=255
    )

    mobile = models.CharField(
        max_length=20
    )

    street_address = models.CharField(
        max_length=255
    )

    city = models.CharField(
        max_length=100,
        null=True,
        blank=True
    )

    state = models.CharField(
        max_length=100,
        null=True,
        blank=True
    )

    postal_code = models.CharField(
        max_length=20,
        null=True,
        blank=True
    )

    class Meta:
        db_table = "shipping_addresses"

    def __str__(self):
        return (
            f"{self.full_name} - "
            f"{self.order.order_number}"
        )


# ==========================================
# 3. ORDER ITEM MODEL
# ==========================================

class OrderItem(models.Model):

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="items"
    )

    variant = models.ForeignKey(
        "products.ProductVariant",
        on_delete=models.PROTECT,
        related_name="order_items"
    )

    product_name = models.CharField(
        max_length=255
    )

    variant_details = models.CharField(
        max_length=255,
        null=True,
        blank=True
    )

    quantity = models.PositiveIntegerField(
        default=1
    )

    unit_price = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    total_price = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    class Meta:
        db_table = "order_items"

    def __str__(self):
        return (
            f"{self.product_name} - "
            f"Qty: {self.quantity}"
        )


class ReorderRequest(models.Model):
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="reorder_requests")
    request_key = models.UUIDField(unique=True)
    cart_signature = models.CharField(max_length=64)
    result = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "order_reorder_requests"
        ordering = ["-id"]


# ==========================================
# 4. ORDER TRACKING MODEL
# ==========================================

class OrderTracking(models.Model):

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="tracking_history"
    )

    status = models.CharField(
        max_length=50
    )

    description = models.TextField(
        null=True,
        blank=True
    )

    updated_at = models.DateTimeField(
        default=timezone.now
    )

    class Meta:
        db_table = "order_tracking"
        ordering = ["-updated_at", "-id"]

    def __str__(self):
        return (
            f"{self.order.order_number} - "
            f"{self.status}"
        )


# ==========================================
# 5. RETURN REQUEST MODEL
# ==========================================

class ReturnWindowException(models.Model):
    """Staff-authorized exception to the standard deadline for one order."""

    class Kind(models.TextChoices):
        LEGAL = "legal", "Legally required"
        APPROVED = "approved", "Approved exception"

    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name="return_window_exception")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    reason = models.TextField()
    approved_by = models.ForeignKey("accounts.User", on_delete=models.PROTECT, related_name="approved_return_exceptions")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Return exception for {self.order_id}"


class ReturnRequest(models.Model):

    RETURN_STATUS = [
        ("pending", "Pending"),
        ("approved", "Approved"),
        ("pickup_scheduled", "Pickup Scheduled"),
        ("picked_up", "Picked Up"),
        ("inspected", "Inspected"),
        ("rejected", "Rejected"),
        ("refund_processing", "Refund Processing"),
        ("refund_failed", "Refund Failed"),
        ("partially_refunded", "Partially Refunded"),
        ("refunded", "Refunded"),
        ("replacement_preparing", "Replacement Preparing"),
        ("replacement_shipped", "Replacement Shipped"),
        ("replacement_delivered", "Replacement Delivered"),
        ("completed", "Completed"),
        ("cancelled", "Cancelled"),
    ]

    REFUND_STATUS = [
        ("not_initiated", "Not Initiated"),
        ("processing", "Processing"),
        ("partially_refunded", "Partially Refunded"),
        ("refunded", "Refunded"),
        ("failed", "Failed"),
        ("not_applicable", "Not Applicable"),
    ]

    PRODUCT_CONDITION = [
        ("unused", "Unused and Original"),
        ("opened", "Opened but Unused"),
        ("used_defective", "Used or Defective"),
    ]

    REFUND_METHOD = [
        ("original_payment", "Original Payment Method"),
        ("wallet", "ZIVARA Wallet"),
    ]

    RETURN_TYPE = [
    ("refund", "Return for Refund"),
    ("exchange", "Return for Exchange"),
]


    return_type = models.CharField(
    max_length=20,
    choices=RETURN_TYPE,
    default="refund"
    )

    
    order = models.OneToOneField(
        Order,
        on_delete=models.PROTECT,
        related_name="return_request"
    )

    reason = models.TextField()

    product_condition = models.CharField(
        max_length=30,
        choices=PRODUCT_CONDITION,
        null=True,
        blank=True
    )

    refund_method = models.CharField(
        max_length=30,
        choices=REFUND_METHOD,
        null=True,
        blank=True
    )

    # Estimated refund amount
    refund_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True
    )

    # Admin approved refund amount
    approved_refund_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True
    )

    # Actual refunded amount
    refunded_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True
    )

    refund_status = models.CharField(
        max_length=20,
        choices=REFUND_STATUS,
        null=True,
        blank=True
    )

    refund_transaction_id = models.CharField(
        max_length=255,
        null=True,
        blank=True
    )

    refund_initiated_at = models.DateTimeField(
        null=True,
        blank=True
    )

    refunded_at = models.DateTimeField(
        null=True,
        blank=True
    )

    declaration_accepted = models.BooleanField(
        default=False
    )

    wallet_refund_agreement = models.BooleanField(default=False)

    status = models.CharField(
        max_length=30,
        choices=RETURN_STATUS,
        default="pending"
    )

    # Return pickup information
    pickup_scheduled_at = models.DateTimeField(
        null=True,
        blank=True
    )

    picked_up_at = models.DateTimeField(
        null=True,
        blank=True
    )

    inspected_at = models.DateTimeField(
        null=True,
        blank=True
    )

    admin_response = models.TextField(
        blank=True,
        default=""
    )

    created_at = models.DateTimeField(
        auto_now_add=True
    )

    updated_at = models.DateTimeField(
        auto_now=True
    )

    class Meta:
        db_table = "return_requests"
        ordering = ["-created_at", "-id"]

        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(approved_refund_amount__isnull=True)
                    | models.Q(approved_refund_amount__gte=0)
                ),
                name="approved_refund_nonnegative"
            ),

            models.CheckConstraint(
                condition=(
                    models.Q(refunded_amount__isnull=True)
                    | models.Q(refunded_amount__gte=0)
                ),
                name="refunded_amount_nonnegative"
            ),

            models.CheckConstraint(
                condition=(
                    models.Q(refunded_amount__isnull=True)
                    | (
                        models.Q(approved_refund_amount__isnull=False)
                        & models.Q(
                            refunded_amount__lte=models.F(
                                "approved_refund_amount"
                            )
                        )
                    )
                ),
                name="refund_within_approved_amount"
            ),
        ]

    @property
    def return_number(self):

        if self.pk is None:
            return None

        return f"RET-{self.pk:08d}"

    def __str__(self):

        return self.return_number or "Unsaved Return"

# ==========================================
# 6. RETURN ITEM MODEL
# ==========================================

class ReturnItem(models.Model):

    return_request = models.ForeignKey(
        ReturnRequest,
        on_delete=models.CASCADE,
        related_name="items"
    )

    order_item = models.ForeignKey(
        OrderItem,
        on_delete=models.PROTECT,
        related_name="return_items"
    )

    quantity = models.PositiveIntegerField()

    refund_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    replacement_variant = models.ForeignKey(
        "products.ProductVariant",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="exchange_items"
    )

    replacement_colour = models.CharField(
        max_length=255,
        blank=True,
        default=""
    )

    resellable_quantity = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(
        auto_now_add=True
    )

    class Meta:
        db_table = "return_items"

        constraints = [
            models.UniqueConstraint(
                fields=[
                    "return_request",
                    "order_item"
                ],
                name="unique_return_order_item"
            ),

            models.CheckConstraint(
                condition=models.Q(quantity__gte=1),
                name="return_quantity_at_least_one"
            ),

            models.CheckConstraint(
                condition=models.Q(refund_amount__gte=0),
                name="return_item_refund_nonnegative"
            ),
        ]

    def __str__(self):
        return (
            f"{self.order_item.product_name} - "
            f"Return Qty: {self.quantity}"
        )

# ==========================================
# 7. RETURN IMAGE MODEL
# ==========================================

class ReturnImage(models.Model):

    return_request = models.ForeignKey(
        ReturnRequest,
        on_delete=models.CASCADE,
        related_name="images"
    )

    image = models.ImageField(
        upload_to="return_images/%Y/%m/",
        storage=PrivateImageStorage("return_evidence"),
    )

    created_at = models.DateTimeField(
        auto_now_add=True
    )

    class Meta:
        db_table = "return_images"

    def __str__(self):
        return (
            f"Return Image - "
            f"{self.return_request.order.order_number}"
        )

# ==========================================
# 8. RETURN TRACKING MODEL
# ==========================================

class ReturnTracking(models.Model):

    TRACKING_STATUS = [
        ("submitted", "Request Submitted"),
        ("approved", "Request Approved"),
        ("rejected", "Request Rejected"),
        ("pickup_scheduled", "Pickup Scheduled"),
        ("picked_up", "Product Picked Up"),
        ("inspected", "Product Inspected"),
        ("refund_processing", "Refund Processing"),
        ("refunded", "Refund Processed"),
        ("refund_failed", "Refund Failed"),
        ("partially_refunded", "Partially Refunded"),
        ("completed", "Return Completed"),
        ("replacement_preparing", "Preparing Replacement"),
("replacement_shipped", "Replacement Shipped"),
("replacement_delivered", "Replacement Delivered"),
    ]

    return_request = models.ForeignKey(
        ReturnRequest,
        on_delete=models.CASCADE,
        related_name="tracking_history"
    )

    status = models.CharField(
        max_length=30,
        choices=TRACKING_STATUS
    )

    description = models.TextField(
        blank=True,
        default=""
    )

    created_at = models.DateTimeField(
        auto_now_add=True
    )

    class Meta:
        db_table = "return_tracking"
        ordering = ["created_at", "id"]

    def __str__(self):

        return (
            f"{self.return_request.return_number} - "
            f"{self.get_status_display()}"
        )
