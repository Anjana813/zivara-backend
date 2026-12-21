from django.urls import path
from .views import AvailableCouponsView, ValidateCartCouponView

urlpatterns = [
    path("available/", AvailableCouponsView.as_view(), name="available_coupons"),
    path("validate/", ValidateCartCouponView.as_view(), name="validate_coupon"),
]
