import re
import json

from django.db.models import Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404

from .models import Order
from .invoice import generate_order_invoice

from rest_framework import generics
from rest_framework.pagination import PageNumberPagination
from rest_framework.exceptions import ValidationError
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import PermissionDenied
from rest_framework import status
from rest_framework import serializers
from rest_framework.parsers import (
    JSONParser,
    MultiPartParser,
    FormParser,
)

from accounts.models import Address
from cart.services import is_customer
from .reorder import reorder_to_cart

from .serializers import (
    CheckoutAddressSerializer,
    CheckoutSummarySerializer,
    PlaceCODOrderSerializer,
    OrderDetailSerializer,
    MyOrderListSerializer,
    CancelOrderSerializer,
    ReturnRequestSerializer,
    ReturnRefundInputSerializer,
    ReturnStatusSerializer,

)

from .services import (
    get_checkout_summary,
    create_cod_order,
    cancel_customer_order,
    request_order_refund,
)


class ReorderInputSerializer(serializers.Serializer):
    request_key = serializers.UUIDField()


class CheckoutQuerySerializer(serializers.Serializer):
    coupon_code = serializers.CharField(required=False, allow_blank=True, max_length=100)
    direct_variant_id = serializers.IntegerField(min_value=1, required=False)
    direct_quantity = serializers.IntegerField(min_value=1, max_value=20, required=False)

    def validate(self, attrs):
        if ("direct_variant_id" in attrs) != ("direct_quantity" in attrs):
            raise serializers.ValidationError("Both direct_variant_id and direct_quantity are required.")
        return attrs


class ReorderView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, order_id):
        if not is_customer(request.user):
            raise PermissionDenied("Only customers can reorder.")
        serializer = ReorderInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = reorder_to_cart(request.user, order_id, serializer.validated_data["request_key"])
        return Response(result)


# ==========================================
# 1. CHECKOUT VIEW
# ==========================================

class CheckoutView(APIView):

    permission_classes = [IsAuthenticated]

    def get(self, request):

        user = request.user

        # ==================================
        # VALIDATE CUSTOMER ACCESS
        # ==================================

        if (
            not user.is_active
            or user.is_blocked
            or user.is_admin
            or user.is_staff
            or user.is_superuser
        ):

            raise PermissionDenied(
                "You cannot access customer checkout."
            )

        # ==================================
        # FETCH CHECKOUT SUMMARY
        # ==================================

        query = CheckoutQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        values = query.validated_data
        summary = get_checkout_summary(
            user,
            values.get("coupon_code", "").strip(),
            direct_purchase=(
                {"variant_id": values["direct_variant_id"], "quantity": values["direct_quantity"]}
                if "direct_variant_id" in values else None
            ),
        )

        summary_serializer = CheckoutSummarySerializer(
            summary
        )

        # ==================================
        # FETCH SAVED ADDRESSES
        # ==================================

        addresses = Address.objects.filter(
            user=user
        ).order_by(
            "-is_default",
            "-created_at",
            "-id"
        )

        address_serializer = CheckoutAddressSerializer(
            addresses,
            many=True
        )

        # ==================================
        # RETURN CHECKOUT DETAILS
        # ==================================

        return Response(
            {
                "checkout": summary_serializer.data,

                "addresses": address_serializer.data,

                # Customer communication details
                "customer": {
                    "full_name": user.full_name,

                    "email": user.email,

                    "phone": user.phone,
                },

                # Available payment methods
                "payment_methods": [
                    {
                        "value": "COD",

                        "label": "Cash on Delivery",

                        "enabled": True,
                    },
                    {
                        "value": "Online",

                        "label": "Online Payment",

                        "enabled": True,
                    },
                ],
            },

            status=status.HTTP_200_OK
        )


# ==========================================
# 2. PLACE CASH ON DELIVERY ORDER
# ==========================================

