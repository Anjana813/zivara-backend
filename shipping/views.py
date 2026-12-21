from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import PermissionDenied

from .services import get_customer_shipments
from .serializers import ShipmentSerializer


class CustomerShipmentView(APIView):

    permission_classes = [IsAuthenticated]

    def get(self, request, order_id):

        user = request.user

        if (
            not user.is_active
            or user.is_blocked
            or user.is_admin
            or user.is_staff
            or user.is_superuser
        ):
            raise PermissionDenied(
                "You cannot access customer shipments."
            )

        shipments = get_customer_shipments(
            user=user,
            order_id=order_id
        )

        serializer = ShipmentSerializer(
            shipments,
            many=True
        )

        return Response({
            "shipments": serializer.data
        })