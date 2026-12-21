from django.db import models
from django.core.validators import MinValueValidator
from decimal import Decimal


class ShippingSettings(models.Model):

    is_enabled = models.BooleanField(default=True)

    shipping_charge = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=50,
        validators=[MinValueValidator(Decimal("0.00"))]
    )

    free_shipping_enabled = models.BooleanField(
        default=True
    )

    free_shipping_min_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=999,
        validators=[MinValueValidator(Decimal("0.00"))]
    )

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(id=1),
                name="single_shipping_settings"
            ),
            models.CheckConstraint(
                condition=models.Q(shipping_charge__gte=0),
                name="non_negative_shipping_charge"
            ),
            models.CheckConstraint(
                condition=models.Q(free_shipping_min_amount__gte=0),
                name="non_negative_free_shipping_amount"
            ),
        ]

    def __str__(self):
        return "Shipping Settings"