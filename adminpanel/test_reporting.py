from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from uuid import uuid4
from unittest.mock import patch

from django.utils import timezone
from django.test import SimpleTestCase
from rest_framework.test import APITestCase

from accounts.models import User
from categories.models import Category
from orders.models import Order, ReturnRequest
from payments.models import GatewayPaymentAttempt, Payment, RefundAttempt, ReturnRefundBatch, ReturnRefundPortion
from payments.test_support import record_test_capture
from products.models import Product, ProductVariant
from wallet.models import Wallet, WalletTransaction
from .reporting import reporting_window

URL = "/api/adminpanel/dashboard/overview/"


class ReportingWindowTests(SimpleTestCase):
    def test_kolkata_day_and_presets(self):
        now = datetime(2026, 12, 16, 19, tzinfo=dt_timezone.utc)
        for period, first in (("today", "2026-12-17"), ("last_7_days", "2026-12-11"),
                              ("last_30_days", "2026-11-18"), ("month", "2026-12-01"),
                              ("year", "2026-01-01")):
            _, start, stop = reporting_window({"period": period}, now=now)
            self.assertEqual(start.date().isoformat(), first)
            self.assertEqual(stop.isoformat(), "2026-12-18T00:00:00+05:30")


class DashboardReportingTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="report-admin@example.test", full_name="Admin", is_admin=True)
        self.customer = User.objects.create_user(email="report-customer@example.test", full_name="Customer")
        self.client.force_authenticate(self.admin)
        self.now = timezone.now()

    def order(self, total="1500.00", **kwargs):
        return Order.objects.create(user=self.customer, total_amount=total, final_amount=total,
                                    order_status="delivered", **kwargs)

    def payment(self, order, method, amount, **kwargs):
        return Payment.objects.create(order=order, payment_method=method, amount=amount,
                                      payment_status=kwargs.pop("payment_status", "paid"),
                                      paid_at=kwargs.pop("paid_at", self.now), **kwargs)

    def online(self, order, amount):
        payment = self.payment(order, "Online", amount, razorpay_payment_id="pay_" + uuid4().hex,
                               razorpay_order_id="order_" + uuid4().hex)
        record_test_capture(payment)
        return payment

    def wallet_debit(self, order, amount):
        wallet, _ = Wallet.objects.get_or_create(user=self.customer)
        WalletTransaction.objects.create(wallet=wallet, order=order, amount=amount,
                                         transaction_type="debit", purpose="order_payment")
        return wallet

    def report(self, **params):
        response = self.client.get(URL, params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def historical_online(self, order, amount):
        payment = self.payment(order, "Online", amount, razorpay_payment_id="pay_" + uuid4().hex,
                               razorpay_order_id="order_" + uuid4().hex)
        old = self.now - timedelta(days=2)
        Payment.objects.filter(pk=payment.pk).update(created_at=old, paid_at=old)
        return payment

    def capture_response(self, payment):
        return {"id": payment.razorpay_payment_id, "order_id": payment.razorpay_order_id,
                "amount": int(Decimal(str(payment.amount)) * 100), "currency": "INR",
                "status": "captured", "captured": True}

    @patch("adminpanel.reporting.legacy_capture_cutoff")
    @patch("payments.services.get_razorpay_client")
    def test_historical_capture_and_wallet_refund_count_once(self, gateway, cutoff):
        cutoff.return_value = self.now - timedelta(days=1)
        order = self.order("1000.00")
        payment = self.historical_online(order, "1000.00")
        gateway.return_value.payment.fetch.return_value = self.capture_response(payment)
        wallet, _ = Wallet.objects.get_or_create(user=self.customer)
        WalletTransaction.objects.create(wallet=wallet, order=order, amount="1000", transaction_type="credit",
                                         purpose="return_refund")
        data = self.report()
        self.assertEqual(data["financial"]["gross_verified_payments"], "1000.00")
        self.assertEqual(data["financial"]["successful_refunds"], "1000.00")
        self.assertEqual(data["financial"]["net_sales_collections"], "0.00")
        self.assertFalse(GatewayPaymentAttempt.objects.filter(payment=payment).exists())

    @patch("adminpanel.reporting.legacy_capture_cutoff")
    @patch("payments.services.get_razorpay_client")
    def test_historical_insufficient_capture_is_separated(self, gateway, cutoff):
        cutoff.return_value = self.now - timedelta(days=1)
        order = self.order("100.00")
        payment = self.historical_online(order, "100.00")
        gateway.return_value.payment.fetch.return_value = {**self.capture_response(payment), "captured": False}
        wallet, _ = Wallet.objects.get_or_create(user=self.customer)
        WalletTransaction.objects.create(wallet=wallet, order=order, amount="60", transaction_type="credit",
                                         purpose="cancellation_refund")
        data = self.report()
        self.assertEqual(data["financial"]["gross_verified_payments"], "0.00")
        self.assertEqual(data["financial"]["successful_refunds"], "0.00")
        self.assertEqual(data["reconciliation"]["unreconciled_historical"]["online_payment_amount"], "100.00")
        self.assertEqual(data["reconciliation"]["unreconciled_historical"]["associated_wallet_refunds"], "60.00")

    @patch("adminpanel.reporting.legacy_capture_cutoff")
    @patch("payments.services.get_razorpay_client")
    def test_historical_mismatch_or_timeout_fails_closed(self, gateway, cutoff):
        cutoff.return_value = self.now - timedelta(days=1)
        order = self.order("100.00")
        payment = self.historical_online(order, "100.00")
        for response in ({**self.capture_response(payment), "amount": 9999},
                         {**self.capture_response(payment), "order_id": "other"}, TimeoutError()):
            gateway.return_value.payment.fetch.side_effect = response if isinstance(response, Exception) else None
            if not isinstance(response, Exception):
                gateway.return_value.payment.fetch.return_value = response
            self.assertEqual(self.report()["financial"]["gross_verified_payments"], "0.00")

    @patch("adminpanel.reporting.legacy_capture_cutoff")
    @patch("payments.services.get_razorpay_client")
    def test_new_payment_requires_attempt_and_mixed_tenders_count_once(self, gateway, cutoff):
        cutoff.return_value = self.now - timedelta(days=1)
        order = self.order("350.00")
        self.payment(order, "Wallet", "200.00")
        self.wallet_debit(order, "200.00")
        self.historical_online(order, "150.00")
        # This other payment is newer than the cutoff and has no attempt.
        new_order = self.order("100.00")
        self.payment(new_order, "Online", "100.00", razorpay_payment_id="pay_new", razorpay_order_id="order_new")
        payment = order.payments.get(payment_method="Online")
        gateway.return_value.payment.fetch.return_value = self.capture_response(payment)
        wallet, _ = Wallet.objects.get_or_create(user=self.customer)
        WalletTransaction.objects.create(wallet=wallet, order=order, amount="300", transaction_type="credit", purpose="return_refund")
        data = self.report()
        self.assertEqual(data["financial"]["gross_verified_payments"], "350.00")
        self.assertEqual(data["financial"]["successful_refunds"], "300.00")
        self.assertEqual(data["financial"]["net_sales_collections"], "50.00")
        self.assertEqual(gateway.return_value.payment.fetch.call_count, 1)

    def test_permissions_and_empty_financials(self):
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(URL).status_code, (401, 403))
        self.client.force_authenticate(self.customer)
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.admin.is_blocked = True
        self.admin.save(update_fields=["is_blocked"])
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.admin.is_blocked = False
        self.admin.save(update_fields=["is_blocked"])
        data = self.report()
        self.assertEqual(data["orders"]["total"], 0)
        self.assertEqual(data["financial"]["gross_verified_payments"], "0.00")
        self.assertEqual(data["financial"]["successful_refunds"], "0.00")
        self.assertEqual(data["customers"]["total"], 1)

    def test_verified_cod_online_wallet_and_mixed_are_counted_once(self):
        cod = self.order("100.00")
        self.payment(cod, "COD", "100.00", cash_collection_reference="cash-1",
                     cash_collected_at=self.now, cash_collected_by=self.admin)
        unverified = self.order("200.00")
        self.payment(unverified, "COD", "200.00")
        failed = self.order("300.00")
        self.payment(failed, "Online", "300.00", payment_status="failed")
        pending = Order.objects.create(user=self.customer, total_amount="400", final_amount="400", order_status="confirmed")
        self.payment(pending, "COD", "400.00", payment_status="pending", paid_at=None)
        wallet_order = self.order("250.00")
        self.payment(wallet_order, "Wallet", "250.00")
        self.wallet_debit(wallet_order, "250.00")
        mixed = self.order("1500.00")
        self.payment(mixed, "Wallet", "500.00")
        self.wallet_debit(mixed, "500.00")
        self.online(mixed, "1000.00")
        data = self.report()
        f = data["financial"]
        self.assertEqual(f["gross_verified_payments"], "1850.00")
        self.assertEqual(f["external_collections"], "1100.00")
        self.assertEqual(f["wallet_funded_sales"], "750.00")
        self.assertEqual(f["pending_cod_collections"], "400.00")
        self.assertEqual(data["orders"]["total"], 6)
        self.assertEqual(data["reconciliation"]["orders_with_incomplete_payment_evidence"], 1)

    def test_refund_sources_and_historical_paid_amounts(self):
        order = self.order("1500.00")
        wallet_payment = self.payment(order, "Wallet", "500.00", payment_status="partially_refunded")
        wallet = self.wallet_debit(order, "500.00")
        online = self.online(order, "1000.00")
        online.payment_status = "partially_refunded"
        online.save(update_fields=["payment_status"])
        request = ReturnRequest.objects.create(order=order, reason="Test")
        batch = ReturnRefundBatch.objects.create(return_request=request, amount="600", operation_reference=uuid4(), status="successful")
        portion = ReturnRefundPortion.objects.create(batch=batch, payment=wallet_payment, source="Wallet",
                    amount="200", status="successful", operation_reference="wallet-refund")
        WalletTransaction.objects.create(wallet=wallet, order=order, amount="200", transaction_type="credit",
                                         purpose="return_refund", operation_reference=portion.operation_reference)
        online_portion = ReturnRefundPortion.objects.create(batch=batch, payment=online, source="Online",
                    amount="400", status="successful", operation_reference="online-refund")
        RefundAttempt.objects.create(payment=online, return_request=request, portion=online_portion, amount="400",
                                     status="successful", receipt="r1", operation_reference=uuid4(),
                                     gateway_refund_id="rfnd_1", completed_at=self.now)
        RefundAttempt.objects.create(payment=online, return_request=request, amount="50", status="uncertain",
                                     receipt="r2", operation_reference=uuid4())
        RefundAttempt.objects.create(payment=online, return_request=request, amount="30", status="processing",
                                     receipt="r3", operation_reference=uuid4())
        WalletTransaction.objects.create(wallet=wallet, order=order, amount="100", transaction_type="credit",
                                         purpose="referral_reward")
        cancelled = Order.objects.create(user=self.customer, total_amount="100", final_amount="100", order_status="cancelled")
        self.payment(cancelled, "Wallet", "100", payment_status="refunded")
        self.wallet_debit(cancelled, "100")
        WalletTransaction.objects.create(wallet=wallet, order=cancelled, amount="100", transaction_type="credit",
                                         purpose="cancellation_refund")
        f = self.report()["financial"]
        self.assertEqual(f["gross_verified_payments"], "1600.00")
        self.assertEqual(f["successful_refunds"], "700.00")
        self.assertEqual(f["net_sales_collections"], "900.00")
        self.assertEqual(f["pending_refunds"], "30.00")
        self.assertEqual(f["uncertain_refunds"], "50.00")

    def test_booked_snapshots_and_inventory(self):
        order = self.order("1500.00", coupon_discount="100.00", shipping_charge="50.00", tax_amount="25.00")
        # total_amount is the merchandise subtotal.
        order.total_amount = Decimal("1525.00")
        order.save(update_fields=["total_amount"])
        self.online(order, "1500.00")
        category = Category.objects.create(name="Reporting")
        product = Product.objects.create(name="Ring", category=category, is_active=True)
        ProductVariant.objects.create(product=product, colour="Gold", price="100", stock=2, low_stock_threshold=3)
        ProductVariant.objects.create(product=product, colour="Silver", price="100", stock=0)
        Product.objects.create(name="Deleted", category=category, is_deleted=True)
        data = self.report()
        self.assertEqual(data["financial"]["coupon_discounts"], "100.00")
        self.assertEqual(data["financial"]["shipping_charges"], "50.00")
        self.assertEqual(data["financial"]["tax_amount"], "25.00")
        self.assertEqual(data["products"]["total"], 1)
        self.assertEqual(data["products"]["low_stock_variants"], 1)
        self.assertEqual(data["products"]["out_of_stock_variants"], 1)

    def test_timezone_window_and_validation(self):
        _, start, stop = reporting_window({"period": "today"}, now=datetime(2026, 12, 16, 19, tzinfo=dt_timezone.utc))
        self.assertEqual(start.isoformat(), "2026-12-17T00:00:00+05:30")
        self.assertEqual(stop.isoformat(), "2026-12-18T00:00:00+05:30")
        for params in ({"period": "bad"}, {"period": "custom", "start_date": "2026-12-18", "end_date": "2026-12-17"},
                       {"period": "custom", "start_date": "invalid", "end_date": "2026-12-17"}):
            self.assertEqual(self.client.get(URL, params).status_code, 400)
        self.assertEqual(self.report(period="custom", start_date="2026-12-17", end_date="2026-12-17")["range"]["end_date"], "2026-12-17")

    def test_legacy_gateway_refund_is_undated_and_not_duplicated(self):
        order = self.order("100.00")
        payment = self.online(order, "100.00")
        payment.payment_status = "refunded"
        payment.razorpay_refund_id = "legacy_refund"
        payment.save(update_fields=["payment_status", "razorpay_refund_id"])
        data = self.report()
        self.assertEqual(data["financial"]["successful_refunds"], "100.00")
        self.assertEqual(data["reconciliation"]["undated_legacy_gateway_refund_amount"], "100.00")
        request = ReturnRequest.objects.create(order=order, reason="Test")
        RefundAttempt.objects.create(payment=payment, return_request=request, amount="100", status="successful",
                                     receipt="legacy", operation_reference=uuid4(), gateway_refund_id="legacy_refund",
                                     completed_at=self.now)
        self.assertEqual(self.report()["financial"]["successful_refunds"], "100.00")
        self.assertEqual(self.report()["reconciliation"]["undated_legacy_gateway_refund_amount"], "0.00")

    def test_collection_and_refund_dates_are_independent_of_order_date(self):
        before = datetime(2026, 12, 16, 18, 29, tzinfo=dt_timezone.utc)
        start = datetime(2026, 12, 16, 18, 30, tzinfo=dt_timezone.utc)
        order = self.order("100.00")
        Order.objects.filter(pk=order.pk).update(created_at=before)
        payment = self.online(order, "100.00")
        Payment.objects.filter(pk=payment.pk).update(paid_at=start)
        request = ReturnRequest.objects.create(order=order, reason="Test")
        RefundAttempt.objects.create(payment=payment, return_request=request, amount="25",
                                     status="successful", receipt="dated", operation_reference=uuid4(),
                                     completed_at=start)
        data = self.report(period="custom", start_date="2026-12-17", end_date="2026-12-17")
        self.assertEqual(data["orders"]["total"], 0)
        self.assertEqual(data["financial"]["gross_verified_payments"], "100.00")
        self.assertEqual(data["financial"]["successful_refunds"], "25.00")
        self.assertEqual(data["financial"]["merchandise_subtotal"], "0.00")
