from uuid import uuid4

from django.test import TestCase
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from accounts.models import Address, User
from cart.models import Cart, CartItem
from categories.models import Category
from products.models import Product, ProductVariant
from .models import Order
from .services import create_cod_order, get_checkout_summary
from payments.services import create_pending_online_order


class BuyNowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("buy-now@example.test", "Buy Now", "test-password")
        self.category = Category.objects.create(name="Buy Now Category")
        self.product = Product.objects.create(name="Buy Now Product", category=self.category, is_active=True)
        self.selected = ProductVariant.objects.create(product=self.product, colour="Gold", price="100.00", stock=8)
        self.other = ProductVariant.objects.create(product=self.product, colour="Silver", price="150.00", stock=8)
        self.address = Address.objects.create(user=self.user, full_name="Customer", mobile="9999999999", street_address="Test Street", city="Pune", state="Maharashtra", postal_code="411001", is_default=True)
        self.cart = Cart.objects.create(user=self.user)
        self.cart_item = CartItem.objects.create(cart=self.cart, variant=self.other, quantity=2)

    def test_checkout_summary_uses_only_direct_variant_and_backend_price(self):
        summary = get_checkout_summary(self.user, direct_purchase={"variant_id": self.selected.pk, "quantity": 3})
        self.assertEqual(len(summary["items"]), 1)
        self.assertEqual(summary["items"][0]["variant_id"], self.selected.pk)
        self.assertEqual(summary["items"][0]["quantity"], 3)
        self.assertEqual(str(summary["subtotal"]), "300.00")
        self.cart_item.refresh_from_db()
        self.assertEqual(self.cart_item.quantity, 2)

    def test_cod_direct_order_does_not_change_existing_cart(self):
        order, created = create_cod_order(
            self.user, self.address.pk, uuid4(), direct_purchase={"variant_id": self.selected.pk, "quantity": 2}
        )
        self.assertTrue(created)
        self.assertTrue(order.is_direct_purchase)
        self.assertEqual(list(order.items.values_list("variant_id", "quantity")), [(self.selected.pk, 2)])
        self.cart_item.refresh_from_db()
        self.assertEqual(self.cart_item.quantity, 2)
        self.assertEqual(self.selected.__class__.objects.get(pk=self.selected.pk).stock, 6)
        self.assertEqual(Order.objects.count(), 1)

    def test_online_direct_order_leaves_cart_and_stock_untouched(self):
        order, _ = create_pending_online_order(
            self.user, self.address.pk, uuid4(), direct_purchase={"variant_id": self.selected.pk, "quantity": 2}
        )
        self.assertTrue(order.is_direct_purchase)
        self.assertEqual(order.items.get().variant_id, self.selected.pk)
        self.assertEqual(self.selected.__class__.objects.get(pk=self.selected.pk).stock, 8)
        self.cart_item.refresh_from_db()
        self.assertEqual(self.cart_item.quantity, 2)

    def test_invalid_or_excess_direct_quantity_is_rejected(self):
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.get("/api/orders/checkout/?direct_variant_id=%s&direct_quantity=21" % self.selected.pk)
        self.assertEqual(response.status_code, 400)
        response = client.get("/api/orders/checkout/?direct_variant_id=%s" % self.selected.pk)
        self.assertEqual(response.status_code, 400)

    def test_idempotency_key_cannot_be_reused_for_another_direct_selection(self):
        key = uuid4()
        create_cod_order(self.user, self.address.pk, key, direct_purchase={"variant_id": self.selected.pk, "quantity": 1})
        with self.assertRaises(ValidationError):
            create_cod_order(self.user, self.address.pk, key, direct_purchase={"variant_id": self.other.pk, "quantity": 1})
