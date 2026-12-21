from django.db import models
from django.db.models import Q
from django.core.validators import (
    MinValueValidator,
    MaxValueValidator,
)

from accounts.models import User


class Cart(models.Model):

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="cart"
    )

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "carts"

    def __str__(self):
        return f"{self.user.email}'s Cart"


class CartItem(models.Model):

    cart = models.ForeignKey(
        Cart,
        on_delete=models.CASCADE,
        related_name="items"
    )

    variant = models.ForeignKey(
        "products.ProductVariant",
        on_delete=models.CASCADE,
        related_name="cart_items"
    )

    quantity = models.PositiveIntegerField(
        default=1,
        validators=[
            MinValueValidator(1),
            MaxValueValidator(20)
        ]
    )

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:

        db_table = "cart_items"

        constraints = [

            models.UniqueConstraint(
                fields=["cart", "variant"],
                name="unique_variant_per_cart"
            ),

            models.CheckConstraint(
                condition=Q(quantity__gte=1),
                name="cart_item_minimum_quantity"
            ),

            models.CheckConstraint(
                condition=Q(quantity__lte=20),
                name="cart_item_maximum_quantity"
            )

        ]

    def __str__(self):
        return f"{self.variant.product.name} - Qty: {self.quantity}"