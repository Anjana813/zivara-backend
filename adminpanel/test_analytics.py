from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import User
from categories.models import Category
from orders.models import Order, OrderItem, ReturnItem, ReturnRequest
from payments.models import Payment
from products.models import Product, ProductVariant, StockMovement
from wallet.models import Wallet, WalletTransaction
from .analytics import bucket_date, next_bucket

URL = "/api/adminpanel/dashboard/analytics/"
OVERVIEW = "/api/adminpanel/dashboard/overview/"


class AnalyticsBucketTests(SimpleTestCase):
    def test_calendar_boundaries(self):
        from datetime import date
        self.assertEqual(bucket_date(date(2026, 12, 17), "weekly"), date(2026, 12, 14))
        self.assertEqual(next_bucket(date(2024, 2, 1), "monthly"), date(2024, 3, 1))


class DashboardAnalyticsTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="analytics-admin@example.test", full_name="Admin", is_admin=True)
        self.user = User.objects.create_user(email="analytics-user@example.test", full_name="Customer")
        self.client.force_authenticate(self.admin)
        self.now = timezone.now()

    def variant(self, name="Ring", colour="Gold", category=None, stock=5):
        category = category or Category.objects.create(name="Rings")
        product, _ = Product.objects.get_or_create(name=name, category=category, defaults={"is_active": True})
        return ProductVariant.objects.create(product=product, colour=colour, price="100", stock=stock, low_stock_threshold=3)

    def order(self, subtotal, discount="0", status="delivered", paid=True):
        order = Order.objects.create(user=self.user, total_amount=subtotal, coupon_discount=discount,
                                     final_amount=Decimal(subtotal) - Decimal(discount), order_status=status)
        if paid:
            Payment.objects.create(order=order, payment_method="COD", payment_status="paid",
                                   amount=order.final_amount, paid_at=self.now, cash_collected_at=self.now,
                                   cash_collected_by=self.admin, cash_collection_reference=uuid4().hex)
        return order

    def item(self, order, variant, quantity, price):
        return OrderItem.objects.create(order=order, variant=variant, product_name=variant.product.name,
                                        quantity=quantity, unit_price=price, total_price=Decimal(price) * quantity)

    def get_data(self, **params):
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
        data = self.get_data(period="today")
        self.assertEqual(len(data["trends"]), 1)
        self.assertEqual(data["trends"][0]["gross_collections"], "0.00")
        self.assertEqual(data["best_selling_products"], [])
        for params in ({"group_by": "hourly"}, {"period": "custom", "start_date": "2026-12-20", "end_date": "2026-12-19"}):
            self.assertEqual(self.client.get(URL, params).status_code, 400)

    def test_trends_match_overview_for_all_groupings(self):
        order = self.order("100")
        variant = self.variant()
        self.item(order, variant, 1, "100")
        ReturnRequest.objects.create(order=order, reason="Test", status="refunded", inspected_at=self.now)
        wallet, _ = Wallet.objects.get_or_create(user=self.user)
        WalletTransaction.objects.create(wallet=wallet, order=order, amount="25", transaction_type="credit", purpose="return_refund")
        for group in ("daily", "weekly", "monthly"):
            for period in ("today", "last_7_days", "month", "year", "all"):
                data = self.get_data(period=period, group_by=group)
                overview = self.client.get(OVERVIEW, {"period": period}).data
                for trend_key, financial_key in (("gross_collections", "gross_verified_payments"),
                                                  ("successful_refunds", "successful_refunds"),
                                                  ("net_collections", "net_sales_collections")):
                    self.assertEqual(sum((Decimal(r[trend_key]) for r in data["trends"]), Decimal(0)),
                                     Decimal(overview["financial"][financial_key]))
                self.assertEqual(sum(r["orders"] for r in data["trends"]), overview["orders"]["total"])
                self.assertEqual(sum(r["new_customers"] for r in data["trends"]), overview["customers"]["new"])

    def test_rankings_allocate_coupon_and_inspected_returns(self):
        gold = self.variant(stock=4)
        silver = self.variant(colour="Silver", category=gold.product.category, stock=2)
        order = self.order("300", discount="30")
        first = self.item(order, gold, 2, "100")
        self.item(order, silver, 1, "100")
        request = ReturnRequest.objects.create(order=order, reason="Test", status="refunded", inspected_at=self.now)
        ReturnItem.objects.create(return_request=request, order_item=first, quantity=1, refund_amount="90")
        other_category = Category.objects.create(name="Chains")
        chain = self.variant(name="Chain", category=other_category)
        full = self.order("100")
        chain_item = self.item(full, chain, 1, "100")
        full_return = ReturnRequest.objects.create(order=full, reason="Test", status="refunded", inspected_at=self.now)
        ReturnItem.objects.create(return_request=full_return, order_item=chain_item, quantity=1, refund_amount="100")
        for excluded in (self.order("100", status="cancelled"), self.order("100", paid=False)):
            self.item(excluded, gold, 1, "100")
        data = self.get_data()
        ring = next(p for p in data["best_selling_products"] if p["product_id"] == gold.product_id)
        self.assertEqual((ring["units_sold"], ring["returned_quantity"], ring["net_units_sold"]), (3, 1, 2))
        self.assertEqual((ring["gross_merchandise_sales"], ring["allocated_discounts"], ring["net_merchandise_sales"]),
                         ("300.00", "30.00", "180.00"))
        self.assertEqual(data["top_selling_categories"][0]["net_merchandise_sales"], "180.00")
        self.assertEqual(len(data["recent_orders"]), 4)

    def test_low_stock_is_current_available_snapshot(self):
        variant = self.variant(stock=5)
        StockMovement.objects.create(variant=variant, previous_quantity=5, updated_quantity=5, changed_quantity=0,
                                     reserved_quantity_delta=3, movement_type="reservation", reason="Test",
                                     operation_reference="reserve-test")
        data = self.get_data(period="custom", start_date="2000-01-01", end_date="2000-01-02")
        self.assertEqual(data["recent_orders"], [])
        self.assertEqual(data["low_stock_products"][0]["available_stock"], 2)

    def test_inspected_exchange_reduces_original_without_counting_replacement(self):
        original = self.variant()
        replacement = self.variant(colour="Silver", category=original.product.category)
        order = self.order("200")
        item = self.item(order, original, 2, "100")
        request = ReturnRequest.objects.create(order=order, reason="Exchange", return_type="exchange",
                                               status="replacement_delivered", inspected_at=self.now)
        ReturnItem.objects.create(return_request=request, order_item=item, quantity=1, refund_amount="0",
                                  replacement_variant=replacement)
        product = self.get_data()["best_selling_products"][0]
        self.assertEqual((product["units_sold"], product["returned_quantity"], product["net_units_sold"]), (2, 1, 1))
        self.assertEqual(product["net_merchandise_sales"], "100.00")

    @patch("adminpanel.reporting.legacy_capture_cutoff")
    @patch("payments.services.get_razorpay_client")
    def test_historical_mixed_verified_once_per_request(self, gateway, cutoff):
        cutoff.return_value = self.now - timedelta(days=1)
        order = self.order("350", paid=False)
        wallet, _ = Wallet.objects.get_or_create(user=self.user)
        Payment.objects.create(order=order, payment_method="Wallet", payment_status="paid", amount="200", paid_at=self.now)
        WalletTransaction.objects.create(wallet=wallet, order=order, amount="200", transaction_type="debit", purpose="order_payment")
        old = self.now - timedelta(days=2)
        online = Payment.objects.create(order=order, payment_method="Online", payment_status="paid", amount="150",
                                        paid_at=old, razorpay_payment_id="pay_old", razorpay_order_id="order_old")
        Payment.objects.filter(pk=online.pk).update(created_at=old)
        gateway.return_value.payment.fetch.return_value = {"id": "pay_old", "order_id": "order_old", "amount": 15000,
            "currency": "INR", "captured": True, "status": "captured"}
        data = self.get_data()
        self.assertEqual(data["financial"]["gross_verified_payments"], "350.00")
        self.assertEqual(data["payment_method_distribution"]["Wallet"], "200.00")
        self.assertEqual(gateway.return_value.payment.fetch.call_count, 1)