class PlaceCODOrderView(APIView):

    permission_classes = [IsAuthenticated]

    def post(self, request):

        user = request.user

        # ==================================
        # VALIDATE CUSTOMER ACCESS
        # ==================================

        if (
            not user.is_active
            or user.is_blocked
            or user.is_admin
            or user.is_staff
            or user.is_superuser
        ):

            raise PermissionDenied(
                "You cannot place customer orders."
            )

        # ==================================
        # VALIDATE REQUEST DATA
        # ==================================

        serializer = PlaceCODOrderSerializer(
            data=request.data
        )

        serializer.is_valid(
            raise_exception=True
        )

        # ==================================
        # CREATE COD ORDER
        # ==================================

        order, created = create_cod_order(
            user=user,

            address_id=serializer.validated_data[
                "address_id"
            ],

            idempotency_key=serializer.validated_data[
                "idempotency_key"
            ],

            coupon_code=serializer.validated_data.get("coupon_code") or None,
            wallet_amount=serializer.validated_data.get("wallet_amount", 0),
            payment_method=serializer.validated_data.get("payment_method", "COD"),
            direct_purchase=serializer.validated_data.get("direct_purchase"),
        )

        # ==================================
        # RETURN ORDER RESPONSE
        # ==================================

        return Response(
            {
                "message": (
                    "Order placed successfully."
                    if created
                    else "Order already exists."
                ),

                "order": {
                    "id": order.id,

                    "order_number": order.order_number,

                    "order_status": order.order_status,

                    "total_amount": str(
                        order.total_amount
                    ),

                    "shipping_charge": str(
                        order.shipping_charge
                    ),

                    "tax_amount": str(
                        order.tax_amount
                    ),

                    "final_amount": str(
                        order.final_amount
                    ),

                    "coupon_code": order.coupon_code_snapshot,
                    "coupon_discount": str(order.coupon_discount),

                    "payment_method": "Wallet" if serializer.validated_data.get("payment_method") == "Wallet" else "COD",
                    "payments": [{"payment_method": item.payment_method, "payment_status": item.payment_status, "amount": str(item.amount)} for item in order.payments.order_by("id")],

                    "created_at": order.created_at,
                },
            },

            status=(
                status.HTTP_201_CREATED
                if created
                else status.HTTP_200_OK
            )
        )


# ==========================================
# 3. MY ORDERS PAGINATION
# ==========================================

class MyOrdersPagination(PageNumberPagination):

    page_size = 10

    page_size_query_param = "page_size"

    max_page_size = 50


# ==========================================
# 4. MY ORDERS LIST VIEW
# ==========================================

class MyOrdersListView(generics.ListAPIView):

    permission_classes = [IsAuthenticated]

    serializer_class = MyOrderListSerializer

    pagination_class = MyOrdersPagination

    def get_queryset(self):

        user = self.request.user

        # ==================================
        # VALIDATE CUSTOMER ACCESS
        # ==================================

        if (
            not user.is_active
            or user.is_blocked
            or user.is_admin
            or user.is_staff
            or user.is_superuser
        ):

            raise PermissionDenied(
                "You cannot access customer orders."
            )

        # ==================================
        # FETCH CUSTOMER'S OWN ORDERS
        # ==================================

        queryset = Order.objects.filter(
            user=user
        ).prefetch_related(
            "items__variant__product",
            "payments",
            "return_request",
        )

        # ==================================
        # SEARCH ORDERS
        # ==================================

        search = self.request.query_params.get(
            "search", ""
        ).strip()

        if search:

            search_query = Q(
                items__product_name__icontains=search
            )

            # Search using order number
            order_match = re.fullmatch(
                r"(?:ZIV-)?([0-9]{1,18})",
                search,
                flags=re.IGNORECASE
            )

            if order_match:

                order_id = int(
                    order_match.group(1)
                )

                search_query |= Q(id=order_id)

            queryset = queryset.filter(
                search_query
            ).distinct()

        # ==================================
        # FILTER BY ORDER STATUS
        # ==================================

        order_status = self.request.query_params.get(
            "status", ""
        ).strip().lower()

        valid_statuses = {
            value
            for value, label in Order.ORDER_STATUS
        }

        if order_status and order_status != "all":

            if order_status not in valid_statuses:

                raise ValidationError({
                    "status": "Invalid order status."
                })

            queryset = queryset.filter(
                order_status=order_status
            )

        # ==================================
        # SORT ORDERS
        # ==================================

        sort = self.request.query_params.get(
            "sort", "newest"
        ).strip().lower()

        sorting_options = {
            "newest": ("-created_at", "-id"),
            "oldest": ("created_at", "id"),
            "price_low": ("final_amount", "-id"),
            "price_high": ("-final_amount", "-id"),
        }

        if sort not in sorting_options:

            raise ValidationError({
                "sort": "Invalid sorting option."
            })

        queryset = queryset.order_by(
            *sorting_options[sort]
        )

        return queryset



    # ==========================================
