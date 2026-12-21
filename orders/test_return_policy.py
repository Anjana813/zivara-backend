from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from accounts.models import User
from categories.models import Category
from payments.models import Payment
from products.models import Product, ProductVariant

from .models import Order, OrderItem, OrderTracking, ReturnRequest, ReturnWindowException
from .return_policy import get_return_window
from .serializers import OrderDetailSerializer
from .services import request_order_refund


class ReturnPolicyTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(email="return-policy@example.test", full_name="Customer")
        self.admin = User.objects.create_user(email="return-policy-admin@example.test", full_name="Admin", is_admin=True)
        category = Category.objects.create(name="Return policy")
        product = Product.objects.create(name="Ring", category=category, is_active=True)
        variant = ProductVariant.objects.create(product=product, colour="Gold", price="2000.00", stock=5)
        self.order = Order.objects.create(user=self.customer, total_amount="2000.00", final_amount="2000.00",
                                          order_status="delivered", stock_deducted=True)
        self.order.refresh_from_db()
        self.item = OrderItem.objects.create(order=self.order, variant=variant, product_name="Ring", quantity=1,
                                             unit_price="2000.00", total_price="2000.00")
        Payment.objects.create(order=self.order, payment_method="COD", payment_status="paid", amount="2000.00",
                               paid_at=timezone.now(), cash_collection_reference="cash-policy",
                               cash_collected_at=timezone.now(), cash_collected_by=self.admin)
        self.delivered = timezone.now() - timedelta(days=8)
        OrderTracking.objects.create(order=self.order, status="delivered", updated_at=self.delivered)

    def submit(self):
        return request_order_refund(self.customer, self.order.pk, {
            "return_type": "refund", "reason": "Return item", "product_condition": "unused",
            "refund_method": "wallet", "wallet_refund_agreement": True, "declaration_accepted": True,
            "items": [{"order_item_id": self.item.pk, "quantity": 1}], "images": [],
        })

    def test_deadline_is_seven_days_from_first_confirmed_delivery(self):
        deadline = self.delivered + timedelta(days=7)
        OrderTracking.objects.create(order=self.order, status="delivered", updated_at=self.delivered + timedelta(days=1))
        self.assertTrue(get_return_window(self.order, now=deadline - timedelta(microseconds=1)).is_open)
        window = get_return_window(self.order, now=deadline)
        self.assertEqual(window.deadline, deadline)
        self.assertFalse(window.is_open)

    def test_expired_request_is_hidden_and_rejected(self):
        data = OrderDetailSerializer(self.order).data
        self.assertFalse(data["can_return"])
        self.assertFalse(data["return_eligibility"]["eligible"])
        with self.assertRaises(ValidationError):
            self.submit()
        self.assertFalse(ReturnRequest.objects.filter(order=self.order).exists())

    def test_approved_exception_allows_late_submission_without_changing_deadline(self):
        ReturnWindowException.objects.create(order=self.order, kind="legal", reason="Approved legal exception",
                                             approved_by=self.admin)
        data = OrderDetailSerializer(self.order).data
        self.assertTrue(data["can_return"])
        self.assertTrue(data["return_eligibility"]["eligible"])
        self.assertEqual(self.submit().order_id, self.order.pk)

    def test_missing_delivery_and_revoked_exception_fail_closed(self):
        OrderTracking.objects.filter(order=self.order).delete()
        ReturnWindowException.objects.create(order=self.order, kind="approved", reason="Revoked",
                                             approved_by=self.admin, is_active=False)
        self.assertIsNone(get_return_window(self.order).deadline)
        with self.assertRaises(ValidationError):
            self.submit()
