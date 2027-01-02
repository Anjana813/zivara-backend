from decimal import Decimal

from rest_framework import serializers

from categories.models import Category
from config.public_media import image_url as public_image_url

from .models import (
    Product,
    ProductImage,
    ProductVariant,
)
from .inventory import get_reserved_quantity
from .review_summary import ProductReviewSummaryListSerializer, review_summaries


def customer_available_stock(variant):
    # Customer product querysets annotate reservation totals so serializers can
    # render stock without issuing one aggregate query per variant.
    reserved = getattr(variant, "reserved_quantity", None)
    if reserved is None:
        reserved = get_reserved_quantity(variant.pk)
    return max(0, variant.stock - reserved)


# =========================================
# 1. ADMIN PRODUCT IMAGE SERIALIZER
# =========================================

class ProductImageSerializer(serializers.ModelSerializer):

    variant = serializers.PrimaryKeyRelatedField(
        queryset=ProductVariant.objects.all(),
        required=False,
        allow_null=True
    )

    colour = serializers.CharField(
        source="variant.colour",
        read_only=True,
        allow_null=True
    )

    is_common = serializers.SerializerMethodField()

    class Meta:
        model = ProductImage

        fields = [
            "id",
            "image",
            "variant",
            "colour",
            "is_common",
            "is_primary",
            "created_at",
        ]

        read_only_fields = [
            "id",
            "colour",
            "is_common",
            "created_at",
        ]

    # Check whether this is a common product image

    def get_is_common(self, obj):

        return obj.variant_id is None

    # Validate image size and format

    def validate_image(self, value):

        if value.size > 5 * 1024 * 1024:

            raise serializers.ValidationError(
                "Image size must not exceed 5 MB."
            )

        allowed_formats = ["JPEG", "PNG", "WEBP"]

        image_format = getattr(
            getattr(value, "image", None),
            "format",
            None
        )

        if image_format not in allowed_formats:

            raise serializers.ValidationError(
                "Only JPG, PNG and WEBP images are allowed."
            )

        return value

    # Validate selected colour variant

    def validate(self, attrs):

        product = self.context.get("product")

        if product is None and self.instance is not None:

            product = self.instance.product

        variant = attrs.get(
            "variant",
            getattr(self.instance, "variant", None)
        )

        # Common product images do not require a variant

        if variant is None:

            return attrs

        # Product context is required for colour images

        if product is None:

            raise serializers.ValidationError({
                "variant": (
                    "Product information is required "
                    "to assign a colour-specific image."
                )
            })

        # Ensure variant belongs to the same product

        if variant.product_id != product.id:

            raise serializers.ValidationError({
                "variant": (
                    "The selected colour variant "
                    "does not belong to this product."
                )
            })

        return attrs


# =========================================
# 2. ADMIN PRODUCT VARIANT SERIALIZER
# =========================================

