from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from rest_framework.test import APIClient

from accounts.models import User
from cart.models import Cart, CartItem
from categories.models import Category
from products.models import Product, ProductVariant, StockMovement
from .models import Order, OrderItem
from .reorder import reorder_to_cart


class ReorderFixture:
    def make_fixture(self):
        self.user = User.objects.create_user(email="reorder@example.test", full_name="Customer", password="test")
        self.other = User.objects.create_user(email="other-reorder@example.test", full_name="Other", password="test")
        self.category = Category.objects.create(name="Reorder category")
        self.product = Product.objects.create(name="Reorder product", category=self.category, is_active=True)
        self.gold = ProductVariant.objects.create(product=self.product, colour="Gold", price=100, stock=8)
        self.silver = ProductVariant.objects.create(product=self.product, colour="Silver", price=100, stock=5)
        self.order = Order.objects.create(user=self.user, total_amount=300, final_amount=300, order_status="delivered")
        for variant, qty in ((self.gold, 2), (self.silver, 1)):
            OrderItem.objects.create(order=self.order, variant=variant, product_name=self.product.name,
                variant_details=variant.colour, quantity=qty, unit_price=100, total_price=100 * qty)


class ReorderTests(ReorderFixture, TestCase):
    def setUp(self):
        self.make_fixture()

    def test_multiple_items_current_prices_and_existing_cart_without_stock_changes(self):
        self.gold.discount_price = 75
        self.gold.save(update_fields=["discount_price"])
        cart = Cart.objects.create(user=self.user)
        CartItem.objects.create(cart=cart, variant=self.gold, quantity=1)
        key = uuid4()
        result = reorder_to_cart(self.user, self.order.pk, key)
        self.assertEqual(result["status"], "success")
        self.assertTrue(next(i for i in result["items"] if i["variant_id"] == self.gold.pk)["price_changed"])
        self.assertEqual(CartItem.objects.get(cart=cart, variant=self.gold).quantity, 3)
        self.assertEqual(CartItem.objects.get(cart=cart, variant=self.silver).quantity, 1)
        self.assertTrue(reorder_to_cart(self.user, self.order.pk, key)["replayed"])
        self.assertEqual(reorder_to_cart(self.user, self.order.pk, uuid4())["status"], "already_added")
        self.gold.refresh_from_db()
        self.silver.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual((self.gold.stock, self.silver.stock), (8, 5))
        self.assertEqual(self.order.final_amount, 300)
        self.assertEqual(Order.objects.count(), 1)
        self.assertFalse(StockMovement.objects.filter(order=self.order).exists())

    def test_partial_stock_and_unavailable_variants(self):
        self.gold.stock = 1
        self.gold.save(update_fields=["stock"])
        self.silver.is_active = False
        self.silver.save(update_fields=["is_active"])
        result = reorder_to_cart(self.user, self.order.pk, uuid4())
        self.assertEqual((result["status"], result["added_quantity"]), ("partial", 1))
        self.assertEqual(CartItem.objects.count(), 1)

    def test_deleted_product_category_and_out_of_stock_are_skipped(self):
        for field in ("is_deleted", "is_active"):
            setattr(self.product, field, field == "is_deleted")
            self.product.save(update_fields=[field])
            result = reorder_to_cart(self.user, self.order.pk, uuid4())
            self.assertEqual(result["status"], "unavailable")
            self.product.is_deleted = False
            self.product.is_active = True
            self.product.save(update_fields=["is_deleted", "is_active"])
        self.category.is_deleted = True
        self.category.save(update_fields=["is_deleted"])
        self.assertEqual(reorder_to_cart(self.user, self.order.pk, uuid4())["status"], "unavailable")
        self.category.is_deleted = False
        self.category.save(update_fields=["is_deleted"])
        ProductVariant.objects.filter(pk__in=[self.gold.pk, self.silver.pk]).update(stock=0)
        self.assertEqual(reorder_to_cart(self.user, self.order.pk, uuid4())["status"], "unavailable")
        self.assertFalse(CartItem.objects.exists())

    def test_api_ownership_and_pending_orders(self):
        client = APIClient()
        url = f"/api/orders/my-orders/{self.order.pk}/reorder/"
        payload = {"request_key": str(uuid4())}
        self.assertIn(client.post(url, payload, format="json").status_code, (401, 403))
        client.force_authenticate(self.other)
        self.assertEqual(client.post(url, payload, format="json").status_code, 404)
        client.force_authenticate(self.user)
        self.order.order_status = "pending"
        self.order.save(update_fields=["order_status"])
        self.assertEqual(client.post(url, payload, format="json").status_code, 400)
        self.assertFalse(CartItem.objects.exists())


class ConcurrentReorderTests(ReorderFixture, TransactionTestCase):
    def setUp(self):
        self.make_fixture()

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_requests_do_not_double_add(self):
        barrier = Barrier(2)
        def run(_):
            close_old_connections()
            try:
                user = User.objects.get(pk=self.user.pk)
                barrier.wait(timeout=10)
                return reorder_to_cart(user, self.order.pk, uuid4())["status"]
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, range(2)))
        self.assertEqual(sorted(results), ["already_added", "success"])
        self.assertEqual(CartItem.objects.get(cart__user=self.user, variant=self.gold).quantity, 2)
