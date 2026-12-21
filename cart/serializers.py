from config.public_media import image_url as public_image_url
from decimal import Decimal

from rest_framework import serializers

from .models import Cart, CartItem
from products.inventory import get_reserved_quantity


# ==========================================
# CART QUANTITY CONFIGURATION
# ==========================================

MAX_CART_QUANTITY = 20


# ==========================================
# 1. ADD TO CART SERIALIZER
# ==========================================

class AddToCartSerializer(serializers.Serializer):

    variant_id = serializers.IntegerField(
        min_value=1
    )

    quantity = serializers.IntegerField(
        min_value=1,
        max_value=MAX_CART_QUANTITY,
        default=1,
        error_messages={
            "max_value": (
                f"You can add a maximum of "
                f"{MAX_CART_QUANTITY} items per colour."
            )
        }
    )


# ==========================================
# 2. UPDATE CART ITEM SERIALIZER
# ==========================================

class UpdateCartItemSerializer(serializers.Serializer):

    quantity = serializers.IntegerField(
        min_value=1,
        max_value=MAX_CART_QUANTITY,
        error_messages={
            "max_value": (
                f"You can add a maximum of "
                f"{MAX_CART_QUANTITY} items per colour."
            )
        }
    )


# ==========================================
# 3. CART ITEM SERIALIZER
# ==========================================

class CartItemSerializer(serializers.ModelSerializer):

    product_id = serializers.IntegerField(
        source="variant.product.id",
        read_only=True
    )

    product_name = serializers.CharField(
        source="variant.product.name",
        read_only=True
    )

    category_name = serializers.CharField(
        source="variant.product.category.name",
        read_only=True
    )

    variant_id = serializers.IntegerField(
        read_only=True
    )

    colour = serializers.CharField(
        source="variant.colour",
        read_only=True
    )

    price = serializers.DecimalField(
        source="variant.price",
        max_digits=10,
        decimal_places=2,
        read_only=True
    )

    discount_price = serializers.DecimalField(
        source="variant.discount_price",
        max_digits=10,
        decimal_places=2,
        read_only=True,
        allow_null=True
    )

    selling_price = serializers.DecimalField(
        source="variant.selling_price",
        max_digits=10,
        decimal_places=2,
        read_only=True
    )

    stock = serializers.SerializerMethodField()

    product_image = serializers.SerializerMethodField()

    is_available = serializers.SerializerMethodField()

    is_quantity_valid = serializers.SerializerMethodField()

    availability_message = serializers.SerializerMethodField()

    original_total = serializers.SerializerMethodField()

    discount_savings = serializers.SerializerMethodField()

    item_total = serializers.SerializerMethodField()


    class Meta:

        model = CartItem

        fields = [
            "id",
            "product_id",
            "product_name",
            "category_name",
            "variant_id",
            "colour",
            "product_image",
            "price",
            "discount_price",
            "selling_price",
            "quantity",
            "stock",
            "is_available",
            "is_quantity_valid",
            "availability_message",
            "original_total",
            "discount_savings",
            "item_total",
            "created_at",
            "updated_at",
        ]

        read_only_fields = fields


    # Get product image

    def _available_stock(self, variant):
        return max(0, variant.stock - get_reserved_quantity(variant.pk))

    def get_stock(self, obj):
        return self._available_stock(obj.variant)

    def get_product_image(self, obj):

        images = list(
            obj.variant.product.images.all()
        )

        variant_images = [
            image for image in images
            if image.variant_id == obj.variant_id
        ]

        common_images = [
            image for image in images
            if image.variant_id is None
        ]

        selected_images = variant_images or common_images

        if not selected_images:
            return None

        product_image = next(
            (
                image for image in selected_images
                if image.is_primary
            ),
            selected_images[0]
        )

        return public_image_url(product_image.image, self.context.get("request"))


    # Check item availability and quantity

    def get_availability_message(self, obj):

        variant = obj.variant
        product = variant.product
        category = product.category

        if product.is_deleted or not product.is_active:
            return "This product is no longer available."

        if category.is_deleted or not category.is_active:
            return "This product category is unavailable."

        if not variant.is_active:
            return "This colour is no longer available."

        available = self._available_stock(variant)
        if available <= 0:
            return "This item is out of stock."

        if obj.quantity < 1:
            return "Invalid quantity."

        if obj.quantity > MAX_CART_QUANTITY:
            return (
                f"Maximum {MAX_CART_QUANTITY} items "
                f"are allowed per colour."
            )

        if obj.quantity > available:
            return f"Only {available} items available."

        return None


    # Check whether product variant is available

    def get_is_available(self, obj):

        variant = obj.variant
        product = variant.product
        category = product.category

        return (
            product.is_active
            and not product.is_deleted
            and category.is_active
            and not category.is_deleted
            and variant.is_active
            and self._available_stock(variant) > 0
        )


    # Validate quantity using stock and cart limit

    def get_is_quantity_valid(self, obj):

        max_allowed_quantity = min(
            MAX_CART_QUANTITY,
            self._available_stock(obj.variant)
        )

        return (
            self.get_is_available(obj)
            and 1 <= obj.quantity <= max_allowed_quantity
        )


    # Calculate original total

    def get_original_total(self, obj):

        if not self.get_is_quantity_valid(obj):
            return "0.00"

        total = obj.variant.price * obj.quantity

        return format(total, ".2f")


    # Calculate discount savings

    def get_discount_savings(self, obj):

        if not self.get_is_quantity_valid(obj):
            return "0.00"

        savings = (
            obj.variant.price - obj.variant.selling_price
        ) * obj.quantity

        return format(savings, ".2f")


    # Calculate item total

    def get_item_total(self, obj):

        if not self.get_is_quantity_valid(obj):
            return "0.00"

        total = obj.variant.selling_price * obj.quantity

        return format(total, ".2f")


