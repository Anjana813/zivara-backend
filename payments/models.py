from django.db import models
from orders.models import Order


# ==========================================
# 1. PAYMENT MODEL
# ==========================================

class Payment(models.Model):

    PAYMENT_METHOD = [
        ("COD", "Cash on Delivery"),
        ("Online", "Online Payment"),
        ("Wallet", "ZIVARA Wallet"),
    ]

    PAYMENT_STATUS = [
        ("pending", "Pending"),
        ("paid", "Paid"),
        ("failed", "Failed"),
        ("cancelled", "Cancelled"),
        ("refund_pending", "Refund Pending"),
        ("refund_failed", "Refund Failed"),
        ("refunded", "Refunded"),
        ("partially_refunded", "Partially Refunded"),
    ]

    order = models.ForeignKey(
        Order,
        on_delete=models.PROTECT,
        related_name="payments"
    )

    payment_method = models.CharField(
        max_length=20,
        choices=PAYMENT_METHOD,
        null=True,
        blank=True
    )

    payment_status = models.CharField(
        max_length=20,
        choices=PAYMENT_STATUS,
        default="pending"
    )

    transaction_id = models.CharField(
        max_length=255,
        null=True,
        blank=True
    )

    cash_collection_reference = models.CharField(max_length=128, unique=True, null=True, blank=True)
    cash_collected_at = models.DateTimeField(null=True, blank=True)
    cash_collected_by = models.ForeignKey("accounts.User", on_delete=models.PROTECT, null=True, blank=True, related_name="verified_cash_collections")

    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    # ======================================
    # RAZORPAY DETAILS
    # ======================================

    razorpay_order_id = models.CharField(
        max_length=255,
        unique=True,
        null=True,
        blank=True
    )

    razorpay_payment_id = models.CharField(
        max_length=255,
        unique=True,
        null=True,
        blank=True
    )

    razorpay_refund_id = models.CharField(
        max_length=255,
        unique=True,
        null=True,
        blank=True
    )

    # ======================================
    # PAYMENT TIMESTAMPS
    # ======================================

    paid_at = models.DateTimeField(
        null=True,
        blank=True
    )

    retry_token = models.UUIDField(null=True, blank=True)
    retry_expires_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(
        auto_now_add=True
    )

    updated_at = models.DateTimeField(
        auto_now=True
    )

    class Meta:
        db_table = "payments"
        ordering = ["-created_at", "-id"]
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0), name="payment_amount_positive")]

    def __str__(self):
        return (
            f"Payment #{self.id} - "
            f"{self.payment_status}"
        )


class GatewayPaymentAttempt(models.Model):
    STATUS = [("failed", "Failed"), ("captured", "Captured"), ("duplicate", "Requires reconciliation")]
    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="gateway_attempts")
    gateway_payment_id = models.CharField(max_length=255, unique=True)
    status = models.CharField(max_length=20, choices=STATUS)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    verified_order_id = models.CharField(max_length=255, blank=True, default="")
    verified_currency = models.CharField(max_length=3, blank=True, default="")
    verified_at = models.DateTimeField(null=True, blank=True)
    verification_source = models.CharField(max_length=20, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "gateway_payment_attempts"
        ordering = ["-created_at", "-id"]
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0), name="gateway_attempt_amount_positive")]


class ReturnRefundBatch(models.Model):
    STATUS = [
        ("processing", "Processing"),
        ("partially_refunded", "Partially refunded"),
        ("successful", "Successful"),
        ("failed", "Failed"),
        ("uncertain", "Requires reconciliation"),
    ]

    return_request = models.ForeignKey("orders.ReturnRequest", on_delete=models.PROTECT, related_name="refund_batches")
    administrator = models.ForeignKey("accounts.User", on_delete=models.PROTECT, null=True, blank=True, related_name="initiated_return_refund_batches")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    operation_reference = models.UUIDField(unique=True)
    status = models.CharField(max_length=20, choices=STATUS, default="processing")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "return_refund_batches"
        ordering = ["-created_at", "-id"]
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0), name="return_refund_batch_amount_positive")]


class ReturnRefundPortion(models.Model):
    STATUS = [
        ("processing", "Processing"), ("successful", "Successful"),
        ("failed", "Failed"), ("uncertain", "Requires reconciliation"),
    ]
    batch = models.ForeignKey(ReturnRefundBatch, on_delete=models.PROTECT, related_name="portions")
    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="return_refund_portions")
    source = models.CharField(max_length=20, choices=Payment.PAYMENT_METHOD)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=20, choices=STATUS, default="processing")
    operation_reference = models.CharField(max_length=128, unique=True)
    wallet_transaction_reference = models.CharField(max_length=128, blank=True, default="")
    response_message = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "return_refund_portions"
        ordering = ["created_at", "id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="return_refund_portion_amount_positive"),
            models.UniqueConstraint(fields=["batch", "payment"], name="return_refund_portion_source_once"),
        ]


class RefundAttempt(models.Model):
    STATUS = [
        ("processing", "Processing"),
        ("successful", "Successful"),
        ("failed", "Failed"),
        ("uncertain", "Requires Reconciliation"),
    ]

    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="refund_attempts")
    return_request = models.ForeignKey("orders.ReturnRequest", on_delete=models.PROTECT, related_name="refund_attempts")
    portion = models.ForeignKey(ReturnRefundPortion, on_delete=models.PROTECT, null=True, blank=True, related_name="gateway_attempts")
    administrator = models.ForeignKey("accounts.User", on_delete=models.PROTECT, null=True, blank=True, related_name="initiated_refund_attempts")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=20, choices=STATUS, default="processing")
    receipt = models.CharField(max_length=40, unique=True)
    operation_reference = models.UUIDField(unique=True)
    gateway_refund_id = models.CharField(max_length=255, unique=True, null=True, blank=True)
    gateway_status = models.CharField(max_length=30, blank=True, default="")
    response_message = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "refund_attempts"
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="refund_attempt_amount_positive"),
        ]
