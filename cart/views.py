from django.db import transaction
from django.db.models import Prefetch

from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated

from products.models import ProductVariant
from wishlist.models import WishlistItem, Wishlist

from .models import Cart, CartItem
from .services import is_customer, get_available_stock, validate_variant_availability
from .serializers import (
    AddToCartSerializer,
    CartSerializer,
    UpdateCartItemSerializer,
    MAX_CART_QUANTITY,
)


# ==========================================
# 1. CUSTOMER PERMISSION CHECK
# ==========================================

# ==========================================
# 2. OPTIMIZED CART QUERY
# ==========================================

def get_cart_queryset():

    cart_items = (
        CartItem.objects
        .select_related(
            "variant",
            "variant__product",
            "variant__product__category"
        )
        .prefetch_related(
            "variant__product__images"
        )
        .order_by("-created_at", "-id")
    )

    return Cart.objects.prefetch_related(
        Prefetch(
            "items",
            queryset=cart_items
        )
    )


# ==========================================
# 3. VARIANT AVAILABILITY VALIDATION
# ==========================================

# ==========================================
# 4. ADD TO CART API
# ==========================================

class AddToCartView(APIView):

    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):

        # Check customer permission

        if not is_customer(request.user):

            return Response(
                {
                    "error": "Only customers can access the cart."
                },
                status=status.HTTP_403_FORBIDDEN
            )

        # Validate request data

        serializer = AddToCartSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        variant_id = serializer.validated_data["variant_id"]
        quantity = serializer.validated_data["quantity"]

        # Find and lock the selected variant

        variant = (
            ProductVariant.objects
            .select_for_update(of=("self",))
            .select_related(
                "product",
                "product__category"
            )
            .filter(id=variant_id)
            .first()
        )

        if variant is None:

            return Response(
                {
                    "error": "Product variant not found."
                },
                status=status.HTTP_404_NOT_FOUND
            )

        # Validate product availability

        availability_error = validate_variant_availability(
            variant
        )

        if availability_error:

            return Response(
                {
                    "error": availability_error
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validate requested quantity

        available = get_available_stock(variant)
        if quantity > available:

            return Response(
                {
                    "error": f"Only {available} items available.",
                    "available_stock": available
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Get or create customer's cart

        cart, _ = Cart.objects.get_or_create(
            user=request.user
        )

        # Lock the customer's cart

        cart = (
            Cart.objects
            .select_for_update()
            .get(id=cart.id)
        )

        # Check whether variant already exists

        cart_item = (
            CartItem.objects
            .select_for_update()
            .filter(
                cart=cart,
                variant=variant
            )
            .first()
        )

        # Calculate new quantity

        existing_quantity = (
            cart_item.quantity
            if cart_item is not None
            else 0
        )

        new_quantity = existing_quantity + quantity

        # Validate combined quantity against cart limit

        if new_quantity > MAX_CART_QUANTITY:

            return Response(
                {
                    "error": (
                        f"You can add a maximum of "
                        f"{MAX_CART_QUANTITY} items per colour."
                    ),
                    "max_quantity": MAX_CART_QUANTITY,
                    "available_stock": available,
                    "cart_quantity": existing_quantity,
                    "remaining_quantity": max(
                        0,
                        min(MAX_CART_QUANTITY, available)
                        - existing_quantity
                    )
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validate combined quantity against stock

        if new_quantity > available:

            return Response(
                {
                    "error": (
                        f"Only {available} items available. "
                        f"You already have {existing_quantity} "
                        "in your cart."
                    ),
                    "available_stock": available,
                    "cart_quantity": existing_quantity,
                    "remaining_quantity": max(
                        0,
                        min(MAX_CART_QUANTITY, available)
                        - existing_quantity
                    )
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Update existing cart item

        if cart_item is not None:

            cart_item.quantity = new_quantity

            cart_item.save(
                update_fields=[
                    "quantity",
                    "updated_at"
                ]
            )

            message = "Cart item quantity updated successfully."

            response_status = status.HTTP_200_OK

        # Create new cart item

        else:

            CartItem.objects.create(
                cart=cart,
                variant=variant,
                quantity=quantity
            )

            message = "Product added to cart successfully."

            response_status = status.HTTP_201_CREATED

        # Update cart timestamp

        cart.save(
            update_fields=["updated_at"]
        )

        # ==========================================
        # AUTOMATIC WISHLIST REMOVAL
        # ==========================================

        # Lock customer's wishlist before modification

        wishlist = (
            Wishlist.objects
            .select_for_update()
            .filter(user=request.user)
            .first()
        )

        deleted_count = 0

        # Remove product from wishlist if it exists

        if wishlist is not None:

            deleted_count, _ = (
                WishlistItem.objects.filter(
                    wishlist=wishlist,
                    product_id=variant.product_id
                ).delete()
            )

        removed_from_wishlist = deleted_count > 0

        if removed_from_wishlist:

            message += " Removed from wishlist."

        # Retrieve complete updated cart

        updated_cart = get_cart_queryset().get(
            id=cart.id
        )

        cart_serializer = CartSerializer(
            updated_cart,
            context={"request": request}
        )

        return Response(
            {
                "message": message,
                "removed_from_wishlist": removed_from_wishlist,
                "product_id": variant.product_id,
                "cart": cart_serializer.data
            },
            status=response_status
        )


# ==========================================
# 5. VIEW CART API
# ==========================================

class CartDetailView(APIView):

    permission_classes = [IsAuthenticated]

    def get(self, request):

        # Check customer permission

        if not is_customer(request.user):

            return Response(
                {
                    "error": "Only customers can access the cart."
                },
                status=status.HTTP_403_FORBIDDEN
            )

        # Retrieve customer's cart

        cart = (
            get_cart_queryset()
            .filter(user=request.user)
            .first()
        )

        # Return empty cart if cart does not exist

        if cart is None:

            return Response(
                {
                    "cart": {
                        "id": None,
                        "items": [],
                        "total_items": 0,
                        "unique_items": 0,
                        "original_total": "0.00",
                        "discount_savings": "0.00",
                        "subtotal": "0.00",
                        "can_checkout": False,
                        "created_at": None,
                        "updated_at": None
                    }
                },
                status=status.HTTP_200_OK
            )

        # Serialize existing cart

        serializer = CartSerializer(
            cart,
            context={"request": request}
        )

        return Response(
            {
                "cart": serializer.data
            },
            status=status.HTTP_200_OK
        )


# ==========================================
# 6. UPDATE CART ITEM QUANTITY API
# ==========================================

class UpdateCartItemView(APIView):

    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def patch(self, request, item_id):

        # Check customer permission

        if not is_customer(request.user):

            return Response(
                {
                    "error": "Only customers can access the cart."
                },
                status=status.HTTP_403_FORBIDDEN
            )

        # Validate request data

        serializer = UpdateCartItemSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        quantity = serializer.validated_data["quantity"]

        # Find customer's cart item

        item = (
            CartItem.objects
            .filter(
                id=item_id,
                cart__user=request.user
            )
            .first()
        )

        if item is None:

            return Response(
                {
                    "error": "Cart item not found."
                },
                status=status.HTTP_404_NOT_FOUND
            )

        # Lock selected variant

        variant = (
            ProductVariant.objects
            .select_for_update(of=("self",))
            .select_related(
                "product",
                "product__category"
            )
            .filter(id=item.variant_id)
            .first()
        )

        if variant is None:

            return Response(
                {
                    "error": "Product variant not found."
                },
                status=status.HTTP_404_NOT_FOUND
            )

        # Lock customer's cart

        cart = (
            Cart.objects
            .select_for_update()
            .filter(
                id=item.cart_id,
                user=request.user
            )
            .first()
        )

        if cart is None:

            return Response(
                {
                    "error": "Cart not found."
                },
                status=status.HTTP_404_NOT_FOUND
            )

        # Lock and retrieve cart item again

        cart_item = (
            CartItem.objects
            .select_for_update()
            .filter(
                id=item_id,
                cart=cart,
                variant=variant
            )
            .first()
        )

        if cart_item is None:

            return Response(
                {
                    "error": "Cart item not found."
                },
                status=status.HTTP_404_NOT_FOUND
            )

        # Validate product availability

        availability_error = validate_variant_availability(
            variant
        )

        if availability_error:

            return Response(
                {
                    "error": availability_error
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validate maximum cart quantity

        if quantity > MAX_CART_QUANTITY:

            return Response(
                {
                    "error": (
                        f"Maximum {MAX_CART_QUANTITY} items "
                        "are allowed per colour."
                    ),
                    "max_quantity": MAX_CART_QUANTITY
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validate requested quantity against stock

        available = get_available_stock(variant)
        if quantity > available:

            return Response(
                {
                    "error": f"Only {available} items available.",
                    "available_stock": available
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Update cart item quantity

        cart_item.quantity = quantity

        cart_item.save(
            update_fields=[
                "quantity",
                "updated_at"
            ]
        )

        # Update cart timestamp

        cart.save(
            update_fields=["updated_at"]
        )

        # Retrieve updated cart

        updated_cart = get_cart_queryset().get(
            id=cart.id
        )

        cart_serializer = CartSerializer(
            updated_cart,
            context={"request": request}
        )

        return Response(
            {
                "message": "Cart item quantity updated successfully.",
                "cart": cart_serializer.data
            },
            status=status.HTTP_200_OK
        )


# ==========================================
# 7. REMOVE CART ITEM API
# ==========================================

class RemoveCartItemView(APIView):

    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def delete(self, request, item_id):

        # Check customer permission

        if not is_customer(request.user):

            return Response(
                {
                    "error": "Only customers can access the cart."
                },
                status=status.HTTP_403_FORBIDDEN
            )

        # Find and lock customer's cart

        cart = (
            Cart.objects
            .select_for_update()
            .filter(user=request.user)
            .first()
        )

        if cart is None:

            return Response(
                {
                    "error": "Cart item not found."
                },
                status=status.HTTP_404_NOT_FOUND
            )

        # Find and lock selected cart item

        cart_item = (
            CartItem.objects
            .select_for_update()
            .filter(
                id=item_id,
                cart=cart
            )
            .first()
        )

        if cart_item is None:

            return Response(
                {
                    "error": "Cart item not found."
                },
                status=status.HTTP_404_NOT_FOUND
            )

        # Remove selected cart item

        cart_item.delete()

        # Update cart timestamp

        cart.save(
            update_fields=["updated_at"]
        )

        # Retrieve updated cart

        updated_cart = get_cart_queryset().get(
            id=cart.id
        )

        cart_serializer = CartSerializer(
            updated_cart,
            context={"request": request}
        )

        return Response(
            {
                "message": "Cart item removed successfully.",
                "cart": cart_serializer.data
            },
            status=status.HTTP_200_OK
        )


# ==========================================
# 8. COMBINED CART ITEM API
# ==========================================

class CartItemDetailView(
    UpdateCartItemView,
    RemoveCartItemView
):
    pass


# ==========================================
# 9. MOVE CART ITEM TO WISHLIST
# ==========================================

class MoveToWishlistView(APIView):

    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, item_id):

        # ======================================
        # 1. CHECK CUSTOMER PERMISSION
        # ======================================

        if not is_customer(request.user):

            return Response(
                {
                    "error": "Only customers can move cart items."
                },
                status=status.HTTP_403_FORBIDDEN
            )

        # ======================================
        # 2. FIND AND LOCK CUSTOMER CART
        # ======================================

        cart = (
            Cart.objects
            .select_for_update()
            .filter(user=request.user)
            .first()
        )

        if cart is None:

            return Response(
                {
                    "error": "Cart item not found."
                },
                status=status.HTTP_404_NOT_FOUND
            )

        # ======================================
        # 3. FIND AND LOCK CART ITEM
        # ======================================

        cart_item = (
            CartItem.objects
            .select_for_update(of=("self",))
            .select_related(
                "variant",
                "variant__product",
                "variant__product__category"
            )
            .filter(
                id=item_id,
                cart=cart
            )
            .first()
        )

        if cart_item is None:

            return Response(
                {
                    "error": "Cart item not found."
                },
                status=status.HTTP_404_NOT_FOUND
            )

        product = cart_item.variant.product

        category = product.category

        # ======================================
        # 4. VALIDATE PRODUCT
        # ======================================

        if product.is_deleted or not product.is_active:

            return Response(
                {
                    "error": "This product is no longer available."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Validate category

        if category.is_deleted or not category.is_active:

            return Response(
                {
                    "error": "This product category is unavailable."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Check available product variants

        has_available_variant = ProductVariant.objects.filter(
            product=product,
            is_active=True,
            stock__gt=0
        ).exists()

        if not has_available_variant:

            return Response(
                {
                    "error": "This product is currently out of stock."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ======================================
        # 5. GET OR CREATE WISHLIST
        # ======================================

        wishlist, _ = Wishlist.objects.get_or_create(
            user=request.user
        )

        # Lock customer wishlist

        wishlist = (
            Wishlist.objects
            .select_for_update()
            .get(id=wishlist.id)
        )

        # ======================================
        # 6. ADD PRODUCT TO WISHLIST
        # ======================================

        wishlist_item, created = (
            WishlistItem.objects.get_or_create(
                wishlist=wishlist,
                product=product
            )
        )

        # ======================================
        # 7. REMOVE ITEM FROM CART
        # ======================================

        cart_item.delete()

        # Update cart timestamp

        cart.save(
            update_fields=["updated_at"]
        )

        # ======================================
        # 8. PREPARE SUCCESS MESSAGE
        # ======================================

        if created:

            message = "Product moved to wishlist successfully."

        else:

            message = (
                "Product was already in your wishlist. "
                "Removed from cart successfully."
            )

        # ======================================
        # 9. RETRIEVE UPDATED CART
        # ======================================

        updated_cart = get_cart_queryset().get(
            id=cart.id
        )

        cart_serializer = CartSerializer(
            updated_cart,
            context={"request": request}
        )

        # ======================================
        # 10. RETURN RESPONSE
        # ======================================

        return Response(
            {
                "message": message,
                "product_id": product.id,
                "wishlist_item_id": wishlist_item.id,
                "wishlist_created": created,
                "cart": cart_serializer.data
            },
            status=status.HTTP_200_OK
        )
