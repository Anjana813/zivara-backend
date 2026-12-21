from django.urls import path

from .views import (
    AddToCartView,
    CartDetailView,
    CartItemDetailView,
    MoveToWishlistView,
)


urlpatterns = [

    path(
        "",
        CartDetailView.as_view(),
        name="cart_detail"
    ),

    path(
        "add/",
        AddToCartView.as_view(),
        name="add_to_cart"
    ),

    path(
        "items/<int:item_id>/",
        CartItemDetailView.as_view(),
        name="cart_item_detail"
    ),

    path(
        "items/<int:item_id>/move-to-wishlist/",
        MoveToWishlistView.as_view(),
        name="move_to_wishlist"
    ),

]