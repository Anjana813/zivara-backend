from decimal import Decimal, InvalidOperation
from uuid import uuid4

from django.db import transaction
from django.db.models import (
    Count,
    Q,
    F,
    Min,
    Case,
    When,
    DecimalField,
    Exists,
    OuterRef,
    Subquery,
    Prefetch,
    Sum,
    IntegerField,
    Value,
)
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404

from rest_framework import generics, status, filters
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny

from accounts.permissions import IsAdminUser
from categories.models import Category

from .models import (
    Product,
    ProductVariant,
    ProductImage,
    StockMovement,
)
from .inventory import record_stock_change

from .serializers import (
    ProductSerializer,
    ProductVariantSerializer,
    ProductImageSerializer,
    CustomerProductListSerializer,
    CustomerProductDetailSerializer,
)

from .pagination import ProductPagination


# =========================================
# 1. ADMIN PRODUCT LIST AND CREATE
# =========================================

class ProductListCreateView(generics.ListCreateAPIView):

    serializer_class = ProductSerializer
    permission_classes = [IsAdminUser]
    pagination_class = ProductPagination

    filter_backends = [filters.SearchFilter]

    search_fields = [
        "name",
        "description",
        "category__name",
        "material",
        "variants__colour",
    ]

    def get_queryset(self):

        queryset = Product.objects.filter(
            is_deleted=False
        ).select_related(
            "category"
        ).prefetch_related(
            "images__variant",
            "variants"
        )

        # Category filter

        category = self.request.query_params.get("category")

        if category is not None:

            if (
                not category.isascii()
                or not category.isdigit()
                or len(category) > 19
            ):

                raise ValidationError({
                    "category": "Invalid category ID."
                })

            category_id = int(category)

            if not 0 < category_id <= 9223372036854775807:

                raise ValidationError({
                    "category": "Invalid category ID."
                })

            queryset = queryset.filter(
                category_id=category_id
            )

        # Status filter

        is_active = self.request.query_params.get("is_active")

        if is_active is not None:

            is_active = is_active.lower()

            if is_active not in ["true", "false"]:

                raise ValidationError({
                    "is_active": "Use true or false."
                })

            queryset = queryset.filter(
                is_active=(is_active == "true")
            )

        # Calculate starting price

        active_variant_prices = (
            ProductVariant.objects.filter(
                product_id=OuterRef("pk"),
                is_active=True
            ).order_by().values(
                "product_id"
            ).annotate(
                minimum_price=Min(
                    Case(
                        When(
                            discount_price__isnull=False,
                            then=F("discount_price")
                        ),
                        default=F("price"),
                        output_field=DecimalField(
                            max_digits=10,
                            decimal_places=2
                        )
                    )
                )
            ).values("minimum_price")[:1]
        )

        queryset = queryset.annotate(
            calculated_starting_price=Subquery(
                active_variant_prices,
                output_field=DecimalField(
                    max_digits=10,
                    decimal_places=2
                )
            )
        )

        # Sorting

        ordering = self.request.query_params.get(
            "ordering",
            "-created_at"
        )

        ordering_options = {

            "-created_at": ["-created_at", "-id"],

            "created_at": ["created_at", "id"],

            "name": ["name", "id"],

            "-name": ["-name", "-id"],

            "starting_price": [
                F("calculated_starting_price").asc(
                    nulls_last=True
                ),
                "id"
            ],

            "-starting_price": [
                F("calculated_starting_price").desc(
                    nulls_last=True
                ),
                "-id"
            ],
        }

        if ordering not in ordering_options:

            raise ValidationError({
                "ordering": "Invalid sorting option."
            })

        return queryset.order_by(
            *ordering_options[ordering]
        )

    @transaction.atomic
    def perform_create(self, serializer):

        selected_category = serializer.validated_data[
            "category"
        ]

        category = Category.objects.select_for_update().filter(
            pk=selected_category.pk,
            is_active=True,
            is_deleted=False
        ).first()

        if category is None:

            raise ValidationError({
                "category": "Please select an active category."
            })

        serializer.save(
            category=category,
            is_active=False
        )


