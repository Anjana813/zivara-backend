from rest_framework import serializers

from .models import Wishlist, WishlistItem

from products.serializers import CustomerProductListSerializer


# ==========================================
# 1. ADD TO WISHLIST SERIALIZER
# ==========================================

class AddToWishlistSerializer(serializers.Serializer):

    product_id = serializers.IntegerField(
        min_value=1
    )


# ==========================================
# 2. WISHLIST ITEM SERIALIZER
# ==========================================

class WishlistItemSerializer(serializers.ModelSerializer):

    product_id = serializers.IntegerField(
        read_only=True
    )

    product_name = serializers.CharField(
        source="product.name",
        read_only=True
    )

    category_name = serializers.CharField(
        source="product.category.name",
        read_only=True
    )

    product_image = serializers.SerializerMethodField()

    price = serializers.SerializerMethodField()

    discount_price = serializers.SerializerMethodField()

    selling_price = serializers.SerializerMethodField()

    discount_percentage = serializers.SerializerMethodField()

    colours = serializers.SerializerMethodField()

    is_available = serializers.SerializerMethodField()

    availability_message = serializers.SerializerMethodField()

    class Meta:

        model = WishlistItem

        fields = [
            "id",
            "product_id",
            "product_name",
            "category_name",
            "product_image",
            "price",
            "discount_price",
            "selling_price",
            "discount_percentage",
            "colours",
            "is_available",
            "availability_message",
            "created_at",
        ]

        read_only_fields = fields

    # Reuse existing customer product serializer

    def get_product_serializer(self):

        return CustomerProductListSerializer(
            context=self.context
        )

    # Check product and category publication status

    def is_product_visible(self, obj):

        product = obj.product

        return (
            product.is_active
            and not product.is_deleted
            and product.category.is_active
            and not product.category.is_deleted
        )

    # Get product image

    def get_product_image(self, obj):

        if not self.is_product_visible(obj):
            return None

        return self.get_product_serializer().get_primary_image(
            obj.product
        )

    # Get original price

    def get_price(self, obj):

        if not self.is_product_visible(obj):
            return None

        return self.get_product_serializer().get_price(
            obj.product
        )

    # Get discount price

    def get_discount_price(self, obj):

        if not self.is_product_visible(obj):
            return None

        return self.get_product_serializer().get_discount_price(
            obj.product
        )

    # Get final selling price

    def get_selling_price(self, obj):

        if not self.is_product_visible(obj):
            return None

        return self.get_product_serializer().get_selling_price(
            obj.product
        )

    # Get discount percentage

    def get_discount_percentage(self, obj):

        if not self.is_product_visible(obj):
            return 0

        return self.get_product_serializer().get_discount_percentage(
            obj.product
        )

    # Get available colours

    def get_colours(self, obj):

        if not self.is_product_visible(obj):
            return []

        return self.get_product_serializer().get_colours(
            obj.product
        )

    # Check product availability

    def get_is_available(self, obj):

        if not self.is_product_visible(obj):
            return False

        return self.get_product_serializer().get_is_in_stock(
            obj.product
        )

    # Get availability message

    def get_availability_message(self, obj):

        if not self.is_product_visible(obj):

            return "This product is currently unavailable."

        if not self.get_is_available(obj):

            return "This product is currently out of stock."

        return ""


# ==========================================
# 3. WISHLIST SERIALIZER
# ==========================================

class WishlistSerializer(serializers.ModelSerializer):

    items = WishlistItemSerializer(
        many=True,
        read_only=True
    )

    total_items = serializers.SerializerMethodField()

    class Meta:

        model = Wishlist

        fields = [
            "id",
            "items",
            "total_items",
            "created_at",
        ]

        read_only_fields = fields

    # Calculate total wishlist items

    def get_total_items(self, obj):

        return obj.items.count()