class ProductVariantSerializer(serializers.ModelSerializer):

    selling_price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True
    )

    is_in_stock = serializers.BooleanField(
        read_only=True
    )

    is_low_stock = serializers.BooleanField(
        read_only=True
    )

    class Meta:
        model = ProductVariant

        fields = [
            "id",
            "colour",
            "price",
            "discount_price",
            "selling_price",
            "stock",
            "low_stock_threshold",
            "is_active",
            "is_in_stock",
            "is_low_stock",
            "created_at",
            "updated_at",
        ]

        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
        ]

    # Colour validation

    def validate_colour(self, value):

        value = " ".join(value.split())

        if not value:

            raise serializers.ValidationError(
                "Colour is required."
            )

        product = self.context.get("product")

        if product is None and self.instance:

            product = self.instance.product

        if product is not None:

            queryset = ProductVariant.objects.filter(
                product=product,
                colour__iexact=value
            )

            if self.instance:

                queryset = queryset.exclude(
                    pk=self.instance.pk
                )

            if queryset.exists():

                raise serializers.ValidationError(
                    "This colour already exists for this product."
                )

        return value

    # Price validation

    def validate_price(self, value):

        if value < Decimal("0.01"):

            raise serializers.ValidationError(
                "Price must be greater than zero."
            )

        return value

    # Discount price validation

    def validate_discount_price(self, value):

        if value is not None and value < Decimal("0.01"):

            raise serializers.ValidationError(
                "Discount price must be greater than zero."
            )

        return value

    # Stock validation

    def validate_stock(self, value):

        if value < 0:

            raise serializers.ValidationError(
                "Stock cannot be negative."
            )

        return value

    # Low stock threshold validation

    def validate_low_stock_threshold(self, value):

        if value < 0:

            raise serializers.ValidationError(
                "Low stock threshold cannot be negative."
            )

        return value

    # Combined price and discount validation

    def validate(self, attrs):

        price = attrs.get(
            "price",
            getattr(self.instance, "price", None)
        )

        discount_price = attrs.get(
            "discount_price",
            getattr(self.instance, "discount_price", None)
        )

        if (
            discount_price is not None
            and price is not None
            and discount_price >= price
        ):

            raise serializers.ValidationError({
                "discount_price":
                    "Discount price must be less than original price."
            })

        return attrs


# =========================================
# 3. ADMIN PRODUCT SERIALIZER
# =========================================

class ProductSerializer(serializers.ModelSerializer):

    category = serializers.PrimaryKeyRelatedField(
        queryset=Category.objects.filter(
            is_active=True,
            is_deleted=False
        )
    )

    category_name = serializers.CharField(
        source="category.name",
        read_only=True
    )

    images = ProductImageSerializer(
        many=True,
        read_only=True
    )

    variants = ProductVariantSerializer(
        many=True,
        read_only=True
    )

    primary_image = serializers.SerializerMethodField()

    total_stock = serializers.SerializerMethodField()

    starting_price = serializers.SerializerMethodField()

    class Meta:
        model = Product

        fields = [
            "id",
            "category",
            "category_name",
            "name",
            "description",
            "material",
            "weight",
            "care_instructions",
            "is_anti_tarnish",
            "is_featured",
            "is_new_arrival",
            "is_active",
            "is_deleted",
            "images",
            "variants",
            "primary_image",
            "total_stock",
            "starting_price",
            "created_at",
            "updated_at",
        ]

        read_only_fields = [
            "id",
            "is_deleted",
            "created_at",
            "updated_at",
        ]

    # Product name validation

    def validate_name(self, value):

        value = " ".join(value.split())

        if not value:

            raise serializers.ValidationError(
                "Product name is required."
            )

        return value

    # Weight validation

    def validate_weight(self, value):

        if value is not None and value < 0:

            raise serializers.ValidationError(
                "Weight cannot be negative."
            )

        return value

    # Category and publication validation

    def validate(self, attrs):

        category = attrs.get(
            "category",
            getattr(self.instance, "category", None)
        )

        is_active = attrs.get(
            "is_active",
            getattr(self.instance, "is_active", False)
        )

        # New products must be created as drafts

        if self.instance is None and is_active:

            raise serializers.ValidationError({
                "is_active": (
                    "Create the product as a draft first. "
                    "Add images and variants before publishing."
                )
            })

        # Validate publication requirements

        if is_active:

            if (
                category is None
                or category.is_deleted
                or not category.is_active
            ):

                raise serializers.ValidationError({
                    "category":
                        "A published product requires an active category."
                })

            product = self.instance

            if product.is_deleted:

                raise serializers.ValidationError({
                    "is_active":
                        "A deleted product cannot be published."
                })

            if not product.images.exists():

                raise serializers.ValidationError({
                    "images":
                        "Upload at least one product image before publishing."
                })

            if not product.images.filter(
                is_primary=True
            ).exists():

                raise serializers.ValidationError({
                    "images":
                        "Select a primary image before publishing."
                })

            if not product.variants.filter(
                is_active=True
            ).exists():

                raise serializers.ValidationError({
                    "variants":
                        "Add at least one active variant before publishing."
                })

        return attrs

    # Get primary product image

    def get_primary_image(self, obj):

        images = list(obj.images.all())

        common_images = [
            item for item in images
            if item.variant_id is None
        ]

        # Prefer primary common product image

        image = next(
            (
                item for item in common_images
                if item.is_primary
            ),
            None
        )

        # Fallback to another common image

        if image is None and common_images:

            image = common_images[0]

        # Fallback to a colour-specific primary image

        if image is None:

            image = next(
                (
                    item for item in images
                    if item.is_primary
                ),
                None
            )

        # Fallback to any available product image

        if image is None and images:

            image = images[0]

        if image is None or not image.image:

            return None

        return public_image_url(image.image, self.context.get("request"))

    # Calculate total stock

    def get_total_stock(self, obj):

        return sum(
            variant.stock
            for variant in obj.variants.all()
            if variant.is_active
        )

    # Calculate starting price

    def get_starting_price(self, obj):

        prices = [
            variant.selling_price
            for variant in obj.variants.all()
            if variant.is_active
        ]

        if not prices:

            return None

        return format(min(prices), ".2f")