# 5. ORDER DETAILS VIEW
# ==========================================

class OrderDetailView(generics.RetrieveAPIView):

    permission_classes = [IsAuthenticated]

    serializer_class = OrderDetailSerializer

    lookup_field = "id"

    lookup_url_kwarg = "order_id"

    def get_queryset(self):

        user = self.request.user

        # ==================================
        # VALIDATE CUSTOMER ACCESS
        # ==================================

        if (
            not user.is_active
            or user.is_blocked
            or user.is_admin
            or user.is_staff
            or user.is_superuser
        ):

            raise PermissionDenied(
                "You cannot access customer orders."
            )

        # ==================================
        # FETCH CUSTOMER'S OWN ORDERS
        # ==================================

        queryset = Order.objects.filter(
            user=user
        ).select_related(
            "shipping_address",
            "return_request",
        ).prefetch_related(
            "items__variant__product",
            "payments",
            "tracking_history",
            "return_request__items__order_item__variant__product",
            "return_request__images",
            "return_request__tracking_history",
        )

        return queryset


    # ==========================================
# 6. CANCEL ORDER VIEW
# ==========================================

class CancelOrderView(APIView):

    permission_classes = [IsAuthenticated]

    def post(self, request, order_id):

        user = request.user

        # ==================================
        # VALIDATE CUSTOMER ACCESS
        # ==================================

        if (
            not user.is_active
            or user.is_blocked
            or user.is_admin
            or user.is_staff
            or user.is_superuser
        ):

            raise PermissionDenied(
                "You cannot cancel customer orders."
            )

        # ==================================
        # VALIDATE CANCELLATION REASON
        # ==================================

        serializer = CancelOrderSerializer(
            data=request.data
        )

        serializer.is_valid(
            raise_exception=True
        )

        # ==================================
        # CANCEL CUSTOMER ORDER
        # ==================================

        order, cancelled_now = cancel_customer_order(
            user=user,

            order_id=order_id,

            reason=serializer.validated_data["reason"],
        )

        # ==================================
        # SERIALIZE UPDATED ORDER
        # ==================================

        order_serializer = OrderDetailSerializer(
            order,

            context={
                "request": request
            }
        )

        # ==================================
        # RETURN RESPONSE
        # ==================================

        return Response(
            {
                "message": (
                    "Order cancelled successfully."
                    if cancelled_now
                    else "Order is already cancelled."
                ),

                "order": order_serializer.data,
            },

            status=status.HTTP_200_OK
        )


# ==========================================
# 8. INVOICE DOWNLOAD VIEW
# ==========================================

