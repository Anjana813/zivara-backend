from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from accounts.models import User
from orders.models import Order
from payments.models import GatewayPaymentAttempt, Payment
from payments.services import get_verified_order_payment_totals, record_verified_gateway_capture
from payments.test_support import record_test_capture
from payments.verification import matches_gateway_capture
from wallet.models import Wallet, WalletTransaction


class CaptureEvidenceTests(SimpleTestCase):
    def test_capture_requires_matching_complete_gateway_response(self):
        response = {"id": "pay_1", "order_id": "order_1", "amount": 10000,
                    "currency": "INR", "status": "captured", "captured": True}
        def valid(data, **kwargs):
            return matches_gateway_capture(payment_id="pay_1", gateway_order_id="order_1",
                amount=Decimal("100.00"), response=data, **kwargs)
        self.assertTrue(valid(response))
        for field, value in (("id", "other"), ("order_id", "other"), ("amount", 9999),
                             ("currency", "USD"), ("status", "authorized"), ("captured", False)):
            with self.subTest(field=field):
                self.assertFalse(valid({**response, field: value}))
        self.assertFalse(valid({**response, "status": "refunded"}))
        self.assertTrue(valid({**response, "status": "refunded"}, allow_refunded=True))
        self.assertFalse(valid(None))


class PaymentEvidenceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="evidence@example.test", full_name="Evidence")
        self.order = Order.objects.create(user=self.user, total_amount="100", final_amount="100")
        self.payment = Payment.objects.create(order=self.order, payment_method="Online", payment_status="paid",
            amount="100", paid_at=timezone.now(), razorpay_payment_id="pay_evidence", razorpay_order_id="order_evidence")

    def total(self):
        return get_verified_order_payment_totals(self.order, self.order.payments.all())[0]

    @patch("payments.services.get_razorpay_client")
    def test_missing_mismatched_and_duplicate_evidence_fail_closed_without_network(self, gateway):
        self.assertEqual(self.total(), 0)
        record_test_capture(self.payment)
        self.assertEqual(self.total(), Decimal("100"))
        attempt = GatewayPaymentAttempt.objects.get(payment=self.payment)
        for field, value in (("verified_order_id", "other"), ("verified_currency", "USD"),
                             ("verified_at", None), ("amount", Decimal("99")), ("status", "failed")):
            original = getattr(attempt, field)
            GatewayPaymentAttempt.objects.filter(pk=attempt.pk).update(**{field: value})
            self.assertEqual(self.total(), 0, field)
            GatewayPaymentAttempt.objects.filter(pk=attempt.pk).update(**{field: original})
        GatewayPaymentAttempt.objects.create(payment=self.payment, gateway_payment_id="pay_duplicate",
                                             status="duplicate", amount="100")
        self.assertEqual(self.total(), 0)
        gateway.assert_not_called()

    def test_reconciliation_requires_independent_matching_capture(self):
        response = {"id": "pay_evidence", "order_id": "order_evidence", "amount": 10000,
                    "currency": "INR", "status": "captured", "captured": True}
        with self.assertRaises(ValidationError):
            record_verified_gateway_capture(self.payment.pk, "pay_evidence",
                gateway_response={**response, "currency": "USD"}, source="reconciliation")
        self.assertFalse(GatewayPaymentAttempt.objects.filter(payment=self.payment).exists())
        record_verified_gateway_capture(self.payment.pk, "pay_evidence",
            gateway_response={**response, "status": "refunded"}, source="reconciliation")
        self.assertEqual(self.total(), Decimal("100"))
        self.payment.payment_status = "pending"
        self.payment.save(update_fields=["payment_status"])
        self.assertEqual(self.total(), 0)

    def test_mixed_wallet_requires_owned_exact_debit(self):
        self.payment.amount = Decimal("60")
        self.payment.save(update_fields=["amount"])
        record_test_capture(self.payment)
        Payment.objects.create(order=self.order, payment_method="Wallet", payment_status="paid",
                               paid_at=timezone.now(), amount="40")
        other = User.objects.create_user(email="other-evidence@example.test", full_name="Other")
        wallet, _ = Wallet.objects.get_or_create(user=other)
        WalletTransaction.objects.create(wallet=wallet, order=self.order, amount="40",
            transaction_type="debit", purpose="order_payment")
        self.assertEqual(self.total(), Decimal("60"))
        wallet, _ = Wallet.objects.get_or_create(user=self.user)
        WalletTransaction.objects.filter(order=self.order).update(wallet=wallet)
        self.assertEqual(self.total(), Decimal("100"))
