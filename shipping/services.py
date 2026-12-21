import hashlib
import json
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from rest_framework.exceptions import (
    NotFound,
    ValidationError,
    APIException,
)

from orders.models import Order

from .models import Shipment, ShipmentTracking
from .shippo import ShippoService


class TrackingProviderUnavailable(APIException):
    status_code = 503
    default_detail = "Shippo tracking is temporarily unavailable."
    default_code = "tracking_provider_unavailable"


# ==========================================
# 1. SHIPPO STATUS MAPPING
# ==========================================

STATUS_MAPPING = {
    "PRE_TRANSIT": "created",
    "TRANSIT": "in_transit",
    "OUT_FOR_DELIVERY": "out_for_delivery",
    "DELIVERED": "delivered",
    "RETURNED": "returned",
    "FAILURE": "failed",
}


# ==========================================
# 2. GET CUSTOMER SHIPMENTS
# ==========================================

def get_customer_shipments(user, order_id):

    order = Order.objects.filter(
        id=order_id,
        user=user
    ).first()

    if not order:
        raise NotFound("Order not found.")

    return Shipment.objects.filter(
        order=order
    ).prefetch_related(
        "tracking_history"
    ).order_by("-created_at", "-id")


# ==========================================
# 3. FORMAT TRACKING LOCATION
# ==========================================

def format_tracking_location(location):

    if not isinstance(location, dict):
        return ""

    parts = [
        location.get("city"),
        location.get("state"),
        location.get("zip"),
        location.get("country"),
    ]

    return ", ".join(
        str(part) for part in parts if part
    )[:255]


# ==========================================
# 4. PARSE TRACKING DATE
# ==========================================

def parse_tracking_date(value):

    if not value:
        return None

    try:
        event_at = parse_datetime(value)

        if event_at and timezone.is_naive(event_at):

            event_at = timezone.make_aware(event_at)

        return event_at

    except (ValueError, TypeError):
        return None


# ==========================================
# 5. SAVE TRACKING EVENT
# ==========================================

def save_tracking_event(shipment, event):

    if not isinstance(event, dict):
        return

    provider_status = event.get("status")

    if not provider_status:
        return

    status = STATUS_MAPPING.get(
        provider_status,
        "unknown"
    )

    description = event.get("status_details") or ""

    location = format_tracking_location(
        event.get("location")
    )

    event_at = parse_tracking_date(
        event.get("status_date")
    )

    # Generate a unique key for each tracking event

    event_data = {
        "shipment_id": shipment.id,
        "status": provider_status,
        "description": description,
        "location": location,
        "event_at": (
            event_at.isoformat()
            if event_at else None
        ),
    }

    event_key = hashlib.sha256(
        json.dumps(
            event_data,
            sort_keys=True
        ).encode("utf-8")
    ).hexdigest()

    ShipmentTracking.objects.get_or_create(

        event_key=event_key,

        defaults={
            "shipment": shipment,
            "status": status,
            "description": description,
            "location": location,
            "event_at": event_at,
        }
    )


# ==========================================
# 6. SYNCHRONIZE SHIPPO TEST TRACKING
# ==========================================

def sync_shipment_tracking(shipment_id, min_interval_seconds=60):
    """Sync one simulated tracking number, with a short DB-backed lease.

    The lease is acquired before the network request so overlapping admin and
    command invocations cannot send duplicate requests for the same shipment.
    """
    now = timezone.now()
    lease_until = now + timedelta(seconds=40)

    with transaction.atomic():
        shipment = (
            Shipment.objects.select_for_update()
            .filter(id=shipment_id)
            .first()
        )
        if not shipment:
            raise NotFound("Shipment not found.")

        if (
            not shipment.is_test
            or shipment.provider != "shippo"
            or shipment.carrier_name != "shippo"
        ):
            raise ValidationError(
                "Only Shippo simulated shipments can be synchronized."
            )
        if not shipment.tracking_number:
            raise ValidationError("Tracking number is required.")

        if shipment.sync_lock_until and shipment.sync_lock_until > now:
            return {"shipment": shipment, "synced": False, "skip_reason": "sync_in_progress"}

        if (
            shipment.last_synced_at
            and shipment.last_synced_at > now - timedelta(seconds=min_interval_seconds)
        ):
            return {"shipment": shipment, "synced": False, "skip_reason": "recently_synced"}

        tracking_number = shipment.tracking_number
        shipment.sync_lock_until = lease_until
        shipment.save(update_fields=["sync_lock_until", "updated_at"])

    try:
        data = ShippoService().get_test_tracking(tracking_number)
        if not isinstance(data, dict):
            raise TrackingProviderUnavailable("Invalid tracking response.")
        latest_status = data.get("tracking_status")
        if not isinstance(latest_status, dict):
            raise TrackingProviderUnavailable("Tracking status is unavailable.")
        tracking_history = data.get("tracking_history") or []
        if not isinstance(tracking_history, list):
            raise TrackingProviderUnavailable("Invalid tracking history.")
    except Exception as exc:
        with transaction.atomic():
            locked = Shipment.objects.select_for_update().filter(id=shipment_id).first()
            if locked and locked.sync_lock_until == lease_until:
                locked.sync_lock_until = None
                locked.save(update_fields=["sync_lock_until", "updated_at"])
        if isinstance(exc, APIException):
            raise
        raise TrackingProviderUnavailable() from exc

    with transaction.atomic():
        shipment = (
            Shipment.objects.select_for_update()
            .filter(id=shipment_id)
            .first()
        )
        if not shipment:
            raise NotFound("Shipment not found.")
        if (
            not shipment.is_test
            or shipment.provider != "shippo"
            or shipment.carrier_name != "shippo"
            or shipment.tracking_number != tracking_number
            or shipment.sync_lock_until != lease_until
        ):
            raise ValidationError("Shipment configuration changed during synchronization.")

        latest_event_at = parse_tracking_date(latest_status.get("status_date"))
        previous_event_at = (
            shipment.tracking_history.filter(event_at__isnull=False)
            .order_by("-event_at")
            .values_list("event_at", flat=True)
            .first()
        )

        for event in tracking_history:
            save_tracking_event(shipment, event)
        save_tracking_event(shipment, latest_status)

        mapped_status = STATUS_MAPPING.get(latest_status.get("status"))
        is_current = (
            previous_event_at is None
            or (latest_event_at is not None and latest_event_at >= previous_event_at)
        )
        if (
            mapped_status
            and is_current
            and shipment.status != "cancelled"
            and not (
                shipment.status in ("delivered", "returned")
                and mapped_status in ("created", "in_transit", "failed")
            )
        ):
            shipment.status = mapped_status
            if mapped_status == "delivered" and shipment.delivered_at is None:
                shipment.delivered_at = latest_event_at

        shipment.last_synced_at = timezone.now()
        shipment.sync_lock_until = None
        shipment.save(update_fields=[
            "status", "delivered_at", "last_synced_at", "sync_lock_until", "updated_at",
        ])

    return {"shipment": shipment, "synced": True, "skip_reason": None}