class InvoiceDownloadView(APIView):

    permission_classes = [IsAuthenticated]

    def get(self, request, order_id):

        user = request.user

        # ==================================
        # VALIDATE CUSTOMER ACCESS
        # ==================================

        if (
            not user.is_active
            or user.is_blocked
            or user.is_admin
            or user.is_staff
            or user.is_superuser
        ):

            raise PermissionDenied(
                "You cannot download customer invoices."
            )

        # ==================================
        # FETCH CUSTOMER'S OWN ORDER
        # ==================================

        order = get_object_or_404(
            Order.objects.filter(
                user=user
            ).select_related(
                "shipping_address"
            ).prefetch_related(
                "items",
                "payments",
            ),

            id=order_id
        )

        # ==================================
        # VALIDATE ORDER STATUS
        # ==================================

        if order.order_status not in (
            "confirmed",
            "shipped",
            "out_for_delivery",
            "delivered",
            "returned",
        ):

            raise ValidationError({
                "detail": (
                    "Invoice is not available "
                    "for this order."
                )
            })

        # ==================================
        # GENERATE INVOICE PDF
        # ==================================

        pdf_buffer = generate_order_invoice(order)

        # ==================================
        # RETURN PDF DOWNLOAD
        # ==================================

        response = FileResponse(
            pdf_buffer,

            as_attachment=True,

            filename=(
                f"ZIVARA-Invoice-{order.order_number}.pdf"
            ),

            content_type="application/pdf",
        )

        response["Cache-Control"] = "private, no-store"

        return response


# ==========================================
# 9. RETURN & REFUND REQUEST VIEW
# ==========================================

class ReturnRefundView(APIView):

    permission_classes = [IsAuthenticated]

    parser_classes = [
        JSONParser,
        MultiPartParser,
        FormParser,
    ]


    def post(self, request, order_id):

        user = request.user

        # ==================================
        # VALIDATE CUSTOMER ACCESS
        # ==================================

        if (
            not user.is_active
            or user.is_blocked
            or user.is_admin
            or user.is_staff
            or user.is_superuser
        ):

            raise PermissionDenied(
                "You cannot request order returns."
            )


        # ==================================
        # PREPARE REQUEST DATA
        # ==================================

        if hasattr(request.data, "getlist"):

            # Multipart form data

            raw_items = request.data.get("items")

            try:

                items = json.loads(raw_items)

            except (TypeError, ValueError):

                raise ValidationError({
                    "items": (
                        "Provide selected return items "
                        "as a valid JSON array."
                    )
                })

            data = {
                "items": items,
                "return_type": request.data.get("return_type", "refund"),

                "reason": request.data.get(
                    "reason", ""
                ),

                "product_condition": request.data.get(
                    "product_condition"
                ),

                "refund_method": request.data.get(
                    "refund_method"
                ),

                "wallet_refund_agreement": request.data.get(
                    "wallet_refund_agreement", False
                ),

                "declaration_accepted": request.data.get(
                    "declaration_accepted"
                ),

                "images": request.FILES.getlist(
                    "images"
                ),
            }

        else:

            # JSON request

            data = request.data


        # ==================================
        # VALIDATE RETURN REQUEST
        # ==================================

        serializer = ReturnRefundInputSerializer(
            data=data
        )

        serializer.is_valid(
            raise_exception=True
        )


        # ==================================
        # CREATE RETURN & REFUND REQUEST
        # ==================================

        return_request = request_order_refund(
            user=user,

            order_id=order_id,

            validated_data=serializer.validated_data,
        )


        # ==================================
        # SERIALIZE RETURN REQUEST
        # ==================================

        return_serializer = ReturnRequestSerializer(
            return_request,

            context={
                "request": request
            }
        )


        # ==================================
        # RETURN RESPONSE
        # ==================================

        return Response(
            {
                "message": (
                    "Return and refund request "
                    "submitted successfully."
                ),

                "return_request": return_serializer.data,
            },

            status=status.HTTP_201_CREATED
        )

# ==========================================
# RETURN STATUS (CUSTOMER READ ONLY)
# ==========================================

class ReturnStatusView(generics.RetrieveAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = ReturnStatusSerializer
    lookup_field = "id"
    lookup_url_kwarg = "order_id"

    def get_queryset(self):
        user = self.request.user
        if (not user.is_active or user.is_blocked or user.is_admin
                or user.is_staff or user.is_superuser):
            raise PermissionDenied("You cannot access customer returns.")

        return Order.objects.filter(
            user=user, return_request__isnull=False
        ).select_related(
            "return_request", "shipping_address"
        ).prefetch_related(
            "return_request__items__order_item__variant__product",
            "return_request__images",
            "return_request__tracking_history",
        )

    def retrieve(self, request, *args, **kwargs):
        response = super().retrieve(request, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response
