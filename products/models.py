from django.db import models
from django.db.models import Q, F
from django.core.validators import MinValueValidator, MaxValueValidator
from django.core.exceptions import ValidationError
from decimal import Decimal

from categories.models import Category
from config.public_media import PublicImageStorage


# ==========================================
# 1. PRODUCT MODEL
# ==========================================

class Product(models.Model):

    category = models.ForeignKey(
        Category,
        on_delete=models.PROTECT,
        related_name="products"
    )

    name = models.CharField(max_length=255)

    description = models.TextField(
        blank=True,
        null=True
    )

    material = models.CharField(
        max_length=100,
        blank=True,
        null=True
    )

    weight = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        blank=True,
        null=True,
        validators=[
            MinValueValidator(Decimal("0.00"))
        ]
    )

    care_instructions = models.TextField(
        blank=True,
        null=True
    )

    is_anti_tarnish = models.BooleanField(default=True)

    is_featured = models.BooleanField(default=False)

    is_new_arrival = models.BooleanField(default=False)

    is_active = models.BooleanField(default=False)

    is_deleted = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "products"
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return self.name


# ==========================================
# 2. PRODUCT IMAGE MODEL
# ==========================================

class PublicImageCleanup(models.Model):
    """Durable cleanup queue for managed public assets only."""
    name = models.CharField(max_length=255, unique=True)
    status = models.CharField(max_length=16, default="pending")
    last_error = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class ProductImage(models.Model):

    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="images"
    )

    variant = models.ForeignKey(
        "ProductVariant",
        on_delete=models.CASCADE,
        related_name="images",
        blank=True,
        null=True
    )

    image = models.ImageField(
        upload_to="products/",
        max_length=255,
        storage=PublicImageStorage("products"),
    )

    is_primary = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:

        db_table = "product_images"

        ordering = ["-is_primary", "id"]

        constraints = [

            # Only one primary common image per product

            models.UniqueConstraint(
                fields=["product"],
                condition=Q(
                    is_primary=True,
                    variant__isnull=True
                ),
                name="unique_primary_common_product_image"
            ),

            # Only one primary image per colour variant

            models.UniqueConstraint(
                fields=["variant"],
                condition=Q(
                    is_primary=True,
                    variant__isnull=False
                ),
                name="unique_primary_image_per_variant"
            )

        ]

    def clean(self):

        super().clean()

        # Ensure the selected variant belongs
        # to the same product

        if self.variant_id and self.product_id:

            if self.variant.product_id != self.product_id:

                raise ValidationError({
                    "variant": (
                        "The selected colour variant "
                        "must belong to this product."
                    )
                })

    def __str__(self):

        if self.variant_id:

            return (
                f"{self.product.name} - "
                f"{self.variant.colour} - Image"
            )

        return f"{self.product.name} - Common Image"


# ==========================================
# 3. PRODUCT VARIANT MODEL
# ==========================================

class ProductVariant(models.Model):

    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="variants"
    )

    colour = models.CharField(max_length=100)

    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[
            MinValueValidator(Decimal("0.01"))
        ]
    )

    discount_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        blank=True,
        null=True,
        validators=[
            MinValueValidator(Decimal("0.01"))
        ]
    )

    stock = models.PositiveIntegerField(default=0)

    low_stock_threshold = models.PositiveIntegerField(
        default=5
    )

    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:

        db_table = "product_variants"

        ordering = ["id"]

        constraints = [

            models.UniqueConstraint(
                fields=["product", "colour"],
                name="unique_colour_per_product"
            ),

            models.CheckConstraint(
                condition=Q(price__gt=0),
                name="product_variant_positive_price"
            ),

            models.CheckConstraint(
                condition=(
                    Q(discount_price__isnull=True) |
                    (
                        Q(discount_price__gt=0) &
                        Q(discount_price__lt=F("price"))
                    )
                ),
                name="valid_product_discount_price"
            )

        ]

    @property
    def selling_price(self):

        if self.discount_price is not None:
            return self.discount_price

        return self.price

    @property
    def is_in_stock(self):

        return self.stock > 0

    @property
    def is_low_stock(self):

        return 0 < self.stock <= self.low_stock_threshold

    def __str__(self):

        return f"{self.product.name} - {self.colour}"


class StockMovement(models.Model):
    """Append-only ledger of physical stock and reservation changes."""

    MOVEMENT_TYPES = [
        ("opening", "Opening Balance"),
        ("adjustment", "Inventory Setting Updated"),
        ("addition", "Stock Added"),
        ("reduction", "Stock Reduced"),
        ("deduction", "Order Deduction"),
        ("restoration", "Stock Restored"),
        ("reservation", "Stock Reserved"),
        ("reservation_release", "Reservation Released"),
        ("reservation_deduction", "Reserved Stock Dispatched"),
    ]

    variant = models.ForeignKey(
        ProductVariant, on_delete=models.PROTECT, related_name="stock_movements"
    )
    previous_quantity = models.PositiveIntegerField()
    changed_quantity = models.IntegerField()
    updated_quantity = models.PositiveIntegerField()
    reserved_quantity_delta = models.IntegerField(default=0)
    movement_type = models.CharField(max_length=30, choices=MOVEMENT_TYPES)
    reason = models.CharField(max_length=500)
    administrator = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, null=True, blank=True,
        related_name="stock_movements"
    )
    order = models.ForeignKey(
        "orders.Order", on_delete=models.PROTECT, null=True, blank=True,
        related_name="stock_movements"
    )
    return_request = models.ForeignKey(
        "orders.ReturnRequest", on_delete=models.PROTECT, null=True, blank=True,
        related_name="stock_movements"
    )
    operation_reference = models.CharField(max_length=255, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "stock_movements"
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(updated_quantity__gte=0), name="stock_movement_quantity_nonnegative"),
            models.CheckConstraint(condition=models.Q(previous_quantity__gte=0), name="stock_movement_previous_nonnegative"),
            models.CheckConstraint(condition=models.Q(changed_quantity=models.F("updated_quantity") - models.F("previous_quantity")),
                                   name="stock_movement_delta_matches"),
        ]


# ==========================================
# 5. PRODUCT REVIEW MODEL
# ==========================================

class ProductReview(models.Model):

    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("approved", "Approved"),
        ("rejected", "Rejected"),
    ]

    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="product_reviews"
    )

    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name="reviews"
    )

    order_item = models.ForeignKey(
        "orders.OrderItem",
        on_delete=models.PROTECT,
        related_name="reviews"
    )

    rating = models.PositiveSmallIntegerField(
        validators=[
            MinValueValidator(1),
            MaxValueValidator(5)
        ]
    )

    comment = models.TextField(
        max_length=1000,
        blank=True,
        default=""
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="pending"
    )

    created_at = models.DateTimeField(
        auto_now_add=True
    )

    updated_at = models.DateTimeField(
        auto_now=True
    )

    class Meta:

        db_table = "product_reviews"

        ordering = ["-created_at", "-id"]

        constraints = [

            models.UniqueConstraint(
                fields=["user", "product"],
                name="unique_customer_product_review"
            ),

            models.CheckConstraint(
                condition=Q(
                    rating__gte=1,
                    rating__lte=5
                ),
                name="valid_product_review_rating"
            ),

            models.CheckConstraint(
                condition=Q(
                    status__in=[
                        "pending",
                        "approved",
                        "rejected"
                    ]
                ),
                name="valid_product_review_status"
            ),

        ]

    def __str__(self):

        return (
            f"{self.product.name} - "
            f"{self.rating}/5 - "
            f"{self.user.email}"
        )
