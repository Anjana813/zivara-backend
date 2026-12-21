from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import User
from categories.models import Category
from orders.models import Order, OrderItem, ReturnRequest
from payments.models import GatewayPaymentAttempt, Payment, RefundAttempt
from payments.test_support import record_test_capture
from products.models import Product, ProductVariant
from wallet.models import Wallet, WalletTransaction

URL = "/api/adminpanel/sales-report/"
OVERVIEW = "/api/adminpanel/dashboard/overview/"


class SalesReportTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="sales-admin@example.test", full_name="Admin", is_admin=True)
        self.user = User.objects.create_user(email="sales-customer@example.test", full_name="Anika Shah")
        self.client.force_authenticate(self.admin)
        self.now = timezone.now()
        self.wallet, _ = Wallet.objects.get_or_create(user=self.user)

    def order(self, subtotal="100", discount="0", shipping="0", tax="0", status="delivered"):
        final = Decimal(subtotal) - Decimal(discount) + Decimal(shipping) + Decimal(tax)
        return Order.objects.create(user=self.user, total_amount=subtotal, coupon_discount=discount,
                                    shipping_charge=shipping, tax_amount=tax, final_amount=final,
                                    order_status=status, coupon_code_snapshot="SAVE" if Decimal(discount) else "")

    def pay(self, order, method, amount, *, verified=True):
        fields = {"order": order, "payment_method": method, "amount": amount,
                  "payment_status": "paid" if verified else "pending", "paid_at": self.now if verified else None}
        if method == "COD" and verified:
            fields.update(cash_collection_reference=uuid4().hex, cash_collected_at=self.now, cash_collected_by=self.admin)
        if method == "Online":
            fields.update(razorpay_payment_id="pay_" + uuid4().hex, razorpay_order_id="order_" + uuid4().hex)
        payment = Payment.objects.create(**fields)
        if verified and method == "Online":
            record_test_capture(payment)
        if verified and method == "Wallet":
            WalletTransaction.objects.create(wallet=self.wallet, order=order, amount=amount,
                                             transaction_type="debit", purpose="order_payment")
        return payment

    def refund(self, order, payment, amount):
        request = ReturnRequest.objects.get_or_create(order=order, defaults={"reason": "Test"})[0]
        return RefundAttempt.objects.create(payment=payment, return_request=request, amount=amount,
            status="successful", completed_at=self.now, receipt=uuid4().hex[:30], operation_reference=uuid4())

    def get_report(self, **params):
        response = self.client.get(URL, params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_permissions_empty_and_validation(self):
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(URL).status_code, (401, 403))
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.client.force_authenticate(self.admin)
        self.admin.is_blocked = True
        self.admin.save(update_fields=["is_blocked"])
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.admin.is_blocked = False
        self.admin.save(update_fields=["is_blocked"])
        data = self.get_report()
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["summary"]["gross_verified_payments"], "0.00")
        for params in ({"page": 0}, {"page_size": 51}, {"sort": "wrong"}, {"payment_method": "cash"},
                       {"period": "custom", "start_date": "2026-12-20", "end_date": "2026-12-19"},
                       {"period": "today", "start_date": "2026-12-01"}, {"unknown": "x"}):
            self.assertEqual(self.client.get(URL, params).status_code, 400)

    def test_summary_matches_overview_and_mixed_refunds_are_not_duplicated(self):
        order = self.order("400", discount="40", shipping="30", tax="10")
        online = self.pay(order, "Online", "250")
        self.pay(order, "Wallet", "150")
        self.refund(order, online, "50")
        WalletTransaction.objects.create(wallet=self.wallet, order=order, amount="70", transaction_type="credit", purpose="return_refund")
        WalletTransaction.objects.create(wallet=self.wallet, order=order, amount="100", transaction_type="credit", purpose="referral_reward")
        second = self.order("200", status="cancelled")
        self.pay(second, "COD", "100")
        self.pay(second, "Wallet", "100")
        WalletTransaction.objects.create(wallet=self.wallet, order=second, amount="200", transaction_type="credit", purpose="cancellation_refund")
        unpaid = self.order("500")
        self.pay(unpaid, "Online", "500", verified=False)
        category = Category.objects.create(name="Rings")
        product = Product.objects.create(name="Ring", category=category)
        variant = ProductVariant.objects.create(product=product, colour="Gold", price="200", stock=5)
        OrderItem.objects.create(order=order, variant=variant, product_name="Ring", quantity=2, unit_price="200", total_price="400")
        data = self.get_report()
        overview = self.client.get(OVERVIEW).data
        for key in ("gross_verified_payments", "successful_refunds", "net_sales_collections",
                    "coupon_discounts", "shipping_charges", "tax_amount", "external_collections", "wallet_funded_sales"):
            self.assertEqual(data["summary"][key], overview["financial"][key])
        self.assertEqual(data["summary"]["gross_verified_payments"], "600.00")
        self.assertEqual(data["summary"]["successful_refunds"], "320.00")
        self.assertEqual(data["summary"]["gross_merchandise_subtotal"], "400.00")
        rows = {r["order_id"]: r for r in data["results"]}
        self.assertEqual(rows[order.pk]["product_quantity"], 2)
        self.assertEqual(rows[order.pk]["coupon_code"], "SAVE")
        self.assertEqual(rows[order.pk]["payment_method"], "Mixed")
        self.assertEqual(rows[order.pk]["net_collected_amount"], "280.00")
        self.assertEqual(rows[second.pk]["net_collected_amount"], "0.00")
        self.assertEqual(rows[unpaid.pk]["verified_paid_amount"], "0.00")
        mixed = self.get_report(payment_method="mixed")
        self.assertEqual(mixed["count"], 2)
        self.assertEqual(mixed["summary"]["gross_verified_payments"], "600.00")

    def test_search_sort_pagination_and_period_basis(self):
        first = self.order("100")
        self.pay(first, "COD", "100")
        second = self.order("200")
        self.pay(second, "Online", "200")
        old = self.now - timedelta(days=40)
        Order.objects.filter(pk=first.pk).update(created_at=old)
        data = self.get_report(period="last_30_days", search="Anika", sort="amount_desc", page_size=1)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["order_id"], second.pk)
        # Both payments were collected in this period, although one order is older.
        self.assertEqual(data["summary"]["gross_verified_payments"], "300.00")
        data = self.get_report(search=first.order_number, payment_method="cod")
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["order_id"], first.pk)
        page = self.get_report(sort="amount_asc", page_size=1, page=2)
        self.assertEqual(page["results"][0]["order_id"], second.pk)
        self.assertIsNotNone(page["previous"])

    def test_custom_kolkata_boundary_and_negative_net(self):
        before = datetime(2026, 12, 16, 18, 29, tzinfo=dt_timezone.utc)
        start = datetime(2026, 12, 16, 18, 30, tzinfo=dt_timezone.utc)
        old = self.order("100")
        current = self.order("50")
        Order.objects.filter(pk=old.pk).update(created_at=before)
        Order.objects.filter(pk=current.pk).update(created_at=start)
        payment = self.pay(old, "COD", "100")
        Payment.objects.filter(pk=payment.pk).update(paid_at=before)
        payment = self.pay(current, "COD", "50")
        Payment.objects.filter(pk=payment.pk).update(paid_at=start)
        credit = WalletTransaction.objects.create(wallet=self.wallet, order=old, amount="100",
            transaction_type="credit", purpose="cancellation_refund")
        WalletTransaction.objects.filter(pk=credit.pk).update(created_at=start)
        data = self.get_report(period="custom", start_date="2026-12-17", end_date="2026-12-17")
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["order_id"], current.pk)
        self.assertEqual(data["summary"]["net_sales_collections"], "-50.00")

    @patch("adminpanel.reporting.legacy_capture_cutoff")
    @patch("payments.services.get_razorpay_client")
    def test_historical_capture_is_verified_once_and_unresolved_refunds_held(self, gateway, cutoff):
        cutoff.return_value = self.now - timedelta(days=1)
        order = self.order("100")
        payment = self.pay(order, "Online", "100", verified=False)
        old = self.now - timedelta(days=2)
        Payment.objects.filter(pk=payment.pk).update(payment_status="paid", paid_at=old, created_at=old)
        WalletTransaction.objects.create(wallet=self.wallet, order=order, amount="40", transaction_type="credit", purpose="return_refund")
        gateway.return_value.payment.fetch.return_value = {"id": payment.razorpay_payment_id,
            "order_id": payment.razorpay_order_id, "amount": 10000, "currency": "INR", "captured": True, "status": "captured"}
        data = self.get_report()
        self.assertEqual(gateway.return_value.payment.fetch.call_count, 1)
        self.assertEqual(data["summary"]["gross_verified_payments"], "100.00")
        self.assertEqual(data["results"][0]["successful_refund_amount"], "40.00")
        gateway.return_value.payment.fetch.return_value = {"captured": False}
        data = self.get_report()
        self.assertEqual(data["summary"]["gross_verified_payments"], "0.00")
        self.assertEqual(data["results"][0]["successful_refund_amount"], "0.00")
        self.assertTrue(data["results"][0]["requires_reconciliation"])
        self.assertEqual(data["reconciliation"]["unreconciled_historical"]["associated_wallet_refunds"], "40.00")
