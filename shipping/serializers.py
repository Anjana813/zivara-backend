from rest_framework import serializers

from .models import Shipment, ShipmentTracking


class ShipmentTrackingSerializer(
    serializers.ModelSerializer
):

    class Meta:

        model = ShipmentTracking

        fields = [
            "id",
            "status",
            "description",
            "location",
            "event_at",
            "created_at",
        ]

        read_only_fields = fields


class ShipmentSerializer(
    serializers.ModelSerializer
):

    tracking_history = ShipmentTrackingSerializer(
        many=True,
        read_only=True
    )

    class Meta:

        model = Shipment

        fields = [
            "id",
            "order",
            "return_request",
            "shipment_type",
            "provider",
            "is_test",
            "tracking_number",
            "carrier_name",
            "tracking_url",
            "status",
            "estimated_delivery",
            "shipping_charge",
            "currency",
            "delivered_at",
            "last_synced_at",
            "tracking_history",
            "created_at",
            "updated_at",
        ]

        read_only_fields = fields
