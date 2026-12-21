from config.public_media import image_url as public_image_url
from django.db import transaction
from django.db.models import Avg, Count, F, Q, Prefetch
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated, BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsAdminUser
from orders.models import Order
from .models import Product, ProductImage, ProductReview
from .reviews import create_review, update_own_review, is_review_customer, verified_order, order_review_actions, review_data


class ReviewPagination(PageNumberPagination):
    page_size = 10


class CustomerReviewPermission(BasePermission):
    def has_permission(self, request, view):
        return is_review_customer(request.user)


class ReviewInput(serializers.Serializer):
    order_item_id = serializers.IntegerField(min_value=1)
    rating = serializers.IntegerField(min_value=1, max_value=5)
    comment = serializers.CharField(max_length=1000, allow_blank=True, required=False, default="")


class ReviewEdit(serializers.Serializer):
    rating = serializers.IntegerField(min_value=1, max_value=5, required=False)
    comment = serializers.CharField(max_length=1000, allow_blank=True, required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("Provide a rating or comment.")
        return attrs


def public_name(user):
    name = (user.full_name or "").strip().split()
    return name[0] if name and "@" not in name[0] and not any(c.isdigit() for c in name[0]) else "Customer"


class ReviewEligibilityView(APIView):
    permission_classes = [IsAuthenticated, CustomerReviewPermission]

    def get(self, request):
        class Query(serializers.Serializer):
            order_id = serializers.IntegerField(min_value=1)
        query = Query(data=request.query_params)
        query.is_valid(raise_exception=True)
        order = get_object_or_404(Order, pk=query.validated_data["order_id"], user=request.user)
        items = list(order.items.select_related("order", "variant"))
        return Response({"items": list(order_review_actions(order, request.user, items).values())})


class ReviewCreateView(APIView):
    permission_classes = [IsAuthenticated, CustomerReviewPermission]

    def post(self, request):
        data = ReviewInput(data=request.data)
        data.is_valid(raise_exception=True)
        review = create_review(request.user, **data.validated_data)
        return Response(review_data(review), status=201)


class OwnReviewsView(APIView):
    permission_classes = [IsAuthenticated, CustomerReviewPermission]

    def get(self, request):
        paginator = ReviewPagination()
        page = paginator.paginate_queryset(ProductReview.objects.filter(user=request.user), request, view=self)
        return paginator.get_paginated_response([review_data(r) for r in page])


class OwnReviewDetailView(APIView):
    permission_classes = [IsAuthenticated, CustomerReviewPermission]

    def patch(self, request, pk):
        data = ReviewEdit(data=request.data)
        data.is_valid(raise_exception=True)
        return Response(review_data(update_own_review(request.user, pk, changes=data.validated_data)))

    def delete(self, request, pk):
        update_own_review(request.user, pk)
        return Response(status=204)


class PublicProductReviewsView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, product_id):
        product = get_object_or_404(Product, pk=product_id, is_active=True, is_deleted=False,
                                    category__is_active=True, category__is_deleted=False)
        sort = request.query_params.get("sort", "newest")
        ordering = {"newest": ("-created_at", "-id"), "highest": ("-rating", "-id"), "lowest": ("rating", "-id")}
        if sort not in ordering:
            raise serializers.ValidationError({"sort": "Choose newest, highest or lowest."})
        qs = ProductReview.objects.filter(product=product, status="approved", user_id=F("order_item__order__user_id"),
                                          product_id=F("order_item__variant__product_id")).select_related("user").order_by(*ordering[sort])
        paginator = ReviewPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        return paginator.get_paginated_response([{"id": r.pk, "rating": r.rating, "comment": r.comment,
            "reviewer_name": public_name(r.user), "verified_purchase": True, "created_at": r.created_at} for r in page])


class AdminReviewListView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        qs = ProductReview.objects.select_related("product", "user", "order_item__order", "order_item__variant").prefetch_related(
            Prefetch("product__images", queryset=ProductImage.objects.filter(is_primary=True), to_attr="review_primary_images"))
        term = request.query_params.get("search", "").strip()[:150]
        if term:
            qs = qs.filter(Q(product__name__icontains=term) | Q(user__full_name__icontains=term) | Q(user__email__icontains=term))
        status = request.query_params.get("status")
        rating = request.query_params.get("rating")
        if status:
            if status not in ("pending", "approved", "rejected"):
                raise serializers.ValidationError({"status": "Invalid status."})
            qs = qs.filter(status=status)
        if rating:
            if rating not in ("1", "2", "3", "4", "5"):
                raise serializers.ValidationError({"rating": "Choose 1 to 5."})
            qs = qs.filter(rating=int(rating))
        sort = request.query_params.get("sort", "newest")
        ordering = {"newest": ("-created_at", "-id"), "oldest": ("created_at", "id"),
                    "highest": ("-rating", "-id"), "lowest": ("rating", "-id")}
        if sort not in ordering:
            raise serializers.ValidationError({"sort": "Invalid sorting option."})
        paginator = ReviewPagination()
        page = paginator.paginate_queryset(qs.order_by(*ordering[sort]), request, view=self)
        rows = []
        for r in page:
            images = r.product.review_primary_images
            image = images[0].image if images else None
            rows.append({**review_data(r), "product_name": r.product.name, "customer_name": r.user.full_name,
                "product_image": public_image_url(image, request),
                "verified_purchase": (r.user_id == r.order_item.order.user_id and r.product_id == r.order_item.variant.product_id
                    and r.order_item.order.order_status in ("delivered", "returned") and verified_order(r.order_item.order)),
                "order_number": r.order_item.order.order_number})
        return paginator.get_paginated_response(rows)


class AdminReviewStatisticsView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        return Response(ProductReview.objects.aggregate(total=Count("id"),
            pending=Count("id", filter=Q(status="pending")), approved=Count("id", filter=Q(status="approved")),
            rejected=Count("id", filter=Q(status="rejected")),
            average_rating=Avg("rating", filter=Q(status="approved"))))


class AdminReviewModerationView(APIView):
    permission_classes = [IsAdminUser]

    @transaction.atomic
    def post(self, request, pk):
        class Decision(serializers.Serializer):
            status = serializers.ChoiceField(choices=("approved", "rejected"))
            updated_at = serializers.DateTimeField()
        data = Decision(data=request.data)
        data.is_valid(raise_exception=True)
        review = get_object_or_404(ProductReview.objects.select_for_update(of=("self",)).select_related(
            "order_item__order", "order_item__variant"), pk=pk)
        if review.updated_at != data.validated_data["updated_at"]:
            return Response({"detail": "This review changed. Refresh before moderating."}, status=409)
        if data.validated_data["status"] == "approved" and not (
            review.user_id == review.order_item.order.user_id and review.product_id == review.order_item.variant.product_id
            and review.order_item.order.order_status in ("delivered", "returned") and verified_order(review.order_item.order)
        ):
            raise serializers.ValidationError({"status": "Purchase verification requires review."})
        review.status = data.validated_data["status"]
        review.save(update_fields=["status", "updated_at"])
        return Response(review_data(review))
