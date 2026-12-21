"""Verify a selected settled online payment with Razorpay. No financial changes."""
from django.core.management.base import BaseCommand, CommandError

from payments.models import Payment
from payments.services import get_razorpay_client, record_verified_gateway_capture
from payments.verification import SETTLED_PAYMENT_STATES, matches_gateway_capture


class Command(BaseCommand):
    help = "Verify one settled payment against Razorpay; use --apply to save capture evidence."

    def add_arguments(self, parser):
        parser.add_argument("--payment-id", type=int, required=True, help="Internal Payment primary key")
        parser.add_argument("--apply", action="store_true", help="Persist verified capture evidence")

    def handle(self, *args, **options):
        payment = Payment.objects.filter(pk=options["payment_id"]).first()
        if (not payment or payment.payment_method != "Online" or not payment.paid_at
                or payment.payment_status not in SETTLED_PAYMENT_STATES
                or not payment.razorpay_payment_id or not payment.razorpay_order_id):
            raise CommandError("A settled online payment with gateway identifiers is required.")
        try:
            response = get_razorpay_client().payment.fetch(payment.razorpay_payment_id, timeout=10)
        except Exception:
            raise CommandError("Gateway verification unavailable; no evidence was saved.") from None
        if not matches_gateway_capture(payment_id=payment.razorpay_payment_id,
                gateway_order_id=payment.razorpay_order_id, amount=payment.amount,
                response=response, allow_refunded=True):
            raise CommandError("Gateway evidence does not match the stored payment.")
        if options["apply"]:
            if not record_verified_gateway_capture(payment.pk, payment.razorpay_payment_id,
                    gateway_response=response, source="reconciliation"):
                raise CommandError("Duplicate capture requires manual reconciliation.")
            self.stdout.write("Verified capture evidence saved.")
        else:
            self.stdout.write("Capture verified. Read-only run; use --apply to save evidence.")
