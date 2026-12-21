from django.urls import path

from .views import (
    CategoryListCreateView,
    CategoryDetailView,
    CategoryStatisticsView,
    CustomerCategoryListView,
    CustomerCategoryDetailView,
)


urlpatterns = [

    # =========================================
    # CUSTOMER CATEGORY API
    # =========================================

    path(
        "shop/",
        CustomerCategoryListView.as_view(),
        name="customer_category_list"
    ),

    path(
        "shop/<int:pk>/",
        CustomerCategoryDetailView.as_view(),
        name="customer_category_detail"
    ),

    # =========================================
    # ADMIN CATEGORY MANAGEMENT
    # =========================================

    path(
        "",
        CategoryListCreateView.as_view(),
        name="category_list_create"
    ),

    path(
        "statistics/",
        CategoryStatisticsView.as_view(),
        name="category_statistics"
    ),

    path(
        "<int:pk>/",
        CategoryDetailView.as_view(),
        name="category_detail"
    ),

]