# =========================================
# 4. CUSTOMER PRODUCT LISTING SERIALIZER
# =========================================

class CustomerProductListSerializer(serializers.ModelSerializer):

    rating_summary = serializers.SerializerMethodField()

    def get_rating_summary(self, obj):
        summaries = self.context.get("review_summaries")
        if summaries is not None and obj.pk in summaries:
            return summaries[obj.pk]
        return review_summaries([obj.pk])[obj.pk]

    category_name = serializers.CharField(
        source="category.name",
        read_only=True
    )

    primary_image = serializers.SerializerMethodField()

    price = serializers.SerializerMethodField()

    discount_price = serializers.SerializerMethodField()

    selling_price = serializers.SerializerMethodField()

    discount_percentage = serializers.SerializerMethodField()

    colours = serializers.SerializerMethodField()

    is_in_stock = serializers.SerializerMethodField()

    class Meta:
        model = Product
        list_serializer_class = ProductReviewSummaryListSerializer

        fields = [
            "id",
            "name",
            "category",
            "category_name",
            "primary_image",
            "price",
            "discount_price",
            "selling_price",
            "discount_percentage",
            "colours",
            "is_in_stock",
            "is_anti_tarnish",
            "is_featured",
            "is_new_arrival",
            "rating_summary",
        ]

        read_only_fields = fields

    # Get available colour variants

    def get_available_variants(self, obj):

        variants = getattr(
            obj,
            "available_variants",
            None
        )

        if variants is not None:

            return [variant for variant in variants
                    if variant.is_active and customer_available_stock(variant) > 0]

        return [
            variant
            for variant in obj.variants.all()
            if variant.is_active and customer_available_stock(variant) > 0
        ]

    # Get the lowest-priced available variant

    def get_cheapest_variant(self, obj):

        variants = self.get_available_variants(obj)

        if not variants:

            return None

        return min(
            variants,
            key=lambda variant: (
                variant.selling_price,
                variant.id
            )
        )

    # Get primary image

    def get_primary_image(self, obj):

        images = list(obj.images.all())

        image = next(
            (
                item for item in images
                if item.is_primary
            ),
            None
        )

        if image is None and images:

            image = images[0]

        if image is None or not image.image:

            return None

        return public_image_url(image.image, self.context.get("request"))

    # Get original price

    def get_price(self, obj):

        variant = self.get_cheapest_variant(obj)

        if variant is None:

            return None

        return format(variant.price, ".2f")

    # Get discount price

    def get_discount_price(self, obj):

        variant = self.get_cheapest_variant(obj)

        if (
            variant is None
            or variant.discount_price is None
        ):

            return None

        return format(
            variant.discount_price,
            ".2f"
        )

    # Get final selling price

    def get_selling_price(self, obj):

        variant = self.get_cheapest_variant(obj)

        if variant is None:

            return None

        return format(
            variant.selling_price,
            ".2f"
        )

    # Calculate discount percentage

    def get_discount_percentage(self, obj):

        variant = self.get_cheapest_variant(obj)

        if (
            variant is None
            or variant.discount_price is None
            or variant.price <= 0
        ):

            return 0

        discount = (
            (variant.price - variant.discount_price)
            / variant.price
        ) * 100

        return round(discount)

    # Get available colours

    def get_colours(self, obj):

        variants = self.get_available_variants(obj)

        return [
            variant.colour
            for variant in variants
        ]

    # Check stock availability

    def get_is_in_stock(self, obj):

        return bool(
            self.get_available_variants(obj)
        )


