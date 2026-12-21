from django.urls import path

from .views import (
    WishlistDetailView,
    AddToWishlistView,
    RemoveWishlistItemView,
)


urlpatterns = [

    path(
        "",
        WishlistDetailView.as_view(),
        name="wishlist_detail"
    ),

    path(
        "add/",
        AddToWishlistView.as_view(),
        name="wishlist_add"
    ),

    path(
        "items/<int:item_id>/",
        RemoveWishlistItemView.as_view(),
        name="wishlist_remove"
    ),

]