from django.db import transaction
from django.db.models import Prefetch

from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated

from products.models import Product
from .models import Wishlist, WishlistItem
from .serializers import (
    AddToWishlistSerializer,
    WishlistSerializer,
)


# ==========================================
# 1. CUSTOMER PERMISSION CHECK
# ==========================================

def is_customer(user):

    return (
        user.is_authenticated
        and user.is_active
        and not user.is_staff
        and not user.is_superuser
        and not getattr(user, "is_admin", False)
        and not getattr(user, "is_blocked", False)
    )


# ==========================================
# 2. WISHLIST QUERYSET
# ==========================================

def get_wishlist_queryset():

    return Wishlist.objects.prefetch_related(
        Prefetch(
            "items",
            queryset=WishlistItem.objects.select_related(
                "product",
                "product__category"
            ).prefetch_related(
                "product__images",
                "product__variants"
            )
        )
    )


# ==========================================
# 3. GET WISHLIST
# ==========================================

class WishlistDetailView(APIView):

    permission_classes = [IsAuthenticated]

    def get(self, request):

        if not is_customer(request.user):

            return Response(
                {"error": "Only customers can access the wishlist."},
                status=status.HTTP_403_FORBIDDEN
            )

        wishlist = get_wishlist_queryset().filter(
            user=request.user
        ).first()

        # Return empty wishlist if not created

        if wishlist is None:

            return Response(
                {
                    "id": None,
                    "items": [],
                    "total_items": 0,
                    "created_at": None,
                },
                status=status.HTTP_200_OK
            )

        serializer = WishlistSerializer(
            wishlist,
            context={"request": request}
        )

        return Response(
            serializer.data,
            status=status.HTTP_200_OK
        )


# ==========================================
# 4. ADD PRODUCT TO WISHLIST
# ==========================================

class AddToWishlistView(APIView):

    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):

        if not is_customer(request.user):

            return Response(
                {"error": "Only customers can add wishlist items."},
                status=status.HTTP_403_FORBIDDEN
            )

        serializer = AddToWishlistSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        product_id = serializer.validated_data["product_id"]

        # Check product and category availability

        product = Product.objects.filter(
            id=product_id,
            is_active=True,
            is_deleted=False,
            category__is_active=True,
            category__is_deleted=False
        ).first()

        if product is None:

            return Response(
                {"error": "Product is not available."},
                status=status.HTTP_404_NOT_FOUND
            )

        # Check whether any active variant has stock

        has_stock = product.variants.filter(
            is_active=True,
            stock__gt=0
        ).exists()

        if not has_stock:

            return Response(
                {"error": "This product is currently out of stock."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Create wishlist if it does not exist

        wishlist, _ = Wishlist.objects.get_or_create(
            user=request.user
        )

        # Lock wishlist during modification

        wishlist = Wishlist.objects.select_for_update().get(
            pk=wishlist.pk
        )

        # Prevent duplicate wishlist items

        item, created = WishlistItem.objects.get_or_create(
            wishlist=wishlist,
            product=product
        )

        # Get updated wishlist

        updated_wishlist = get_wishlist_queryset().get(
            pk=wishlist.pk
        )

        wishlist_data = WishlistSerializer(
            updated_wishlist,
            context={"request": request}
        ).data

        if not created:

            return Response(
                {
                    "message": "Product is already in your wishlist.",
                    "wishlist": wishlist_data
                },
                status=status.HTTP_200_OK
            )

        return Response(
            {
                "message": "Product added to wishlist successfully.",
                "wishlist": wishlist_data
            },
            status=status.HTTP_201_CREATED
        )


# ==========================================
# 5. REMOVE PRODUCT FROM WISHLIST
# ==========================================

class RemoveWishlistItemView(APIView):

    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def delete(self, request, item_id):

        if not is_customer(request.user):

            return Response(
                {"error": "Only customers can remove wishlist items."},
                status=status.HTTP_403_FORBIDDEN
            )

        # Get only the current customer's wishlist

        wishlist = Wishlist.objects.select_for_update().filter(
            user=request.user
        ).first()

        if wishlist is None:

            return Response(
                {"error": "Wishlist item not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        # Ensure item belongs to the current customer

        item = WishlistItem.objects.filter(
            id=item_id,
            wishlist=wishlist
        ).first()

        if item is None:

            return Response(
                {"error": "Wishlist item not found."},
                status=status.HTTP_404_NOT_FOUND
            )

        # Remove wishlist item

        item.delete()

        # Get updated wishlist

        updated_wishlist = get_wishlist_queryset().get(
            pk=wishlist.pk
        )

        wishlist_data = WishlistSerializer(
            updated_wishlist,
            context={"request": request}
        ).data

        return Response(
            {
                "message": "Product removed from wishlist successfully.",
                "wishlist": wishlist_data
            },
            status=status.HTTP_200_OK
        )