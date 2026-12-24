from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404

from rest_framework import generics, status, filters
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import AllowAny

from rest_framework.parsers import (
    MultiPartParser,
    FormParser,
    JSONParser,
)

from accounts.permissions import IsAdminUser

from .models import Category

from .serializers import (
    CategorySerializer,
    CustomerCategorySerializer,
)

from .pagination import CategoryPagination


# =========================================
# 1. CATEGORY LIST AND CREATE
# =========================================

class CategoryListCreateView(generics.ListCreateAPIView):

    serializer_class = CategorySerializer
    permission_classes = [IsAdminUser]
    pagination_class = CategoryPagination

    parser_classes = [
        MultiPartParser,
        FormParser,
        JSONParser,
    ]

    filter_backends = [filters.SearchFilter]

    search_fields = [
        "name",
        "description",
    ]

    def get_queryset(self):

        return Category.objects.filter(
            is_deleted=False
        ).annotate(
            product_count=Count(
                "products",
                filter=Q(products__is_deleted=False)
            )
        ).order_by(
            "-created_at",
            "-id"
        )


# =========================================
# 2. CATEGORY DETAIL, UPDATE AND DELETE
# =========================================

class CategoryDetailView(
    generics.RetrieveUpdateDestroyAPIView
):

    serializer_class = CategorySerializer
    permission_classes = [IsAdminUser]

    parser_classes = [
        MultiPartParser,
        FormParser,
        JSONParser,
    ]

    def get_queryset(self):

        return Category.objects.filter(
            is_deleted=False
        ).annotate(
            product_count=Count(
                "products",
                filter=Q(products__is_deleted=False)
            )
        )

    @transaction.atomic
    def update(self, request, *args, **kwargs):

        get_object_or_404(
            Category.objects.select_for_update(),
            pk=self.kwargs["pk"],
            is_deleted=False
        )

        return super().update(
            request, *args, **kwargs
        )

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):

        category = get_object_or_404(
            Category.objects.select_for_update(),
            pk=self.kwargs["pk"],
            is_deleted=False
        )

        # Count non-deleted products

        product_count = category.products.filter(
            is_deleted=False
        ).count()

        # Prevent deletion if products exist

        if product_count > 0:

            return Response(
                {
                    "error": (
                        "Cannot delete this category because "
                        "it contains products."
                    ),
                    "product_count": product_count,
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Soft delete category

        category.is_deleted = True
        category.is_active = False

        category.save(
            update_fields=[
                "is_deleted",
                "is_active",
                "updated_at",
            ]
        )

        return Response(
            {
                "message": "Category deleted successfully."
            },
            status=status.HTTP_200_OK
        )


# =========================================
# 3. CATEGORY STATISTICS
# =========================================

class CategoryStatisticsView(APIView):

    permission_classes = [IsAdminUser]

    def get(self, request):

        statistics = Category.objects.filter(
            is_deleted=False
        ).aggregate(
            total_categories=Count("id"),

            active_categories=Count(
                "id",
                filter=Q(is_active=True)
            ),

            inactive_categories=Count(
                "id",
                filter=Q(is_active=False)
            ),
        )

        return Response(
            statistics,
            status=status.HTTP_200_OK
        )


# =========================================
# 4. CUSTOMER CATEGORY LIST
# =========================================

class CustomerCategoryListView(generics.ListAPIView):

    serializer_class = CustomerCategorySerializer

    permission_classes = [AllowAny]

    authentication_classes = []

    pagination_class = None

    filter_backends = []

    def get_queryset(self):

        return Category.objects.filter(
            is_active=True,
            is_deleted=False
        ).order_by(
            "created_at",
            "id"
        )



# =========================================
# 5. CUSTOMER CATEGORY DETAILS
# =========================================

class CustomerCategoryDetailView(generics.RetrieveAPIView):

    serializer_class = CustomerCategorySerializer

    permission_classes = [AllowAny]

    authentication_classes = []

    filter_backends = []

    def get_queryset(self):

        return Category.objects.filter(
            is_active=True,
            is_deleted=False
        )
