from django.db import models


class Shipment(models.Model):

    SHIPMENT_TYPE = [
        ("forward", "Forward Shipment"),
        ("reverse", "Return Pickup"),
        ("exchange", "Exchange Shipment"),
    ]

    SHIPMENT_STATUS = [
        ("pending", "Pending"),
        ("created", "Shipment Created"),
        ("pickup_scheduled", "Pickup Scheduled"),
        ("picked_up", "Picked Up"),
        ("in_transit", "In Transit"),
        ("out_for_delivery", "Out for Delivery"),
        ("delivered", "Delivered"),
        ("failed", "Delivery Failed"),
        ("cancelled", "Cancelled"),
        ("returned", "Returned to Origin"),
    ]

    order = models.ForeignKey(
        "orders.Order",
        on_delete=models.PROTECT,
        related_name="shipments"
    )

    return_request = models.ForeignKey(
        "orders.ReturnRequest",
        on_delete=models.PROTECT,
        related_name="shipments",
        null=True,
        blank=True
    )

    shipment_type = models.CharField(
        max_length=20,
        choices=SHIPMENT_TYPE,
        default="forward"
    )

    provider = models.CharField(
        max_length=50,
        default="shippo"
    )

    is_test = models.BooleanField(
        default=True
    )

    provider_shipment_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        unique=True
    )

    provider_transaction_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        unique=True
    )

    tracking_number = models.CharField(
        max_length=255,
        blank=True,
        default=""
    )

    carrier_name = models.CharField(
        max_length=100,
        blank=True,
        default=""
    )

    tracking_url = models.URLField(
        max_length=1000,
        blank=True,
        default=""
    )

    label_url = models.URLField(
        max_length=2000,
        blank=True,
        default=""
    )

    status = models.CharField(
        max_length=30,
        choices=SHIPMENT_STATUS,
        default="pending"
    )

    estimated_delivery = models.DateTimeField(
        null=True,
        blank=True
    )

    shipping_charge = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True
    )

    currency = models.CharField(
        max_length=3,
        blank=True,
        default=""
    )

    delivered_at = models.DateTimeField(
        null=True,
        blank=True
    )

    last_synced_at = models.DateTimeField(
        null=True,
        blank=True
    )

    sync_lock_until = models.DateTimeField(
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
        db_table = "shipments"
        ordering = ["-created_at", "-id"]

        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        shipment_type="forward",
                        return_request__isnull=True
                    )
                    | models.Q(
                        shipment_type__in=[
                            "reverse",
                            "exchange"
                        ],
                        return_request__isnull=False
                    )
                ),
                name="valid_shipment_return_link"
            )
        ]

    def __str__(self):
        return (
            f"{self.order.order_number} - "
            f"{self.shipment_type}"
        )


class ShipmentTracking(models.Model):

    shipment = models.ForeignKey(
        Shipment,
        on_delete=models.CASCADE,
        related_name="tracking_history"
    )

    status = models.CharField(
        max_length=50
    )

    description = models.TextField(
        blank=True,
        default=""
    )

    location = models.CharField(
        max_length=255,
        blank=True,
        default=""
    )

    event_key = models.CharField(
        max_length=255,
        unique=True
    )

    event_at = models.DateTimeField(
        null=True,
        blank=True
    )

    created_at = models.DateTimeField(
        auto_now_add=True
    )

    class Meta:
        db_table = "shipment_tracking"
        ordering = ["event_at", "id"]

    def __str__(self):
        return (
            f"{self.shipment_id} - "
            f"{self.status}"
        )
