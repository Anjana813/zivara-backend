from django.db import transaction
from rest_framework import serializers

from .models import Category


# =========================================
# 1. ADMIN CATEGORY SERIALIZER
# =========================================

class CategorySerializer(serializers.ModelSerializer):

    remove_image = serializers.BooleanField(
        write_only=True,
        required=False,
        default=False
    )

    product_count = serializers.SerializerMethodField()

    class Meta:
        model = Category

        fields = [
            "id",
            "name",
            "description",
            "image",
            "remove_image",
            "product_count",
            "is_active",
            "is_deleted",
            "created_at",
            "updated_at",
        ]

        read_only_fields = [
            "id",
            "product_count",
            "is_deleted",
            "created_at",
            "updated_at",
        ]

    # Calculate product count

    def get_product_count(self, obj):

        if hasattr(obj, "product_count"):
            return obj.product_count

        return obj.products.filter(
            is_deleted=False
        ).count()

    # Category name validation

    def validate_name(self, value):

        value = value.strip()

        if not value:
            raise serializers.ValidationError(
                "Category name is required."
            )

        queryset = Category.objects.filter(
            name__iexact=value
        )

        if self.instance:
            queryset = queryset.exclude(
                pk=self.instance.pk
            )

        if queryset.exists():
            raise serializers.ValidationError(
                "A category with this name already exists."
            )

        return value

    # Image validation

    def validate_image(self, value):

        if value is None:
            return value

        # Maximum image size: 5 MB

        if value.size > 5 * 1024 * 1024:
            raise serializers.ValidationError(
                "Image size must not exceed 5 MB."
            )

        # Validate actual image format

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

    def validate(self, attrs):

        if attrs.get("remove_image") and attrs.get("image"):
            raise serializers.ValidationError({
                "image": "Upload or remove an image, not both."
            })

        return attrs

    # Create category

    def create(self, validated_data):

        validated_data.pop("remove_image", False)

        return super().create(validated_data)

    # Update category

    @transaction.atomic
    def update(self, instance, validated_data):

        remove_image = validated_data.pop(
            "remove_image", False
        )

        instance = Category.objects.select_for_update().get(
            pk=instance.pk
        )

        old_image_name = (
            instance.image.name if instance.image else None
        )

        storage = instance.image.storage

        if remove_image:
            validated_data["image"] = None

        instance = super().update(
            instance,
            validated_data
        )

        new_image_name = (
            instance.image.name if instance.image else None
        )

        # Delete old image after successful database update

        if old_image_name and old_image_name != new_image_name:

            transaction.on_commit(
                lambda: storage.delete(old_image_name),
                robust=True
            )

        return instance


# =========================================
# 2. CUSTOMER CATEGORY SERIALIZER
# =========================================

class CustomerCategorySerializer(serializers.ModelSerializer):

    class Meta:
        model = Category

        fields = [
            "id",
            "name",
            "description",
            "image",
        ]

        read_only_fields = fields