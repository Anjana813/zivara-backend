"""Synthetic gateway evidence for tests only."""
from decimal import Decimal

from payments.services import record_verified_gateway_capture


def record_test_capture(payment):
    return record_verified_gateway_capture(payment.pk, payment.razorpay_payment_id, gateway_response={
        "id": payment.razorpay_payment_id, "order_id": payment.razorpay_order_id,
        "amount": int(Decimal(str(payment.amount)) * 100), "currency": "INR", "status": "captured", "captured": True,
    })
