"""Shared return and referral timing based on confirmed order delivery history."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.utils import timezone

from .models import OrderTracking, ReturnWindowException


@dataclass(frozen=True)
class ReturnWindow:
    deadline: datetime | None
    is_open: bool
    exception_approved: bool

    @property
    def allows_submission(self):
        return self.is_open or self.exception_approved


def get_return_window(order, *, now=None):
    now = now or timezone.now()
    days = settings.RETURN_WINDOW_DAYS
    delivered = OrderTracking.objects.filter(order=order, status="delivered").order_by(
        "updated_at", "id"
    ).values_list("updated_at", flat=True).first()
    deadline = delivered + timedelta(days=days) if delivered and delivered <= now and days > 0 else None
    exception = ReturnWindowException.objects.filter(order=order, is_active=True).exists()
    return ReturnWindow(deadline, bool(deadline and now < deadline), exception)