# =========================================
# 2. ADMIN PRODUCT DETAIL, UPDATE AND DELETE
# =========================================

class ProductDetailView(
    generics.RetrieveUpdateDestroyAPIView
):

    serializer_class = ProductSerializer
    permission_classes = [IsAdminUser]

    def get_queryset(self):

        return Product.objects.filter(
            is_deleted=False
        ).select_related(
            "category"
        ).prefetch_related(
            "images__variant",
            "variants"
        )

    @transaction.atomic
    def update(self, request, *args, **kwargs):

        get_object_or_404(
            Product.objects.select_for_update(),
            pk=self.kwargs["pk"],
            is_deleted=False
        )

        return super().update(
            request, *args, **kwargs
        )

    @transaction.atomic
    def perform_update(self, serializer):

        product = serializer.instance

        selected_category = serializer.validated_data.get(
            "category",
            product.category
        )

        category = Category.objects.select_for_update().filter(
            pk=selected_category.pk,
            is_deleted=False
        ).first()

        if category is None:

            raise ValidationError({
                "category": "This category is no longer available."
            })

        is_active = serializer.validated_data.get(
            "is_active",
            product.is_active
        )

        category_changed = (
            category.pk != product.category_id
        )

        if not category.is_active and (
            is_active or category_changed
        ):

            raise ValidationError({
                "category": "Please select an active category."
            })

        serializer.save(category=category)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):

        product = get_object_or_404(
            Product.objects.select_for_update(),
            pk=self.kwargs["pk"],
            is_deleted=False
        )

        product.is_deleted = True
        product.is_active = False

        product.save(
            update_fields=[
                "is_deleted",
                "is_active",
                "updated_at",
            ]
        )

        return Response(
            {
                "message": "Product deleted successfully."
            },
            status=status.HTTP_200_OK
        )


# =========================================
# 3. PRODUCT VARIANT LIST AND CREATE
# =========================================

class ProductVariantListCreateView(
    generics.ListCreateAPIView
):

    serializer_class = ProductVariantSerializer
    permission_classes = [IsAdminUser]
    pagination_class = None

    def get_product(self):

        return get_object_or_404(
            Product,
            pk=self.kwargs["product_id"],
            is_deleted=False
        )

    def get_queryset(self):

        return ProductVariant.objects.filter(
            product=self.get_product()
        ).order_by("id")

    def get_serializer_context(self):

        context = super().get_serializer_context()

        context["product"] = self.get_product()

        return context

    @transaction.atomic
    def create(self, request, *args, **kwargs):

        product = get_object_or_404(
            Product.objects.select_for_update(),
            pk=self.kwargs["product_id"],
            is_deleted=False
        )

        serializer = self.get_serializer(
            data=request.data
        )

        serializer.is_valid(
            raise_exception=True
        )

        variant = serializer.save(product=product)
        record_stock_change(
            variant=variant, previous=0, updated=variant.stock,
            reference=f"variant:{variant.pk}:opening",
            kind="opening", reason="Initial variant stock.",
            administrator=request.user,
        )

        return Response(
            serializer.data,
            status=status.HTTP_201_CREATED
        )


# =========================================
# 4. PRODUCT VARIANT DETAIL AND UPDATE
# =========================================

