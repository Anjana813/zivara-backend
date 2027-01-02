from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsAdminUser
from .models import Coupon, CouponUsage
from .serializers import CouponAdminSerializer, CouponPreviewInputSerializer, PublicCouponSerializer
from .services import preview_coupon_for_cart, preview_coupon_for_direct_purchase


class CouponPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 50


class AdminCouponListView(generics.ListCreateAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = CouponAdminSerializer
    pagination_class = CouponPagination

    def perform_create(self, serializer):
        try:
            with transaction.atomic():
                serializer.save()
        except IntegrityError as exc:
            raise ValidationError({"code": "A coupon with this code already exists."}) from exc

    def get_queryset(self):
        now = timezone.now()
        queryset = Coupon.objects.annotate(
            reserved_count=Count("usages", filter=Q(usages__status="reserved"), distinct=True)
        )
        search = self.request.query_params.get("search", "").strip()
        if search:
            queryset = queryset.filter(code__icontains=search)
        state = self.request.query_params.get("status", "all").lower()
        if state == "active":
            queryset = queryset.filter(is_active=True).filter(Q(start_date__isnull=True) | Q(start_date__lte=now)).filter(Q(expiry_date__isnull=True) | Q(expiry_date__gt=now))
        elif state == "inactive":
            queryset = queryset.filter(is_active=False)
        elif state == "expired":
            queryset = queryset.filter(expiry_date__lte=now)
        elif state == "upcoming":
            queryset = queryset.filter(start_date__gt=now)
        elif state != "all":
            raise ValidationError({"status": "Invalid coupon status filter."})
        for key, field, allowed in (
            ("customer_type", "customer_type", {"all", "new", "returning"}),
            ("discount_type", "discount_type", {"percentage", "fixed"}),
        ):
            value = self.request.query_params.get(key, "").lower()
            if value:
                if value not in allowed:
                    raise ValidationError({key: "Invalid filter."})
                queryset = queryset.filter(**{field: value})
        sorting = self.request.query_params.get("sort", "newest")
        options = {"newest": ("-created_at", "-id"), "oldest": ("created_at", "id"), "code_asc": ("code",), "code_desc": ("-code",), "usage_high": ("-used_count", "code")}
        if sorting not in options:
            raise ValidationError({"sort": "Invalid sorting option."})
        return queryset.order_by(*options[sorting])


class AdminCouponDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = CouponAdminSerializer
    queryset = Coupon.objects.annotate(reserved_count=Count("usages", filter=Q(usages__status="reserved"), distinct=True))

    def delete(self, request, *args, **kwargs):
        coupon = self.get_object()
        if coupon.orders.exists() or coupon.usages.exists():
            coupon.is_active = False
            coupon.save(update_fields=["is_active", "updated_at"])
            return Response({"message": "Coupon is referenced by order history and has been deactivated."}, status=status.HTTP_200_OK)
        coupon.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AvailableCouponsView(generics.ListAPIView):
    permission_classes = [AllowAny]
    serializer_class = PublicCouponSerializer
    pagination_class = None

    def get_queryset(self):
        now = timezone.now()
        return Coupon.objects.filter(is_active=True).filter(Q(expiry_date__isnull=True) | Q(expiry_date__gt=now)).filter(Q(usage_limit__isnull=True) | Q(used_count__lt=F("usage_limit")))


class ValidateCartCouponView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        if not user.is_active or user.is_blocked or user.is_admin or user.is_staff or user.is_superuser:
            raise PermissionDenied("You cannot apply customer coupons.")
        serializer = CouponPreviewInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        direct_purchase = (
            {"variant_id": values["direct_variant_id"], "quantity": values["direct_quantity"]}
            if "direct_variant_id" in values else None
        )
        if direct_purchase:
            coupon, subtotal, discount = preview_coupon_for_direct_purchase(
                user, values["code"], direct_purchase
            )
        else:
            coupon, subtotal, discount = preview_coupon_for_cart(user, values["code"])
        return Response({
            "coupon": {
                "id": coupon.pk,
                "code": coupon.code,
                "description": coupon.description,
                "discount_type": coupon.discount_type,
                "discount_value": str(coupon.discount_value),
                "max_discount": str(coupon.max_discount) if coupon.max_discount is not None else None,
                "min_order_amount": str(coupon.min_order_amount),
                "customer_type": coupon.customer_type,
            },
            "subtotal": str(subtotal),
            "coupon_discount": str(discount),
        })
