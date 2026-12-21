from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.db import close_old_connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.test import APIClient

from accounts.models import User
from categories.models import Category
from orders.models import Order, OrderItem
from products.models import Product, ProductVariant, StockMovement
from wallet.services import credit_wallet, reserve_wallet_balance, release_wallet_reservation
from wallet.models import Wallet, WalletTransaction
from promotions.models import Coupon, CouponUsage
from promotions.services import reserve_coupon_for_order
from .models import Payment, GatewayPaymentAttempt
from .services import (retry_online_payment, release_online_retry, process_captured_payment,
                       record_failed_online_attempt, _ensure_gateway_order_retryable)


@override_settings(RAZORPAY_KEY_ID="test_key", RAZORPAY_KEY_SECRET="test_secret")
class PaymentRetryTests(TestCase):
    def setUp(self):
        self.token = uuid4()
        self.user = User.objects.create_user(email="retry@example.test", full_name="Retry Customer", password="test")
        self.other = User.objects.create_user(email="other-retry@example.test", full_name="Other", password="test")
        category = Category.objects.create(name="Retry category")
        product = Product.objects.create(name="Retry product", category=category, is_active=True)
        self.variant = ProductVariant.objects.create(product=product, colour="Gold", price="100.00", stock=10)
        self.order = Order.objects.create(user=self.user, total_amount=100, final_amount=100,
            order_status="pending", idempotency_key=uuid4())
        OrderItem.objects.create(order=self.order, variant=self.variant, product_name=product.name,
            variant_details="Gold", quantity=1, unit_price=100, total_price=100)
        self.payment = Payment.objects.create(order=self.order, payment_method="Online", payment_status="failed",
            amount=100, razorpay_order_id="order_retry")
        self.gateway = self.start_patch("payments.services.get_razorpay_client")
        self.gateway.order.fetch.return_value = {"id": "order_retry", "receipt": f"zivara_{self.order.pk}",
            "amount": 10000, "currency": "INR", "status": "attempted", "attempts": 1, "amount_paid": 0}
        self.gateway.order.payments.return_value = {"items": [{"id": "pay_failed", "order_id": "order_retry", "status": "failed"}]}

    def start_patch(self, path):
        patcher = patch(path)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock.return_value

    def retry(self, user, order_id):
        return retry_online_payment(user, order_id, retry_token=self.token)

    def test_concurrent_window_tokens_require_release(self):
        self.retry(self.user, self.order.pk)
        other_token = uuid4()
        with self.assertRaises(ValidationError):
            retry_online_payment(self.user, self.order.pk, retry_token=other_token)
        with self.assertRaises(ValidationError):
            release_online_retry(self.user, self.order.pk, other_token)
        release_online_retry(self.user, self.order.pk, self.token)
        release_online_retry(self.user, self.order.pk, self.token)
        retry_online_payment(self.user, self.order.pk, retry_token=other_token)

    def test_failed_payment_and_window_release_keep_order_pending(self):
        self.retry(self.user, self.order.pk)
        record_failed_online_attempt({"id": "pay_failed", "order_id": "order_retry", "status": "failed",
                                      "amount": 10000, "currency": "INR"})
        release_online_retry(self.user, self.order.pk, self.token)
        self.order.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.order.order_status, "pending")
        self.assertEqual(self.payment.payment_status, "failed")
        self.assertFalse(self.order.tracking_history.filter(status="cancelled").exists())
        self.retry(self.user, self.order.pk)

    def test_cancel_endpoint_requires_explicit_confirmation(self):
        client = APIClient()
        client.force_authenticate(self.user)
        url = "/api/payments/cancel-online-payment/"
        payload = {"idempotency_key": str(self.order.idempotency_key)}
        for data in (payload, {**payload, "confirm_cancel": False}):
            self.assertEqual(client.post(url, data, format="json").status_code, 400)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, "pending")
        response = client.post(url, {**payload, "confirm_cancel": True}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, "cancelled")
        self.assertEqual(self.order.cancellation_reason, "Customer changed payment method.")
        with self.assertRaises(ValidationError):
            self.retry(self.user, self.order.pk)

    def test_explicit_order_cancellation_keeps_order_cancellation_reason(self):
        from orders.services import cancel_customer_order
        cancel_customer_order(self.user, self.order.pk, "Changed my mind")
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, "cancelled")
        self.assertEqual(self.order.cancellation_reason, "Changed my mind")
        self.assertEqual(self.order.tracking_history.filter(status="cancelled").first().description,
                         "Order cancelled by customer.")

    def test_retry_reuses_order_and_duplicate_capture_is_idempotent(self):
        first = self.retry(self.user, self.order.pk)
        second = self.retry(self.user, self.order.pk)
        self.assertEqual(first["order_id"], second["order_id"])
        self.assertEqual(first["razorpay_order_id"], "order_retry")
        self.assertEqual(Order.objects.count(), 1)
        self.gateway.order.create.assert_not_called()
        self.gateway.payment.fetch.return_value = {"id": "pay_ok", "order_id": "order_retry", "amount": 10000,
            "currency": "INR", "status": "captured"}
        for _ in range(2):
            process_captured_payment(self.user, self.order, self.payment, "pay_ok")
        self.order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.order.order_status, "confirmed")
        self.assertEqual(self.variant.stock, 9)
        self.assertEqual(StockMovement.objects.filter(order=self.order, movement_type="deduction").count(), 1)
        self.assertEqual(GatewayPaymentAttempt.objects.filter(payment=self.payment, status="captured").count(), 1)
        with self.assertRaises(ValidationError):
            self.retry(self.user, self.order.pk)

    def test_ownership_cancelled_stock_and_uncertain_gateway_are_rejected(self):
        with self.assertRaises(NotFound):
            self.retry(self.other, self.order.pk)
        self.order.order_status = "cancelled"
        self.order.save(update_fields=["order_status"])
        with self.assertRaises(ValidationError):
            self.retry(self.user, self.order.pk)
        self.order.order_status = "pending"
        self.order.save(update_fields=["order_status"])
        self.variant.stock = 0
        self.variant.save(update_fields=["stock"])
        with self.assertRaises(ValidationError):
            self.retry(self.user, self.order.pk)
        self.variant.stock = 10
        self.variant.save(update_fields=["stock"])
        self.gateway.order.payments.return_value = {"items": [{"order_id": "order_retry", "status": "authorized"}]}
        with self.assertRaises(ValidationError):
            self.retry(self.user, self.order.pk)

    def test_wallet_hold_restored_without_double_debit(self):
        credit_wallet(self.user, 60, operation_reference="retry-test-credit", purpose="legacy")
        reservation = reserve_wallet_balance(self.user, 40, order=self.order, operation_reference="retry-test-hold")
        release_wallet_reservation(reservation.pk)
        self.payment.amount = 60
        self.payment.save(update_fields=["amount"])
        self.gateway.order.fetch.return_value["amount"] = 6000
        Payment.objects.create(order=self.order, payment_method="Wallet", payment_status="cancelled", amount=40)
        self.retry(self.user, self.order.pk)
        self.retry(self.user, self.order.pk)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, "reserved")
        self.gateway.payment.fetch.return_value = {"id": "pay_ok", "order_id": "order_retry", "amount": 6000,
            "currency": "INR", "status": "captured"}
        process_captured_payment(self.user, self.order, self.payment, "pay_ok")
        process_captured_payment(self.user, self.order, self.payment, "pay_ok")
        self.assertEqual(Wallet.objects.get(user=self.user).balance, Decimal("20.00"))
        self.assertEqual(WalletTransaction.objects.filter(order=self.order, transaction_type="debit").count(), 1)

    def test_late_failed_event_does_not_downgrade_paid_and_duplicate_capture_is_flagged(self):
        self.gateway.payment.fetch.return_value = {"id": "pay_ok", "order_id": "order_retry", "amount": 10000,
            "currency": "INR", "status": "captured"}
        process_captured_payment(self.user, self.order, self.payment, "pay_ok")
        self.assertTrue(record_failed_online_attempt({"id": "pay_failed", "order_id": "order_retry", "status": "failed",
            "amount": 10000, "currency": "INR"}))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.payment_status, "paid")
        self.gateway.payment.fetch.return_value["id"] = "pay_extra"
        with self.assertRaises(ValidationError):
            process_captured_payment(self.user, self.order, self.payment, "pay_extra")
        self.assertTrue(GatewayPaymentAttempt.objects.filter(gateway_payment_id="pay_extra", status="duplicate").exists())
        self.payment.refresh_from_db()
        self.order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(self.payment.payment_status, "paid")
        self.assertEqual(self.payment.razorpay_payment_id, "pay_ok")
        self.assertEqual(self.variant.stock, 9)
        self.assertEqual(StockMovement.objects.filter(order=self.order, movement_type="deduction").count(), 1)
        self.assertEqual(GatewayPaymentAttempt.objects.filter(payment=self.payment, status="captured").count(), 1)

    def test_coupon_is_redeemed_once_after_retry(self):
        coupon = Coupon.objects.create(code="RETRY10", discount_type="percentage", discount_value=10, usage_limit=10)
        reserve_coupon_for_order(self.order, coupon.code, Decimal("100.00"))
        self.order.final_amount = Decimal("90.00")
        self.order.save(update_fields=["final_amount"])
        self.payment.amount = Decimal("90.00")
        self.payment.save(update_fields=["amount"])
        self.gateway.order.fetch.return_value["amount"] = 9000
        self.retry(self.user, self.order.pk)
        self.retry(self.user, self.order.pk)
        self.gateway.payment.fetch.return_value = {"id": "pay_ok", "order_id": "order_retry", "amount": 9000,
            "currency": "INR", "status": "captured"}
        process_captured_payment(self.user, self.order, self.payment, "pay_ok")
        process_captured_payment(self.user, self.order, self.payment, "pay_ok")
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(CouponUsage.objects.get(order=self.order).status, "redeemed")

    def test_released_wallet_with_insufficient_balance_and_non_online_orders_cannot_retry(self):
        credit_wallet(self.user, 40, operation_reference="retry-credit", purpose="legacy")
        reservation = reserve_wallet_balance(self.user, 40, order=self.order, operation_reference="retry-hold")
        release_wallet_reservation(reservation.pk)
        from wallet.services import debit_wallet
        debit_wallet(self.user, 40, operation_reference="retry-spend", purpose="legacy")
        self.payment.amount = Decimal("60.00")
        self.payment.save(update_fields=["amount"])
        self.gateway.order.fetch.return_value["amount"] = 6000
        Payment.objects.create(order=self.order, payment_method="Wallet", payment_status="cancelled", amount=40)
        with self.assertRaises(ValidationError):
            self.retry(self.user, self.order.pk)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, "released")
        self.payment.payment_method = "COD"
        self.payment.save(update_fields=["payment_method"])
        with self.assertRaises(ValidationError):
            self.retry(self.user, self.order.pk)