class ProductVariantDetailView(
    generics.RetrieveUpdateDestroyAPIView
):

    serializer_class = ProductVariantSerializer
    permission_classes = [IsAdminUser]

    def get_queryset(self):

        return ProductVariant.objects.filter(
            product_id=self.kwargs["product_id"],
            product__is_deleted=False
        )

    @transaction.atomic
    def update(self, request, *args, **kwargs):

        product = get_object_or_404(
            Product.objects.select_for_update(),
            pk=self.kwargs["product_id"],
            is_deleted=False
        )

        variant = get_object_or_404(
            ProductVariant.objects.select_for_update(),
            pk=self.kwargs["pk"], product_id=product.pk,
            product__is_deleted=False,
        )
        previous_stock = variant.stock
        previous_threshold = variant.low_stock_threshold

        partial = kwargs.pop("partial", False)

        serializer = self.get_serializer(
            variant,
            data=request.data,
            partial=partial
        )

        serializer.is_valid(
            raise_exception=True
        )

        is_active = serializer.validated_data.get(
            "is_active",
            variant.is_active
        )

        # Prevent deactivation of the last active variant

        if (
            product.is_active
            and variant.is_active
            and not is_active
        ):

            has_other_active_variants = (
                product.variants.filter(
                    is_active=True
                ).exclude(
                    pk=variant.pk
                ).exists()
            )

            if not has_other_active_variants:

                raise ValidationError({
                    "is_active": (
                        "Cannot deactivate the last active variant "
                        "of a published product. Unpublish it first."
                    )
                })

        variant = serializer.save()
        if variant.stock != previous_stock or variant.low_stock_threshold != previous_threshold:
            stock_changed = variant.stock != previous_stock
            record_stock_change(
                variant=variant, previous=previous_stock,
                updated=variant.stock,
                reference=f"variant:{variant.pk}:admin-edit:{uuid4()}",
                kind=("addition" if variant.stock > previous_stock else "reduction") if stock_changed else "adjustment",
                reason=("Stock updated from product variant management." if stock_changed else "Low stock threshold updated from product variant management."),
                administrator=request.user,
            )

        return Response(
            serializer.data,
            status=status.HTTP_200_OK
        )

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):

        product = get_object_or_404(
            Product.objects.select_for_update(),
            pk=self.kwargs["product_id"],
            is_deleted=False
        )

        variant = self.get_object()

        # Prevent removal of the last active variant

        if product.is_active and variant.is_active:

            has_other_active_variants = (
                product.variants.filter(
                    is_active=True
                ).exclude(
                    pk=variant.pk
                ).exists()
            )

            if not has_other_active_variants:

                raise ValidationError({
                    "error": (
                        "Cannot deactivate the last active variant "
                        "of a published product. Unpublish it first."
                    )
                })

        # Soft deactivate variant

        variant.is_active = False

        variant.save(
            update_fields=[
                "is_active",
                "updated_at",
            ]
        )

        return Response(
            {
                "message":
                    "Product variant deactivated successfully."
            },
            status=status.HTTP_200_OK
        )


# =========================================
# 5. PRODUCT IMAGE LIST AND MULTIPLE UPLOAD
# =========================================

