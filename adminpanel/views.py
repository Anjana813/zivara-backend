from decimal import Decimal
from django.db import transaction
from django.utils import timezone
from django.shortcuts import get_object_or_404

from rest_framework import generics, filters, status
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import ValidationError


from django.db.models import Q, Sum, F, Count, OuterRef, Subquery, IntegerField, Value
from django.db.models.functions import Coalesce, Greatest
import re

from rest_framework_simplejwt.token_blacklist.models import (
    OutstandingToken,
    BlacklistedToken,
)

from accounts.models import (
    User,
    OTPVerification,
    EmailChangeRequest,
)

from accounts.permissions import IsAdminUser
from config.private_media import is_private_admin, private_image_response

from .serializers import CustomerListSerializer
from .pagination import CustomerPagination
from orders.models import Order, OrderTracking
from orders.serializers import OrderDetailSerializer
from orders.services import cancel_customer_order
from payments.models import Payment
from products.models import ProductVariant, StockMovement
from products.inventory import adjust_stock
from .serializers import (
    AdminOrderListSerializer, AdminOrderDetailSerializer, InventoryVariantSerializer,
    StockMovementSerializer, AdminReturnSerializer, AdminReturnTransitionSerializer,
    AdminReturnRefundSerializer, RefundAttemptAdminSerializer, ReturnRefundBatchAdminSerializer,
)
from orders.models import ReturnRequest, ReturnImage
from orders.return_admin import transition_return
from payments.services import start_return_refund


from .models import ShippingSettings
from .serializers import ShippingSettingsSerializer


class AdminPagePagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 50


class DashboardOverviewView(APIView):
    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        if request.user.is_blocked:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Blocked accounts cannot access reporting.")
        from .reporting import dashboard_overview
        return Response(dashboard_overview(request.query_params))


class DashboardAnalyticsView(APIView):
    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        if request.user.is_blocked:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Blocked accounts cannot access reporting.")
        from .analytics import dashboard_analytics
        return Response(dashboard_analytics(request.query_params))


class SalesReportView(APIView):
    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        if request.user.is_blocked:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Blocked accounts cannot access reporting.")
        from .sales_report import (
            SalesReportPagination, ordered_sales_records, parse_sales_parameters, report_order_scope, sales_rows, sales_summary,
        )
        from .reporting import reporting_payment_context

        params = parse_sales_parameters(request.query_params)
        now = timezone.now()
        scope = report_order_scope(params)
        records = ordered_sales_records(params, scope, now=now)
        paginator = SalesReportPagination()
        page = paginator.paginate_queryset(records, request, view=self)
        context = reporting_payment_context()
        response = paginator.get_paginated_response(sales_rows(page, context))
        response.data.update(sales_summary(params, scope, context, now=now))
        return response


class SalesReportExportView(APIView):
    permission_classes = [IsAuthenticated, IsAdminUser]
    export_format = None

    def get(self, request):
        from django.http import FileResponse
        from rest_framework.exceptions import PermissionDenied, ValidationError
        from .sales_export import EXPORT_LIMITS, export_report
        from .sales_report import ordered_sales_records, parse_sales_parameters, report_order_scope
        if request.user.is_blocked:
            raise PermissionDenied("Blocked accounts cannot access reporting.")
        params = parse_sales_parameters(request.query_params)
        now = timezone.now()
        scope = report_order_scope(params)
        records = ordered_sales_records(params, scope, now=now)
        if records.count() > EXPORT_LIMITS[self.export_format]:
            raise ValidationError({"detail": "Too many records for this export. Narrow the filters and try again."})
        output = export_report(self.export_format, params, scope, records, now=now)
        from .reporting import REPORT_TZ
        date = timezone.localtime(now, REPORT_TZ).date().isoformat()
        extension = "xlsx" if self.export_format == "excel" else "pdf"
        content_type = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                        if extension == "xlsx" else "application/pdf")
        response = FileResponse(output, as_attachment=True, filename=f"ZIVARA_Sales_Report_{date}.{extension}",
                                content_type=content_type)
        response["Cache-Control"] = "private, no-store"
        return response


ORDER_TRANSITIONS = {
    "pending": {"confirmed"},
    "confirmed": {"shipped"},
    "shipped": {"out_for_delivery", "delivered"},
    "out_for_delivery": {"delivered"},
}