@override_settings(RAZORPAY_KEY_ID="test_key", RAZORPAY_KEY_SECRET="test_secret")
class ConcurrentPaymentRetryTests(TransactionTestCase):
    start_patch = PaymentRetryTests.start_patch

    def setUp(self):
        PaymentRetryTests.setUp(self)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_retries_allow_one_window(self):
        barrier = Barrier(2)
        def retry_in_thread():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                retry_online_payment(User.objects.get(pk=self.user.pk), self.order.pk, retry_token=uuid4())
                return True
            except ValidationError:
                return False
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: retry_in_thread(), range(2)))
        self.assertEqual(sorted(results), [False, True])


class GatewayRetryValidationTests(SimpleTestCase):
    def test_only_failed_attempts_can_be_reopened(self):
        from unittest.mock import Mock
        client = Mock()
        order = {"id": "order_test", "status": "attempted", "attempts": 1, "amount_paid": 0}
        client.order.payments.return_value = {"items": [{"order_id": "order_test", "status": "failed"}]}
        _ensure_gateway_order_retryable(client, order)
        for state in ("authorized", "captured", "created"):
            client.order.payments.return_value = {"items": [{"order_id": "order_test", "status": state}]}
            with self.assertRaises(ValidationError):
                _ensure_gateway_order_retryable(client, order)
        with self.assertRaises(ValidationError):
            _ensure_gateway_order_retryable(client, {**order, "status": "paid", "amount_paid": 10000})

    def test_gateway_timeout_and_incomplete_attempt_history_are_blocked(self):
        from unittest.mock import Mock
        client = Mock()
        order = {"id": "order_test", "status": "attempted", "attempts": 2}
        client.order.payments.side_effect = TimeoutError()
        with self.assertRaises(APIException):
            _ensure_gateway_order_retryable(client, order)
        client.order.payments.side_effect = None
        client.order.payments.return_value = {"items": [{"order_id": "order_test", "status": "failed"}]}
        with self.assertRaises(ValidationError):
            _ensure_gateway_order_retryable(client, order)