class ProductImageListCreateView(
    generics.ListCreateAPIView
):

    serializer_class = ProductImageSerializer
    permission_classes = [IsAdminUser]
    pagination_class = None

    parser_classes = [
        MultiPartParser,
        FormParser,
    ]

    def get_product(self):

        return get_object_or_404(
            Product,
            pk=self.kwargs["product_id"],
            is_deleted=False
        )

    def get_queryset(self):

        return ProductImage.objects.filter(
            product=self.get_product()
        ).select_related(
            "variant"
        ).order_by(
            "-is_primary",
            "id"
        )

    # Pass product information to serializer

    def get_serializer_context(self):

        context = super().get_serializer_context()

        context["product"] = self.get_product()

        return context

    @transaction.atomic
    def create(self, request, *args, **kwargs):

        product = get_object_or_404(
            Product.objects.select_for_update(),
            pk=self.kwargs["product_id"],
            is_deleted=False
        )

        uploaded_images = request.FILES.getlist(
            "images"
        )

        if not uploaded_images:

            return Response(
                {
                    "images":
                        "Please upload at least one image."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Get selected colour variant

        variant_id = request.data.get("variant")

        # Empty variant means common product image

        if variant_id in [None, ""]:

            variant_id = None

        # Maximum 8 images per product

        existing_count = ProductImage.objects.filter(
            product=product
        ).count()

        if existing_count + len(uploaded_images) > 8:

            return Response(
                {
                    "images":
                        "A product can have a maximum of 8 images."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validate all images before saving

        image_serializers = []

        context = self.get_serializer_context()

        context["product"] = product

        for uploaded_image in uploaded_images:

            serializer = self.get_serializer(
                data={
                    "image": uploaded_image,
                    "variant": variant_id
                },
                context=context
            )

            serializer.is_valid(
                raise_exception=True
            )

            image_serializers.append(serializer)

        # Get validated variant

        selected_variant = (
            image_serializers[0]
            .validated_data.get("variant")
        )

        # Check primary image within selected colour group

        has_primary = ProductImage.objects.filter(
            product=product,
            variant=selected_variant,
            is_primary=True
        ).exists()

        created_images = []

        for serializer in image_serializers:

            product_image = serializer.save(
                product=product,
                variant=selected_variant,
                is_primary=not has_primary
            )

            created_images.append(product_image)

            has_primary = True

        response_serializer = self.get_serializer(
            created_images,
            many=True,
            context=context
        )

        return Response(
            {
                "message":
                    "Product images uploaded successfully.",

                "images": response_serializer.data
            },
            status=status.HTTP_201_CREATED
        )


# =========================================
# 6. PRODUCT IMAGE REPLACE, UPDATE AND DELETE
# =========================================

class ProductImageDetailView(
    generics.RetrieveUpdateDestroyAPIView
):

    serializer_class = ProductImageSerializer
    permission_classes = [IsAdminUser]

    parser_classes = [
        MultiPartParser,
        FormParser,
    ]

    def get_queryset(self):

        return ProductImage.objects.filter(
            product_id=self.kwargs["product_id"],
            product__is_deleted=False
        ).select_related(
            "variant"
        )

    # Ensure every non-empty image group has a primary

    def ensure_primary_image(self, product, variant_id):

        images = ProductImage.objects.filter(
            product=product,
            variant_id=variant_id
        )

        if images.filter(is_primary=True).exists():

            return

        next_image = images.order_by("id").first()

        if next_image:

            next_image.is_primary = True

            next_image.save(
                update_fields=["is_primary"]
            )

    @transaction.atomic
    def update(self, request, *args, **kwargs):

        product = get_object_or_404(
            Product.objects.select_for_update(),
            pk=self.kwargs["product_id"],
            is_deleted=False
        )

        product_image = self.get_object()

        uploaded_image = request.FILES.get("image")

        variant_provided = "variant" in request.data

        # Allow image replacement or colour reassignment

        if not uploaded_image and not variant_provided:

            return Response(
                {
                    "error": (
                        "Please select an image or "
                        "provide a colour variant."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        old_image_name = product_image.image.name

        storage = product_image.image.storage

        old_variant_id = product_image.variant_id

        old_is_primary = product_image.is_primary

        update_data = {}

        # Replace image if a new file is provided

        if uploaded_image:

            update_data["image"] = uploaded_image

        # Change image colour assignment if provided

        if variant_provided:

            variant_id = request.data.get("variant")

            if variant_id in [None, ""]:

                variant_id = None

            update_data["variant"] = variant_id

        context = self.get_serializer_context()

        context["product"] = product

        serializer = self.get_serializer(
            product_image,
            data=update_data,
            partial=True,
            context=context
        )

        serializer.is_valid(
            raise_exception=True
        )

        selected_variant = serializer.validated_data.get(
            "variant",
            product_image.variant
        )

        new_variant_id = (
            selected_variant.id
            if selected_variant is not None
            else None
        )

        variant_changed = (
            old_variant_id != new_variant_id
        )

        # Handle moving an image to another colour group

        if variant_changed:

            destination_has_primary = (
                ProductImage.objects.filter(
                    product=product,
                    variant_id=new_variant_id,
                    is_primary=True
                ).exclude(
                    pk=product_image.pk
                ).exists()
            )

            updated_image = serializer.save(
                is_primary=not destination_has_primary
            )

            # Restore primary image in previous group

            self.ensure_primary_image(
                product,
                old_variant_id
            )

            # Ensure new group has a primary image

            self.ensure_primary_image(
                product,
                new_variant_id
            )

        else:

            # Keep existing primary status

            updated_image = serializer.save(
                is_primary=old_is_primary
            )

            self.ensure_primary_image(
                product,
                old_variant_id
            )

        updated_image.refresh_from_db()

        new_image_name = updated_image.image.name

        # Delete replaced file after database commit

        if (
            uploaded_image
            and old_image_name
            and old_image_name != new_image_name
        ):

            transaction.on_commit(
                lambda: storage.delete(old_image_name),
                robust=True
            )

        response_serializer = self.get_serializer(
            updated_image,
            context=context
        )

        return Response(
            {
                "message":
                    "Product image updated successfully.",

                "image": response_serializer.data
            },
            status=status.HTTP_200_OK
        )

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):

        product = get_object_or_404(
            Product.objects.select_for_update(),
            pk=self.kwargs["product_id"],
            is_deleted=False
        )

        product_image = self.get_object()

        # Prevent deletion of last product image

        if product.is_active:

            has_other_images = product.images.exclude(
                pk=product_image.pk
            ).exists()

            if not has_other_images:

                raise ValidationError({
                    "error": (
                        "Cannot delete the last image of a "
                        "published product. Unpublish it first."
                    )
                })

        variant_id = product_image.variant_id

        image_name = product_image.image.name

        storage = product_image.image.storage

        product_image.delete()

        # Restore primary image only within same group

        self.ensure_primary_image(
            product,
            variant_id
        )

        # Remove image file after successful commit

        if image_name:

            transaction.on_commit(
                lambda: storage.delete(image_name),
                robust=True
            )

        return Response(
            {
                "message":
                    "Product image deleted successfully."
            },
            status=status.HTTP_200_OK
        )


# =========================================
# 7. SET PRIMARY PRODUCT IMAGE
# =========================================

class SetPrimaryProductImageView(APIView):

    permission_classes = [IsAdminUser]

    @transaction.atomic
    def patch(self, request, product_id, pk):

        product = get_object_or_404(
            Product.objects.select_for_update(),
            pk=product_id,
            is_deleted=False
        )

        product_image = get_object_or_404(
            ProductImage,
            pk=pk,
            product=product
        )

        # Remove primary status only from same colour group

        ProductImage.objects.filter(
            product=product,
            variant_id=product_image.variant_id,
            is_primary=True
        ).exclude(
            pk=product_image.pk
        ).update(
            is_primary=False
        )

        # Set selected image as primary

        product_image.is_primary = True

        product_image.save(
            update_fields=["is_primary"]
        )

        serializer = ProductImageSerializer(
            product_image,
            context={
                "request": request,
                "product": product
            }
        )

        return Response(
            {
                "message":
                    "Primary image updated successfully.",

                "image": serializer.data
            },
            status=status.HTTP_200_OK
        )


# =========================================
# 8. PRODUCT STATISTICS
# =========================================

class ProductStatisticsView(APIView):

    permission_classes = [IsAdminUser]

    def get(self, request):

        # Find active variants with low stock

        low_stock_variants = ProductVariant.objects.filter(
            product_id=OuterRef("pk"),
            is_active=True,
            stock__gt=0,
            stock__lte=F("low_stock_threshold")
        )

        # Exclude soft-deleted products

        statistics = Product.objects.filter(
            is_deleted=False
        ).annotate(
            has_low_stock=Exists(
                low_stock_variants
            )
        ).aggregate(

            total_products=Count("id"),

            active_products=Count(
                "id",
                filter=Q(is_active=True)
            ),

            inactive_products=Count(
                "id",
                filter=Q(is_active=False)
            ),

            low_stock_products=Count(
                "id",
                filter=Q(has_low_stock=True)
            )
        )

        return Response(
            statistics,
            status=status.HTTP_200_OK
        )


# =========================================
# 9. CUSTOMER PRODUCT LISTING
# =========================================


def customer_available_variants(*, include_unavailable=False):
    reserved = StockMovement.objects.filter(variant_id=OuterRef("pk")).order_by().values("variant_id").annotate(
        total=Sum("reserved_quantity_delta")
    ).values("total")[:1]
    queryset = ProductVariant.objects.filter(is_active=True).annotate(
        reserved_quantity=Coalesce(Subquery(reserved, output_field=IntegerField()), Value(0))
    )
    if not include_unavailable:
        queryset = queryset.filter(stock__gt=F("reserved_quantity"))
    return queryset


class CustomerProductListView(generics.ListAPIView):

    serializer_class = CustomerProductListSerializer

    permission_classes = [AllowAny]

    pagination_class = ProductPagination

    filter_backends = [filters.SearchFilter]

    search_fields = [
        "name",
        "category__name",
    ]

    # =====================================
    # VALIDATE PRICE FILTER
    # =====================================

    def validate_price_filter(self, value, field_name):

        if value is None:

            return None

        try:

            if len(value) > 32:

                raise InvalidOperation

            price = Decimal(value)

        except (InvalidOperation, ValueError):

            raise ValidationError({
                field_name: "Enter a valid price."
            })

        if (
            not price.is_finite()
            or price < 0
            or price > Decimal("99999999.99")
        ):

            raise ValidationError({
                field_name: "Enter a valid non-negative price."
            })

        if price.as_tuple().exponent < -2:

            raise ValidationError({
                field_name:
                    "Price cannot have more than two decimal places."
            })

        return price

    # =====================================
    # CUSTOMER PRODUCT QUERYSET
    # =====================================

    def get_queryset(self):

        # Available colour variants

        available_variants = customer_available_variants()

        # Check whether a product has stock

        available_variant_exists = available_variants.filter(
            product_id=OuterRef("pk")
        )

        # =====================================
        # PRODUCT VISIBILITY
        # =====================================

        queryset = Product.objects.filter(
            is_active=True,
            is_deleted=False,
            category__is_active=True,
            category__is_deleted=False
        ).annotate(
            has_available_variant=Exists(
                available_variant_exists
            )
        ).filter(
            has_available_variant=True
        ).select_related(
            "category"
        ).prefetch_related(
            "images",
            Prefetch(
                "variants",
                queryset=available_variants.order_by("id"),
                to_attr="available_variants"
            )
        )

        # =====================================
        # CATEGORY FILTER
        # =====================================

        category = self.request.query_params.get("category")

        if category is not None:

            if (
                not category.isascii()
                or not category.isdigit()
                or len(category) > 19
            ):

                raise ValidationError({
                    "category": "Invalid category ID."
                })

            category_id = int(category)

            if not 0 < category_id <= 9223372036854775807:

                raise ValidationError({
                    "category": "Invalid category ID."
                })

            queryset = queryset.filter(
                category_id=category_id
            )

        # =====================================
        # CALCULATE CUSTOMER SELLING PRICE
        # =====================================

        available_variant_prices = (
            available_variants.filter(
                product_id=OuterRef("pk")
            ).order_by().values(
                "product_id"
            ).annotate(
                minimum_price=Min(
                    Case(
                        When(
                            discount_price__isnull=False,
                            then=F("discount_price")
                        ),
                        default=F("price"),
                        output_field=DecimalField(
                            max_digits=10,
                            decimal_places=2
                        )
                    )
                )
            ).values("minimum_price")[:1]
        )

        queryset = queryset.annotate(
            calculated_selling_price=Subquery(
                available_variant_prices,
                output_field=DecimalField(
                    max_digits=10,
                    decimal_places=2
                )
            )
        )

        # =====================================
        # PRICE RANGE FILTER
        # =====================================

        min_price = self.validate_price_filter(
            self.request.query_params.get("min_price"),
            "min_price"
        )

        max_price = self.validate_price_filter(
            self.request.query_params.get("max_price"),
            "max_price"
        )

        # Validate price range

        if (
            min_price is not None
            and max_price is not None
            and min_price > max_price
        ):

            raise ValidationError({
                "max_price": (
                    "Maximum price must be greater than "
                    "or equal to minimum price."
                )
            })

        # Minimum price

        if min_price is not None:

            queryset = queryset.filter(
                calculated_selling_price__gte=min_price
            )

        # Maximum price

        if max_price is not None:

            queryset = queryset.filter(
                calculated_selling_price__lte=max_price
            )

        # =====================================
        # FEATURED AND NEW ARRIVAL FILTERS
        # =====================================

        boolean_filters = {
            "is_featured": "is_featured",
            "is_new_arrival": "is_new_arrival",
        }

        for parameter, field in boolean_filters.items():

            value = self.request.query_params.get(
                parameter
            )

            if value is not None:

                value = value.lower()

                if value not in ["true", "false"]:

                    raise ValidationError({
                        parameter: "Use true or false."
                    })

                queryset = queryset.filter(
                    **{
                        field: value == "true"
                    }
                )

        # =====================================
        # PRODUCT SORTING
        # =====================================

        ordering = self.request.query_params.get(
            "ordering",
            "-created_at"
        )

        ordering_options = {

            "-created_at": [
                "-created_at",
                "-id"
            ],

            "created_at": [
                "created_at",
                "id"
            ],

            "name": [
                "name",
                "id"
            ],

            "-name": [
                "-name",
                "-id"
            ],

            "price": [
                F("calculated_selling_price").asc(
                    nulls_last=True
                ),
                "id"
            ],

            "-price": [
                F("calculated_selling_price").desc(
                    nulls_last=True
                ),
                "-id"
            ],
        }

        if ordering not in ordering_options:

            raise ValidationError({
                "ordering": "Invalid sorting option."
            })

        return queryset.order_by(
            *ordering_options[ordering]
        )


# =========================================
# 10. CUSTOMER PRODUCT DETAILS
# =========================================

class CustomerProductDetailView(generics.RetrieveAPIView):

    serializer_class = CustomerProductDetailSerializer

    permission_classes = [AllowAny]

    authentication_classes = []

    filter_backends = []

    # =====================================
    # CUSTOMER PRODUCT DETAILS QUERYSET
    # =====================================

    def get_queryset(self):

        active_variants = customer_available_variants(include_unavailable=True).order_by("id")

        available_variant_exists = customer_available_variants().filter(product_id=OuterRef("pk"))

        return Product.objects.filter(
            is_active=True,
            is_deleted=False,
            category__is_active=True,
            category__is_deleted=False
        ).annotate(
            has_available_variant=Exists(
                available_variant_exists
            )
        ).filter(
            has_available_variant=True
        ).select_related(
            "category"
        ).prefetch_related(
            "images",
            Prefetch(
                "variants",
                queryset=active_variants,
                to_attr="active_variants"
            )
        )

    # =====================================
    # RELATED PRODUCTS
    # =====================================

    def get_related_products(self, product):

        available_variants = customer_available_variants()

        available_variant_exists = available_variants.filter(
            product_id=OuterRef("pk")
        )

        return Product.objects.filter(
            category_id=product.category_id,
            is_active=True,
            is_deleted=False,
            category__is_active=True,
            category__is_deleted=False
        ).exclude(
            pk=product.pk
        ).annotate(
            has_available_variant=Exists(
                available_variant_exists
            )
        ).filter(
            has_available_variant=True
        ).select_related(
            "category"
        ).prefetch_related(
            "images",
            Prefetch(
                "variants",
                queryset=available_variants.order_by("id"),
                to_attr="available_variants"
            )
        ).order_by(
            "-created_at",
            "-id"
        )[:4]

    # =====================================
    # RETURN PRODUCT AND RELATED PRODUCTS
    # =====================================

    def retrieve(self, request, *args, **kwargs):

        product = self.get_object()

        product_serializer = self.get_serializer(
            product
        )

        related_products = self.get_related_products(
            product
        )

        related_serializer = CustomerProductListSerializer(
            related_products,
            many=True,
            context=self.get_serializer_context()
        )

        return Response(
            {
                "product": product_serializer.data,
                "related_products": related_serializer.data,
            },
            status=status.HTTP_200_OK
        )