class AdminOrderListView(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = AdminOrderListSerializer
    pagination_class = AdminPagePagination

    def get_queryset(self):
        queryset = Order.objects.select_related("user").prefetch_related("payments", "items")
        search = self.request.query_params.get("search", "").strip()
        if search:
            query = Q(user__full_name__icontains=search) | Q(user__email__icontains=search) | Q(user__phone__icontains=search)
            match = re.fullmatch(r"(?:ZIV-)?(\d{1,18})", search, re.I)
            if match:
                query |= Q(pk=int(match.group(1)))
            queryset = queryset.filter(query).distinct()
        state = self.request.query_params.get("status", "all").lower()
        if state != "all":
            allowed = {value for value, _ in Order.ORDER_STATUS}
            if state not in allowed:
                raise ValidationError({"status": "Invalid order status."})
            queryset = queryset.filter(order_status=state)
        payment = self.request.query_params.get("payment_status", "").lower()
        if payment:
            allowed = {value for value, _ in Payment.PAYMENT_STATUS}
            if payment not in allowed:
                raise ValidationError({"payment_status": "Invalid payment status."})
            queryset = queryset.filter(payments__payment_status=payment).distinct()
        sorting = self.request.query_params.get("sort", "newest")
        options = {"newest": ("-created_at", "-id"), "oldest": ("created_at", "id"), "amount_low": ("final_amount", "id"), "amount_high": ("-final_amount", "-id")}
        if sorting not in options:
            raise ValidationError({"sort": "Invalid sorting option."})
        return queryset.order_by(*options[sorting])


class AdminOrderDetailView(generics.RetrieveAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = AdminOrderDetailSerializer
    lookup_url_kwarg = "order_id"
    queryset = Order.objects.select_related("user", "shipping_address", "coupon", "return_request").prefetch_related("items__variant__product", "payments", "tracking_history", "return_request__items__order_item__variant__product", "return_request__images", "return_request__tracking_history", "shipments__tracking_history")


class AdminOrderStatusView(APIView):
    permission_classes = [IsAdminUser]

    def patch(self, request, order_id):
        target = request.data.get("order_status")
        if not isinstance(target, str):
            raise ValidationError({"order_status": "Choose a valid order status."})
        with transaction.atomic():
            order = Order.objects.select_for_update().filter(pk=order_id).first()
            if not order:
                return Response({"detail": "Order not found."}, status=404)
            if target not in ORDER_TRANSITIONS.get(order.order_status, set()):
                raise ValidationError({"order_status": f"Cannot transition from {order.order_status} to {target}."})
            if target == "confirmed" or target in {"shipped", "out_for_delivery", "delivered"}:
                payments = list(order.payments.select_for_update().order_by("id"))
                eligible_payment = bool(payments) and all(
                    (payment.payment_method == "COD" and payment.payment_status in ("pending", "paid"))
                    or (payment.payment_method in ("Online", "Wallet") and payment.payment_status == "paid")
                    for payment in payments
                ) and sum((payment.amount for payment in payments), Decimal("0.00")) == order.final_amount
                if not eligible_payment or not order.stock_deducted:
                    raise ValidationError({"detail": "Payment and stock state must be reconciled before fulfillment."})
                cod = next((payment for payment in payments if payment.payment_method == "COD"), None)
                if target == "delivered" and cod and cod.payment_status == "pending":
                    reference = request.data.get("cash_collection_reference")
                    if request.data.get("cash_collected") is not True or not isinstance(reference, str) or not reference.strip() or len(reference) > 128:
                        raise ValidationError({"cash_collected": "Confirm COD cash collection and provide its reference before marking delivery complete."})
                    if Payment.objects.filter(cash_collection_reference=reference.strip()).exclude(pk=cod.pk).exists():
                        raise ValidationError({"cash_collection_reference": "This cash collection reference is already in use."})
                    cod.payment_status = "paid"
                    cod.transaction_id = reference.strip()
                    cod.cash_collection_reference = reference.strip()
                    cod.cash_collected_at = timezone.now()
                    cod.cash_collected_by = request.user
                    cod.paid_at = cod.cash_collected_at
                    cod.save(update_fields=["payment_status", "transaction_id", "cash_collection_reference", "cash_collected_at", "cash_collected_by", "paid_at", "updated_at"])
            order.order_status = target
            order.save(update_fields=["order_status", "updated_at"])
            OrderTracking.objects.create(order=order, status=target, description=f"Order status updated by {request.user.full_name}.")
            if target == "delivered":
                from referrals.eligibility import schedule_referral_evaluation
                schedule_referral_evaluation(order.user_id)
        return Response(AdminOrderDetailSerializer(order, context={"request": request}).data)


class AdminOrderCancelView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, order_id):
        reason = request.data.get("reason", "")
        if not isinstance(reason, str) or len(reason.strip()) < 3 or len(reason) > 500:
            raise ValidationError({"reason": "Provide a cancellation reason between 3 and 500 characters."})
        order = Order.objects.filter(pk=order_id).select_related("user").first()
        if not order:
            return Response({"detail": "Order not found."}, status=404)
        # Reuse customer cancellation's payment checks, idempotency and single stock restoration.
        order, changed = cancel_customer_order(order.user, order_id, reason.strip())
        order.refresh_from_db()
        OrderTracking.objects.filter(order=order, status="cancelled").update(
            description=f"Order cancelled by admin {request.user.full_name}: {reason.strip()}"
        )
        return Response({"message": "Order cancelled." if changed else "Order already cancelled.", "order": AdminOrderDetailSerializer(order, context={"request": request}).data})


class InventoryListView(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = InventoryVariantSerializer
    pagination_class = AdminPagePagination

    def _inventory_queryset(self):
        reserved = StockMovement.objects.filter(variant_id=OuterRef("pk")).order_by().values("variant_id").annotate(total=Sum("reserved_quantity_delta")).values("total")[:1]
        return ProductVariant.objects.filter(product__is_deleted=False).select_related("product", "product__category").annotate(
            reserved_quantity=Coalesce(Subquery(reserved, output_field=IntegerField()), Value(0)),
        ).annotate(
            available_quantity=Greatest(F("stock") - F("reserved_quantity"), Value(0)),
        ).prefetch_related("stock_movements")

    def get_queryset(self):
        queryset = self._inventory_queryset()
        search = self.request.query_params.get("search", "").strip()
        if search:
            queryset = queryset.filter(Q(product__name__icontains=search) | Q(colour__icontains=search) | Q(product__category__name__icontains=search))
        category = self.request.query_params.get("category")
        if category:
            if not category.isascii() or not category.isdigit() or len(category) > 19:
                raise ValidationError({"category": "Invalid category ID."})
            queryset = queryset.filter(product__category_id=int(category))
        state = self.request.query_params.get("stock_status", "all")
        if state == "low":
            queryset = queryset.filter(is_active=True, available_quantity__gt=0, available_quantity__lte=F("low_stock_threshold"))
        elif state == "out":
            queryset = queryset.filter(is_active=True, available_quantity=0)
        elif state == "available":
            queryset = queryset.filter(is_active=True, available_quantity__gt=F("low_stock_threshold"))
        elif state != "all":
            raise ValidationError({"stock_status": "Use all, available, low or out."})
        active = self.request.query_params.get("is_active")
        if active is not None:
            if active.lower() not in ("true", "false"):
                raise ValidationError({"is_active": "Use true or false."})
            queryset = queryset.filter(is_active=active.lower() == "true")
        sorting = self.request.query_params.get("sort", "product_asc")
        options = {
            "product_asc": ("product__name", "colour", "id"),
            "product_desc": ("-product__name", "-colour", "id"),
            "available_low": ("available_quantity", "product__name", "id"),
            "available_high": ("-available_quantity", "product__name", "id"),
            "stock_low": ("stock", "product__name", "id"),
            "stock_high": ("-stock", "product__name", "id"),
        }
        if sorting not in options:
            raise ValidationError({"sort": "Choose a supported inventory sort order."})
        return queryset.order_by(*options[sorting])


class InventoryStatisticsView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        reserved_subquery = StockMovement.objects.filter(variant_id=OuterRef("pk")).order_by().values("variant_id").annotate(total=Sum("reserved_quantity_delta")).values("total")[:1]
        variants = ProductVariant.objects.filter(product__is_deleted=False).annotate(
            reserved_quantity=Coalesce(Subquery(reserved_subquery, output_field=IntegerField()), Value(0)),
        ).annotate(
            available_quantity=Greatest(F("stock") - F("reserved_quantity"), Value(0)),
        )
        summary = variants.aggregate(
            available_units=Sum("available_quantity"),
            reserved_units=Sum("reserved_quantity"),
            low_stock_variants=Count("id", filter=Q(is_active=True, available_quantity__gt=0, available_quantity__lte=F("low_stock_threshold"))),
            out_of_stock_variants=Count("id", filter=Q(is_active=True, available_quantity=0)),
        )
        return Response({
            "total_variants": variants.count(),
            "available_units": summary["available_units"] or 0,
            "reserved_units": summary["reserved_units"] or 0,
            "low_stock_variants": summary["low_stock_variants"],
            "out_of_stock_variants": summary["out_of_stock_variants"],
        })


class InventoryStockView(APIView):
    permission_classes = [IsAdminUser]

    def patch(self, request, variant_id):
        data = request.data
        reference = data.get("operation_reference")
        reason = data.get("reason")
        action = data.get("action")
        if not isinstance(reference, str) or not reference.strip() or len(reference) > 255:
            raise ValidationError({"operation_reference": "A unique operation reference is required."})
        if not isinstance(reason, str) or len(reason.strip()) < 3 or len(reason) > 500:
            raise ValidationError({"reason": "Provide a reason between 3 and 500 characters."})
        if action not in ("add", "reduce", "set"):
            raise ValidationError({"action": "Use add, reduce or set."})
        try:
            quantity = int(data.get("quantity"))
        except (TypeError, ValueError):
            raise ValidationError({"quantity": "Quantity must be a non-negative integer."})
        if quantity < 0:
            raise ValidationError({"quantity": "Quantity cannot be negative."})
        if action in ("add", "reduce") and quantity == 0:
            raise ValidationError({"quantity": "Use a quantity greater than zero."})
        with transaction.atomic():
            variant = ProductVariant.objects.select_for_update().filter(pk=variant_id).first()
            if not variant:
                return Response({"detail": "Variant not found."}, status=404)
            expected_kind = "addition" if action == "add" else "reduction"
            existing = StockMovement.objects.filter(operation_reference=reference.strip()).first()
            if existing:
                expected_change = quantity if action == "add" else -quantity if action == "reduce" else quantity - existing.previous_quantity
                if action == "set":
                    expected_kind = "addition" if expected_change > 0 else "reduction" if expected_change < 0 else "adjustment"
                if (existing.variant_id != variant.pk or existing.changed_quantity != expected_change
                        or existing.movement_type != expected_kind or existing.reserved_quantity_delta != 0
                        or existing.order_id is not None or existing.return_request_id is not None
                        or existing.administrator_id != request.user.pk or existing.reason != reason.strip()):
                    raise ValidationError({"operation_reference": "This reference was already used for a different operation."})
                movement = existing
            else:
                if "low_stock_threshold" in data:
                    threshold = data["low_stock_threshold"]
                    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 0:
                        raise ValidationError({"low_stock_threshold": "Threshold must be a non-negative integer."})
                    variant.low_stock_threshold = threshold
                    variant.save(update_fields=["low_stock_threshold", "updated_at"])
                change = quantity if action == "add" else -quantity if action == "reduce" else quantity - variant.stock
                movement = adjust_stock(
                    variant_id=variant.pk, change=change,
                    reference=reference.strip(),
                    kind="addition" if change > 0 else "reduction" if change < 0 else "adjustment",
                    reason=reason.strip(), administrator=request.user,
                )
        variant = InventoryListView()._inventory_queryset().get(pk=variant.pk)
        return Response({"variant": InventoryVariantSerializer(variant).data, "movement": StockMovementSerializer(movement).data})


class InventoryMovementListView(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = StockMovementSerializer
    pagination_class = AdminPagePagination

    def get_queryset(self):
        return StockMovement.objects.filter(variant_id=self.kwargs["variant_id"]).select_related("variant__product", "administrator", "order").order_by("-created_at", "-id")


class AdminReturnListView(generics.ListAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = AdminReturnSerializer
    pagination_class = AdminPagePagination

    def get_queryset(self):
        queryset = ReturnRequest.objects.select_related("order", "order__user").prefetch_related(
            "order__payments", "items__order_item__variant__product",
            "items__replacement_variant__product", "images", "tracking_history", "refund_attempts",
            "refund_batches__portions__gateway_attempts",
        )
        search = self.request.query_params.get("search", "").strip()
        if search:
            query = Q(reason__icontains=search) | Q(order__user__full_name__icontains=search) | Q(order__user__email__icontains=search)
            match = re.fullmatch(r"(?:RET-)?(\d{1,18})", search, re.I)
            if match:
                query |= Q(pk=int(match.group(1)))
            match = re.fullmatch(r"ZIV-(\d{1,18})", search, re.I)
            if match:
                query |= Q(order_id=int(match.group(1)))
            queryset = queryset.filter(query).distinct()
        status_filter = self.request.query_params.get("status", "all").lower()
        if status_filter != "all":
            allowed = {value for value, _ in ReturnRequest.RETURN_STATUS}
            if status_filter not in allowed:
                raise ValidationError({"status": "Invalid return status."})
            queryset = queryset.filter(status=status_filter)
        return_type = self.request.query_params.get("return_type", "all").lower()
        if return_type != "all":
            if return_type not in {value for value, _ in ReturnRequest.RETURN_TYPE}:
                raise ValidationError({"return_type": "Use refund or exchange."})
            queryset = queryset.filter(return_type=return_type)
        refund_status = self.request.query_params.get("refund_status", "").lower()
        if refund_status:
            if refund_status not in {value for value, _ in ReturnRequest.REFUND_STATUS}:
                raise ValidationError({"refund_status": "Invalid refund status."})
            queryset = queryset.filter(refund_status=refund_status)
        sorting = self.request.query_params.get("sort", "newest")
        options = {"newest": ("-created_at", "-id"), "oldest": ("created_at", "id")}
        if sorting not in options:
            raise ValidationError({"sort": "Use newest or oldest."})
        return queryset.order_by(*options[sorting])


class AdminReturnDetailView(generics.RetrieveAPIView):
    permission_classes = [IsAdminUser]
    serializer_class = AdminReturnSerializer
    lookup_url_kwarg = "return_id"
    queryset = ReturnRequest.objects.select_related("order", "order__user").prefetch_related(
        "order__payments", "items__order_item__variant__product",
        "items__replacement_variant__product", "images", "tracking_history", "refund_attempts",
        "refund_batches__portions__gateway_attempts",
    )


class AdminReturnTransitionView(APIView):
    permission_classes = [IsAdminUser]

    def patch(self, request, return_id):
        serializer = AdminReturnTransitionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        inspection_items = data.get("items")
        if inspection_items is not None:
            normalized = []
            for item in inspection_items:
                if set(item) != {"id", "resellable_quantity"}:
                    raise ValidationError({"items": "Each inspection item requires id and resellable_quantity."})
                normalized.append(item)
            inspection_items = normalized
        result = transition_return(
            return_id, target=data["status"], administrator=request.user,
            response=data.get("admin_response", ""),
            pickup_scheduled_at=data.get("pickup_scheduled_at"),
            inspection_items=inspection_items,
        )
        return Response(AdminReturnSerializer(result, context={"request": request}).data)


class AdminReturnRefundView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, return_id):
        serializer = AdminReturnRefundSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return_request = ReturnRequest.objects.select_related("order").filter(pk=return_id).first()
        if not return_request:
            return Response({"detail": "Return request not found."}, status=404)
        if return_request.refund_method == "wallet":
            from wallet.services import process_return_wallet_refund
            try:
                updated, tx = process_return_wallet_refund(
                    return_id=return_id, amount=serializer.validated_data["amount"],
                    operation_reference=str(serializer.validated_data["operation_reference"]), administrator=request.user,
                )
            except ValueError as exc:
                raise ValidationError({"detail": str(exc)})
            data = AdminReturnSerializer(
                ReturnRequest.objects.select_related("order", "order__user").prefetch_related(
                    "order__payments", "items__order_item__variant__product", "images", "tracking_history", "refund_attempts", "refund_batches__portions__gateway_attempts",
                ).get(pk=return_id), context={"request": request}
            ).data
            return Response({"message": "Wallet refund credited.", "wallet_transaction_reference": tx.operation_reference,
                "return_request": data}, status=status.HTTP_200_OK)
        attempt = start_return_refund(
            return_id=return_id, amount=serializer.validated_data["amount"],
            operation_reference=serializer.validated_data["operation_reference"],
            administrator=request.user,
        )
        data = AdminReturnSerializer(
            ReturnRequest.objects.select_related("order", "order__user").prefetch_related(
                "order__payments", "items__order_item__variant__product", "items__replacement_variant__product",
                "images", "tracking_history", "refund_attempts", "refund_batches__portions__gateway_attempts",
            ).get(pk=return_id), context={"request": request}
        ).data
        if isinstance(attempt, dict):
            batch = attempt["batch"]
            result_status = status.HTTP_202_ACCEPTED if batch.status in ("processing", "uncertain") else status.HTTP_200_OK
            return Response({
                "refund_batch": ReturnRefundBatchAdminSerializer(batch).data,
                "refund_attempt": RefundAttemptAdminSerializer(attempt["refund_attempt"]).data if attempt["refund_attempt"] else None,
                "return_request": data,
            }, status=result_status)
        result_status = status.HTTP_202_ACCEPTED if attempt.status in ("processing", "uncertain") else status.HTTP_200_OK
        return Response({"refund_attempt": RefundAttemptAdminSerializer(attempt).data,
                         "return_request": data}, status=result_status)


class AdminReturnEvidenceView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request, image_id):
        if not is_private_admin(request.user):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied()
        evidence = get_object_or_404(ReturnImage, pk=image_id)
        return private_image_response(evidence.image, "return_evidence")


# =========================================
# CUSTOMER LIST, SEARCH AND PAGINATION
# =========================================

class CustomerListView(generics.ListAPIView):

    serializer_class = CustomerListSerializer

    permission_classes = [IsAdminUser]

    pagination_class = CustomerPagination

    filter_backends = [filters.SearchFilter]

    search_fields = [
        "full_name",
        "email",
        "phone",
    ]

    def get_queryset(self):

        return User.objects.filter(
            is_admin=False,
            is_staff=False,
            is_superuser=False
        ).order_by(
            "-created_at",
            "-id"
        )


# =========================================
# BLOCK CUSTOMER
# =========================================

class BlockCustomerView(generics.GenericAPIView):

    serializer_class = CustomerListSerializer

    permission_classes = [IsAdminUser]

    @transaction.atomic
    def patch(self, request, pk, *args, **kwargs):

        customer = get_object_or_404(
            User.objects.select_for_update().filter(
                is_admin=False,
                is_staff=False,
                is_superuser=False
            ),
            pk=pk
        )

        if customer.is_blocked:

            return Response(
                {
                    "message": "Customer is already blocked.",
                    "customer": self.get_serializer(customer).data,
                },
                status=status.HTTP_200_OK
            )

        # Block customer
        customer.is_blocked = True

        # Invalidate existing JWT tokens
        customer.token_version += 1

        customer.save(
            update_fields=[
                "is_blocked",
                "token_version",
                "updated_at",
            ]
        )

        # Blacklist existing refresh tokens
        outstanding_tokens = OutstandingToken.objects.filter(
            user=customer
        )

        for token in outstanding_tokens:

            BlacklistedToken.objects.get_or_create(
                token=token
            )

        # Invalidate pending password reset requests
        OTPVerification.objects.filter(
            user=customer,
            purpose="password_reset"
        ).delete()

        # Invalidate pending email change requests
        EmailChangeRequest.objects.filter(
            user=customer
        ).delete()

        return Response(
            {
                "message": "Customer blocked successfully.",
                "customer": self.get_serializer(customer).data,
            },
            status=status.HTTP_200_OK
        )


# =========================================
# UNBLOCK CUSTOMER
# =========================================

class UnblockCustomerView(generics.GenericAPIView):

    serializer_class = CustomerListSerializer

    permission_classes = [IsAdminUser]

    @transaction.atomic
    def patch(self, request, pk, *args, **kwargs):

        customer = get_object_or_404(
            User.objects.select_for_update().filter(
                is_admin=False,
                is_staff=False,
                is_superuser=False
            ),
            pk=pk
        )

        if not customer.is_blocked:

            return Response(
                {
                    "message": "Customer is already unblocked.",
                    "customer": self.get_serializer(customer).data,
                },
                status=status.HTTP_200_OK
            )

        # Unblock customer
        customer.is_blocked = False

        customer.save(
            update_fields=[
                "is_blocked",
                "updated_at",
            ]
        )

        return Response(
            {
                "message": "Customer unblocked successfully.",
                "customer": self.get_serializer(customer).data,
            },
            status=status.HTTP_200_OK
        )
class ShippingSettingsView(generics.RetrieveUpdateAPIView):

    serializer_class = ShippingSettingsSerializer
    permission_classes = [IsAdminUser]

    def get_object(self):
        settings, _ = ShippingSettings.objects.get_or_create(id=1)

        self.check_object_permissions(self.request, settings)

        return settings