# =========================================
# 5. CUSTOMER PRODUCT IMAGE SERIALIZER
# =========================================

class CustomerProductImageSerializer(
    serializers.ModelSerializer
):

    class Meta:
        model = ProductImage

        fields = [
            "id",
            "image",
            "variant",
            "is_primary",
        ]

        read_only_fields = fields


# =========================================
# 6. CUSTOMER PRODUCT VARIANT SERIALIZER
# =========================================

class CustomerProductVariantSerializer(
    serializers.ModelSerializer
):

    selling_price = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        read_only=True
    )

    discount_percentage = serializers.SerializerMethodField()

    stock = serializers.SerializerMethodField()

    is_in_stock = serializers.SerializerMethodField()

    is_low_stock = serializers.SerializerMethodField()

    class Meta:
        model = ProductVariant

        fields = [
            "id",
            "colour",
            "price",
            "discount_price",
            "selling_price",
            "discount_percentage",
            "stock",
            "is_in_stock",
            "is_low_stock",
        ]

        read_only_fields = fields

    # Calculate discount percentage for each colour

    def get_discount_percentage(self, obj):

        if (
            obj.discount_price is None
            or obj.price <= 0
        ):

            return 0

        discount = (
            (obj.price - obj.discount_price)
            / obj.price
        ) * 100

        return round(discount)

    def get_stock(self, obj):
        return customer_available_stock(obj)

    def get_is_in_stock(self, obj):
        return customer_available_stock(obj) > 0

    def get_is_low_stock(self, obj):
        available = customer_available_stock(obj)
        return 0 < available <= obj.low_stock_threshold


# =========================================
# 7. CUSTOMER PRODUCT DETAIL SERIALIZER
# =========================================

class CustomerProductDetailSerializer(
    CustomerProductListSerializer
):

    images = CustomerProductImageSerializer(
        many=True,
        read_only=True
    )

    variants = serializers.SerializerMethodField()

    default_variant_id = serializers.SerializerMethodField()

    class Meta:
        model = Product

        fields = [
            "id",
            "name",
            "category",
            "category_name",
            "description",
            "material",
            "weight",
            "care_instructions",
            "is_anti_tarnish",
            "is_featured",
            "is_new_arrival",
            "primary_image",
            "images",
            "variants",
            "default_variant_id",
            "price",
            "discount_price",
            "selling_price",
            "discount_percentage",
            "colours",
            "is_in_stock",
            "rating_summary",
        ]

        read_only_fields = fields

    # Get all active variants, including out-of-stock variants

    def get_active_variants(self, obj):

        variants = getattr(
            obj,
            "active_variants",
            None
        )

        if variants is not None:

            return variants

        return [
            variant
            for variant in obj.variants.all()
            if variant.is_active
        ]

    # Get only variants that are available for purchase

    def get_available_variants(self, obj):

        return [
            variant
            for variant in self.get_active_variants(obj)
            if customer_available_stock(variant) > 0
        ]

    # Serialize all active colour variants

    def get_variants(self, obj):

        variants = self.get_active_variants(obj)

        return CustomerProductVariantSerializer(
            variants,
            many=True,
            context=self.context
        ).data

    # Select the cheapest available variant by default

    def get_default_variant_id(self, obj):

        variant = self.get_cheapest_variant(obj)

        if variant is None:

            return None

        return variant.id
