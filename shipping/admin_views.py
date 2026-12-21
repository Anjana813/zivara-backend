from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404

from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import IsAdminUser
from orders.models import Order, ReturnRequest

from .models import Shipment
from .serializers import ShipmentSerializer
from .services import sync_shipment_tracking
from .shippo import ShippoService


class AdminShipmentPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 50


class AdminShipmentListCreateView(APIView):
    permission_classes = [IsAdminUser]
    pagination_class = AdminShipmentPagination

    def get(self, request):
        queryset = Shipment.objects.select_related(
            "order", "return_request"
        ).prefetch_related("tracking_history")

        order_id = request.query_params.get("order_id")
        return_id = request.query_params.get("return_request_id")
        shipment_type = request.query_params.get("shipment_type")
        current_status = request.query_params.get("status")
        search = request.query_params.get("search", "").strip()

        if order_id:
            if not order_id.isdigit():
                raise ValidationError({"order_id": "Enter a valid order id."})
            queryset = queryset.filter(order_id=int(order_id))
        if return_id:
            if not return_id.isdigit():
                raise ValidationError({"return_request_id": "Enter a valid return id."})
            queryset = queryset.filter(return_request_id=int(return_id))
        if shipment_type:
            allowed = {value for value, _ in Shipment.SHIPMENT_TYPE}
            if shipment_type not in allowed:
                raise ValidationError({"shipment_type": "Invalid shipment type."})
            queryset = queryset.filter(shipment_type=shipment_type)
        if current_status:
            allowed = {value for value, _ in Shipment.SHIPMENT_STATUS}
            if current_status not in allowed:
                raise ValidationError({"status": "Invalid shipment status."})
            queryset = queryset.filter(status=current_status)
        if search:
            query = Q(tracking_number__icontains=search) | Q(
                order__user__full_name__icontains=search
            ) | Q(order__user__email__icontains=search)
            if search.isdigit():
                query |= Q(order_id=int(search))
            queryset = queryset.filter(query).distinct()

        paginator = self.pagination_class()
        page = paginator.paginate_queryset(queryset.order_by("-created_at", "-id"), request)
        return paginator.get_paginated_response(
            ShipmentSerializer(page, many=True, context={"request": request}).data
        )

    def post(self, request):
        order_id = request.data.get("order_id")
        return_id = request.data.get("return_request_id")
        shipment_type = request.data.get("shipment_type")
        tracking_number = request.data.get("tracking_number")

        if not isinstance(order_id, int) or isinstance(order_id, bool):
            raise ValidationError({"order_id": "A valid order id is required."})
        if not isinstance(shipment_type, str) or shipment_type not in {"forward", "reverse", "exchange"}:
            raise ValidationError({"shipment_type": "Choose forward, reverse or exchange."})
        if not isinstance(tracking_number, str) or tracking_number not in ShippoService.TEST_TRACKING_NUMBERS:
            raise ValidationError({"tracking_number": "Choose a supported Shippo test tracking number."})

        with transaction.atomic():
            order = get_object_or_404(
                Order.objects.select_for_update(), pk=order_id
            )
            return_request = None
            if shipment_type == "forward":
                if return_id not in (None, "", 0):
                    raise ValidationError({"return_request_id": "Forward shipments cannot link to a return."})
                if order.order_status not in {"confirmed", "shipped", "out_for_delivery", "delivered"}:
                    raise ValidationError({"detail": "A forward test shipment requires a confirmed order."})
            else:
                if not isinstance(return_id, int) or isinstance(return_id, bool):
                    raise ValidationError({"return_request_id": "A return request is required."})
                return_request = get_object_or_404(
                    ReturnRequest.objects.select_for_update(), pk=return_id
                )
                if return_request.order_id != order.id:
                    raise ValidationError({"return_request_id": "The return request does not belong to this order."})
                if shipment_type == "reverse":
                    if return_request.status not in {"approved", "pickup_scheduled"}:
                        raise ValidationError({"detail": "Return pickup tracking requires an approved return."})
                elif (
                    return_request.return_type != "exchange"
                    or return_request.status != "replacement_preparing"
                ):
                    raise ValidationError({"detail": "Replacement tracking requires an exchange being prepared."})

            existing = Shipment.objects.select_for_update().filter(
                order=order,
                return_request=return_request,
                shipment_type=shipment_type,
            ).order_by("id").first()
            if existing:
                if existing.is_test and existing.provider == "shippo":
                    return Response(
                        {**ShipmentSerializer(existing, context={"request": request}).data,
                         "already_exists": True},
                        status=status.HTTP_200_OK,
                    )
                raise ValidationError({"detail": "A shipment is already recorded for this shipment type."})

            shipment = Shipment.objects.create(
                order=order,
                return_request=return_request,
                shipment_type=shipment_type,
                provider="shippo",
                is_test=True,
                carrier_name="shippo",
                tracking_number=tracking_number,
                status="pending",
            )

        return Response(
            ShipmentSerializer(shipment, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class AdminShipmentSyncView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, shipment_id):
        result = sync_shipment_tracking(shipment_id)
        response_data = ShipmentSerializer(
            result["shipment"], context={"request": request}
        ).data
        response_data["sync_result"] = (
            "synced" if result["synced"] else "skipped"
        )
        if result["skip_reason"]:
            response_data["skip_reason"] = result["skip_reason"]
        return Response(response_data)

