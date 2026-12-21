from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from orders.models import Order, OrderTracking
from payments.models import Payment
from payments.services import get_razorpay_client
from promotions.models import CouponUsage
from promotions.services import release_order_coupon


class Command(BaseCommand):
    help = "Release coupon reservations only after a Razorpay test order is verified closed or expired."

    def handle(self, *args, **options):
        if not (settings.RAZORPAY_KEY_ID or "").startswith("rzp_test_"):
            raise CommandError("Coupon reservation reconciliation requires Razorpay test credentials; no credentials were displayed or changed.")
        client = get_razorpay_client()
        now = timezone.now()
        candidates = CouponUsage.objects.filter(
            status="reserved", reserved_until__lte=now,
            order__payments__payment_method="Online",
        ).select_related("order", "user").distinct().order_by("order_id")
        released = retained = 0
        for candidate in candidates.iterator():
            try:
                payment = Payment.objects.filter(order_id=candidate.order_id, payment_method="Online").first()
                if not payment or payment.payment_status not in ("pending", "failed", "cancelled"):
                    retained += 1
                    continue
                gateway_id = payment.razorpay_order_id
                if not gateway_id:
                    found = client.order.all({"receipt": f"zivara_{candidate.order_id}", "count": 10})
                    matches = [row for row in found.get("items", []) if row.get("receipt") == f"zivara_{candidate.order_id}"]
                    if len(matches) != 1:
                        retained += 1
                        continue
                    gateway_id = matches[0].get("id")
                remote = client.order.fetch(gateway_id)
                if remote.get("id") != gateway_id or remote.get("receipt") != f"zivara_{candidate.order_id}" or remote.get("status") not in ("expired", "cancelled", "closed"):
                    retained += 1
                    continue
                with transaction.atomic():
                    order = Order.objects.select_for_update().get(pk=candidate.order_id)
                    locked_payment = Payment.objects.select_for_update().get(pk=payment.pk)
                    usage = CouponUsage.objects.select_for_update().get(pk=candidate.pk)
                    if usage.status != "reserved" or order.order_status != "pending" or locked_payment.payment_status not in ("pending", "failed", "cancelled"):
                        retained += 1
                        continue
                    order.order_status = "cancelled"
                    order.cancellation_reason = "Online payment session expired before completion."
                    order.save(update_fields=["order_status", "cancellation_reason", "updated_at"])
                    locked_payment.payment_status = "cancelled"
                    locked_payment.save(update_fields=["payment_status", "updated_at"])
                    release_order_coupon(order)
                    OrderTracking.objects.create(order=order, status="cancelled", description="Online payment session expired; coupon reservation released.")
                    released += 1
            except Exception:
                # Gateway uncertainty must leave the reservation in place.
                retained += 1
        self.stdout.write(self.style.SUCCESS(f"Released {released} expired reservation(s); retained {retained} for later reconciliation."))
