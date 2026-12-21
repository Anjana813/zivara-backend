
from django.urls import path
from .review_views import (ReviewEligibilityView, ReviewCreateView, OwnReviewsView,
    OwnReviewDetailView, PublicProductReviewsView)

from .views import (
    ProductListCreateView,
    ProductDetailView,
    ProductVariantListCreateView,
    ProductVariantDetailView,
    ProductImageListCreateView,
    ProductImageDetailView,
    SetPrimaryProductImageView,
    ProductStatisticsView,
    CustomerProductListView,
    CustomerProductDetailView,
)


urlpatterns = [

    path("reviews/eligibility/", ReviewEligibilityView.as_view()),
    path("reviews/", ReviewCreateView.as_view()),
    path("reviews/mine/", OwnReviewsView.as_view()),
    path("reviews/<int:pk>/", OwnReviewDetailView.as_view()),
    path("shop/<int:product_id>/reviews/", PublicProductReviewsView.as_view()),

    # =========================================
    # CUSTOMER PRODUCT LISTING
    # =========================================

    path(
        "shop/",
        CustomerProductListView.as_view(),
        name="customer_product_list"
    ),

    # =========================================
    # CUSTOMER PRODUCT DETAILS
    # =========================================

    path(
        "shop/<int:pk>/",
        CustomerProductDetailView.as_view(),
        name="customer_product_detail"
    ),

    # =========================================
    # ADMIN PRODUCT MANAGEMENT
    # =========================================

    # Product list and create

    path(
        "",
        ProductListCreateView.as_view(),
        name="product_list_create"
    ),

    # Product statistics

    path(
        "statistics/",
        ProductStatisticsView.as_view(),
        name="product_statistics"
    ),

    # Product detail, update and delete

    path(
        "<int:pk>/",
        ProductDetailView.as_view(),
        name="product_detail"
    ),

    # Product variant list and create

    path(
        "<int:product_id>/variants/",
        ProductVariantListCreateView.as_view(),
        name="product_variant_list_create"
    ),

    # Product variant detail, update and deactivate

    path(
        "<int:product_id>/variants/<int:pk>/",
        ProductVariantDetailView.as_view(),
        name="product_variant_detail"
    ),

    # Product image list and upload

    path(
        "<int:product_id>/images/",
        ProductImageListCreateView.as_view(),
        name="product_image_list_create"
    ),

    # Product image replace and delete

    path(
        "<int:product_id>/images/<int:pk>/",
        ProductImageDetailView.as_view(),
        name="product_image_detail"
    ),

    # Set primary product image

    path(
        "<int:product_id>/images/<int:pk>/set-primary/",
        SetPrimaryProductImageView.as_view(),
        name="set_primary_product_image"
    ),

]