# ==========================================
# 4. COMPLETE CART SERIALIZER
# ==========================================

class CartSerializer(serializers.ModelSerializer):

    items = CartItemSerializer(
        many=True,
        read_only=True
    )

    total_items = serializers.SerializerMethodField()

    unique_items = serializers.SerializerMethodField()

    original_total = serializers.SerializerMethodField()

    discount_savings = serializers.SerializerMethodField()

    subtotal = serializers.SerializerMethodField()

    can_checkout = serializers.SerializerMethodField()


    class Meta:

        model = Cart

        fields = [
            "id",
            "items",
            "total_items",
            "unique_items",
            "original_total",
            "discount_savings",
            "subtotal",
            "can_checkout",
            "created_at",
            "updated_at",
        ]

        read_only_fields = fields


    # Get only valid items for price calculations

    def get_valid_items(self, obj):

        item_serializer = CartItemSerializer()

        return [
            item
            for item in obj.items.all()
            if item_serializer.get_is_quantity_valid(item)
        ]


    # Count all items present in the cart

    def get_total_items(self, obj):

        return sum(
            item.quantity
            for item in obj.items.all()
        )


    def get_unique_items(self, obj):

        return len(obj.items.all())


    # Calculate original total using valid items only

    def get_original_total(self, obj):

        total = sum(
            (
                item.variant.price * item.quantity
                for item in self.get_valid_items(obj)
            ),
            Decimal("0.00")
        )

        return format(total, ".2f")


    # Calculate discount using valid items only

    def get_discount_savings(self, obj):

        savings = sum(
            (
                (
                    item.variant.price
                    - item.variant.selling_price
                ) * item.quantity
                for item in self.get_valid_items(obj)
            ),
            Decimal("0.00")
        )

        return format(savings, ".2f")


    # Calculate subtotal using valid items only

    def get_subtotal(self, obj):

        subtotal = sum(
            (
                item.variant.selling_price * item.quantity
                for item in self.get_valid_items(obj)
            ),
            Decimal("0.00")
        )

        return format(subtotal, ".2f")


    # Allow checkout only when all items are valid

    def get_can_checkout(self, obj):

        items = list(obj.items.all())

        if not items:
            return False

        item_serializer = CartItemSerializer()

        return all(
            item_serializer.get_is_quantity_valid(item)
            for item in items
        )
