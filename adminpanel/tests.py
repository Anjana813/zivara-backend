from rest_framework.test import APITransactionTestCase
from rest_framework import status
from accounts.models import Address, User
from categories.models import Category
from products.models import Product, ProductVariant, StockMovement
from orders.models import Order, OrderItem, OrderTracking
from payments.models import Payment
from cart.models import Cart, CartItem
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from django.db import close_old_connections, connection
from django.test import skipUnlessDBFeature
from rest_framework.exceptions import ValidationError
from uuid import uuid4
from decimal import Decimal
from orders.services import calculate_shipping_charge, create_cod_order
from products.inventory import adjust_stock
from adminpanel.models import ShippingSettings


class AdminInventoryAPITests(APITransactionTestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email="admin-tests@example.test", full_name="Inventory Admin",
            password="not-a-real-password", is_admin=True,
        )
        self.customer = User.objects.create_user(
            email="customer-tests@example.test", full_name="Customer",
            password="not-a-real-password",
        )
        category = Category.objects.create(name="Test Category")
        product = Product.objects.create(name="Test Product", category=category, is_active=True)
        self.variant = ProductVariant.objects.create(
            product=product, colour="Gold", price="100.00", stock=8,
            low_stock_threshold=3,
        )

    def test_inventory_endpoint_requires_admin(self):
        self.client.force_authenticate(self.customer)
        response = self.client.get("/api/adminpanel/inventory/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_order_admin_endpoints_require_admin(self):
        self.client.force_authenticate(self.customer)
        self.assertEqual(self.client.get("/api/adminpanel/orders/").status_code, status.HTTP_403_FORBIDDEN)

    def test_shipping_settings_admin_access_and_monetary_validation(self):
        self.client.force_authenticate(self.customer)
        self.assertEqual(self.client.get("/api/adminpanel/shipping-settings/").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(
            "/api/adminpanel/shipping-settings/",
            {"shipping_charge": "12.50"}, format="json",
        ).status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(self.admin)
        loaded = self.client.get("/api/adminpanel/shipping-settings/")
        self.assertEqual(loaded.status_code, status.HTTP_200_OK)
        self.assertEqual(loaded.data["id"], 1)

        valid = self.client.patch("/api/adminpanel/shipping-settings/", {
            "is_enabled": True,
            "shipping_charge": "12.50",
            "free_shipping_enabled": True,
            "free_shipping_min_amount": "500.00",
        }, format="json")
        self.assertEqual(valid.status_code, status.HTTP_200_OK, valid.data)
        self.assertEqual(valid.data["shipping_charge"], "12.50")
        self.assertEqual(valid.data["free_shipping_min_amount"], "500.00")

        for field in ("shipping_charge", "free_shipping_min_amount"):
            for invalid in ("-1.00", "", "not-money", "1.234", "100000000.00"):
                response = self.client.patch(
                    "/api/adminpanel/shipping-settings/",
                    {field: invalid}, format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, (field, invalid, response.data))

        settings = ShippingSettings.objects.get(pk=1)
        self.assertEqual(settings.shipping_charge, Decimal("12.50"))
        self.assertEqual(settings.free_shipping_min_amount, Decimal("500.00"))

    def test_shipping_settings_change_only_applies_to_new_cod_orders(self):
        ShippingSettings.objects.create(
            id=1,
            is_enabled=True,
            shipping_charge="50.00",
            free_shipping_enabled=True,
            free_shipping_min_amount="999.00",
        )
        address = Address.objects.create(
            user=self.customer,
            full_name=self.customer.full_name,
            mobile="0000000000",
            street_address="Test Street",
            city="Test City",
            state="Test State",
            postal_code="00000",
        )
        cart = Cart.objects.create(user=self.customer)
        CartItem.objects.create(cart=cart, variant=self.variant, quantity=1)
        existing_order, _ = create_cod_order(self.customer, address.pk, uuid4())
        original_snapshot = (
            existing_order.shipping_charge,
            existing_order.final_amount,
        )
        self.assertEqual(original_snapshot, (Decimal("50.00"), Decimal("150.00")))

        self.client.force_authenticate(self.admin)
        updated = self.client.patch("/api/adminpanel/shipping-settings/", {
            "shipping_charge": "12.50",
            "free_shipping_min_amount": "500.00",
        }, format="json")
        self.assertEqual(updated.status_code, status.HTTP_200_OK, updated.data)

        existing_order.refresh_from_db()
        self.assertEqual((existing_order.shipping_charge, existing_order.final_amount), original_snapshot)

        CartItem.objects.create(cart=cart, variant=self.variant, quantity=1)
        new_order, _ = create_cod_order(self.customer, address.pk, uuid4())
        self.assertEqual(new_order.shipping_charge, Decimal("12.50"))
        self.assertEqual(new_order.final_amount, Decimal("112.50"))
        self.assertEqual(calculate_shipping_charge(Decimal("499.99")), Decimal("12.50"))
        self.assertEqual(calculate_shipping_charge(Decimal("500.00")), Decimal("0.00"))

        settings = ShippingSettings.objects.get(pk=1)
        settings.free_shipping_enabled = False
        settings.save(update_fields=["free_shipping_enabled"])
        self.assertEqual(calculate_shipping_charge(Decimal("600.00")), Decimal("12.50"))
        settings.is_enabled = False
        settings.save(update_fields=["is_enabled"])
        self.assertEqual(calculate_shipping_charge(Decimal("100.00")), Decimal("0.00"))

    def test_admin_stock_change_is_idempotent_and_prevents_negative_stock(self):
        self.client.force_authenticate(self.admin)
        payload = {
            "action": "reduce", "quantity": 2, "low_stock_threshold": 3,
            "reason": "Cycle count correction", "operation_reference": "test:count:001",
        }
        first = self.client.patch(
            f"/api/adminpanel/inventory/{self.variant.pk}/stock/", payload, format="json"
        )
        second = self.client.patch(
            f"/api/adminpanel/inventory/{self.variant.pk}/stock/", payload, format="json"
        )
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 6)
        self.assertEqual(StockMovement.objects.filter(operation_reference="test:count:001").count(), 1)

        payload.update(quantity=7, operation_reference="test:count:002")
        response = self.client.patch(
            f"/api/adminpanel/inventory/{self.variant.pk}/stock/", payload, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 6)

    def test_inventory_add_reduce_set_threshold_and_movement_history(self):
        self.client.force_authenticate(self.admin)
        endpoint = f"/api/adminpanel/inventory/{self.variant.pk}/stock/"
        operations = [
            ("add", 2, 3, "test:add:001"),
            ("reduce", 3, 4, "test:reduce:001"),
            ("set", 5, 5, "test:set:001"),
            ("set", 5, 6, "test:threshold:001"),
        ]
        for action, quantity, threshold, reference in operations:
            response = self.client.patch(endpoint, {
                "action": action, "quantity": quantity,
                "low_stock_threshold": threshold,
                "reason": "Inventory verification", "operation_reference": reference,
            }, format="json")
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 5)
        self.assertEqual(self.variant.low_stock_threshold, 6)
        history = self.client.get(f"/api/adminpanel/inventory/{self.variant.pk}/movements/", {"page_size": 3})
        self.assertEqual(history.status_code, status.HTTP_200_OK)
        self.assertEqual(history.data["count"], 4)
        self.assertEqual(len(history.data["results"]), 3)
        self.assertIsNotNone(history.data["next"])
        threshold_event = StockMovement.objects.get(operation_reference="test:threshold:001")
        self.assertEqual(threshold_event.movement_type, "adjustment")
        self.assertEqual(threshold_event.previous_quantity, 5)
        self.assertEqual(threshold_event.changed_quantity, 0)
        self.assertEqual(threshold_event.updated_quantity, 5)
        low_stock = self.client.get("/api/adminpanel/inventory/", {"stock_status": "low"})
        self.assertEqual([item["id"] for item in low_stock.data["results"]], [self.variant.pk])

        duplicate = self.client.patch(endpoint, {
            "action": "add", "quantity": 2, "low_stock_threshold": 6,
            "reason": "Inventory verification", "operation_reference": "test:add:001",
        }, format="json")
        self.assertEqual(duplicate.status_code, status.HTTP_200_OK)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 5)

        insufficient = self.client.patch(endpoint, {
            "action": "reduce", "quantity": 99, "low_stock_threshold": 6,
            "reason": "Invalid reduction", "operation_reference": "test:reduce:bad",
        }, format="json")
        self.assertEqual(insufficient.status_code, status.HTTP_400_BAD_REQUEST)
        self.variant.refresh_from_db()
        self.assertGreaterEqual(self.variant.stock, 0)

    def test_inventory_zero_available_reserved_stock_filter_statistics_and_sorting(self):
        self.variant.stock = 2
        self.variant.save(update_fields=["stock"])
        other = ProductVariant.objects.create(
            product=self.variant.product, colour="Silver", price="120.00", stock=5,
            low_stock_threshold=3,
        )
        StockMovement.objects.create(
            variant=self.variant,
            previous_quantity=2,
            changed_quantity=0,
            updated_quantity=2,
            reserved_quantity_delta=2,
            movement_type="reservation",
            reason="Test reservation",
            operation_reference="test:inventory:fully-reserved",
        )
        self.client.force_authenticate(self.admin)

        out_of_stock = self.client.get("/api/adminpanel/inventory/", {"stock_status": "out"})
        self.assertEqual(out_of_stock.status_code, status.HTTP_200_OK)
        self.assertEqual([row["id"] for row in out_of_stock.data["results"]], [self.variant.pk])
        self.assertEqual(out_of_stock.data["results"][0]["available_quantity"], 0)

        statistics = self.client.get("/api/adminpanel/inventory/statistics/")
        self.assertEqual(statistics.data["out_of_stock_variants"], 1)

        sorted_rows = self.client.get("/api/adminpanel/inventory/", {"sort": "stock_high"})
        self.assertEqual(sorted_rows.status_code, status.HTTP_200_OK)
        self.assertEqual(sorted_rows.data["results"][0]["id"], other.pk)
        invalid_sort = self.client.get("/api/adminpanel/inventory/", {"sort": "unknown"})
        self.assertEqual(invalid_sort.status_code, status.HTTP_400_BAD_REQUEST)

    def test_existing_variant_edit_writes_inventory_movement(self):
        self.client.force_authenticate(self.admin)
        response = self.client.patch(
            f"/api/products/{self.variant.product_id}/variants/{self.variant.pk}/",
            {"stock": 12, "low_stock_threshold": 10}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        movement = StockMovement.objects.get(variant=self.variant)
        self.assertEqual((movement.previous_quantity, movement.changed_quantity, movement.updated_quantity), (8, 4, 12))
        self.assertEqual(movement.administrator_id, self.admin.pk)

    def test_customer_product_availability_and_checkout_summary_still_work(self):
        cart = Cart.objects.create(user=self.customer)
        CartItem.objects.create(cart=cart, variant=self.variant, quantity=2)
        self.client.force_authenticate(self.customer)
        products = self.client.get("/api/products/shop/")
        checkout = self.client.get("/api/orders/checkout/")
        self.assertEqual(products.status_code, status.HTTP_200_OK)
        self.assertEqual(checkout.status_code, status.HTTP_200_OK, checkout.data)
        self.assertEqual(checkout.data["checkout"]["items"][0]["available_stock"], 8)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_inventory_reductions_do_not_oversell(self):
        self.variant.stock = 8
        self.variant.save(update_fields=["stock"])
        barrier = Barrier(2)

        def reduce_stock(reference):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                adjust_stock(
                    variant_id=self.variant.pk, change=-5,
                    reference=reference, kind="reduction",
                    reason="Concurrent inventory verification",
                )
                return "updated"
            except ValidationError:
                return "rejected"
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(reduce_stock, ["test:parallel:1", "test:parallel:2"]))
        self.variant.refresh_from_db()
        self.assertCountEqual(outcomes, ["updated", "rejected"])
        self.assertEqual(self.variant.stock, 3)
        self.assertEqual(StockMovement.objects.filter(operation_reference__startswith="test:parallel:").count(), 1)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_checkout_cannot_oversell_variant_stock(self):
        self.variant.stock = 5
        self.variant.save(update_fields=["stock"])
        customers = [self.customer, User.objects.create_user(
            email="second-customer-tests@example.test", full_name="Second Customer",
            password="not-a-real-password",
        )]
        checkout_data = []
        for customer in customers:
            address = Address.objects.create(
                user=customer, full_name=customer.full_name, mobile="0000000000",
                street_address="Test Street", city="Test City", state="Test State",
                postal_code="00000",
            )
            cart = Cart.objects.create(user=customer)
            CartItem.objects.create(cart=cart, variant=self.variant, quantity=4)
            checkout_data.append((customer, address.pk, uuid4()))
        barrier = Barrier(2)

        def checkout(args):
            close_old_connections()
            customer, address_id, idempotency_key = args
            try:
                barrier.wait(timeout=5)
                create_cod_order(customer, address_id, idempotency_key)
                return "created"
            except ValidationError:
                return "insufficient_stock"
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(checkout, checkout_data))
        self.variant.refresh_from_db()
        self.assertCountEqual(outcomes, ["created", "insufficient_stock"])
        self.assertEqual(self.variant.stock, 1)
        self.assertEqual(Order.objects.filter(items__variant=self.variant).count(), 1)
        self.assertEqual(StockMovement.objects.filter(
            movement_type="deduction", order__items__variant=self.variant
        ).count(), 1)

    def test_admin_order_listing_and_validated_status_transition(self):
        order = Order.objects.create(
            user=self.customer, total_amount="100.00", final_amount="100.00",
            order_status="confirmed", stock_deducted=True,
        )
        Payment.objects.create(order=order, payment_method="COD", payment_status="pending", amount="100.00")
        self.client.force_authenticate(self.admin)
        listing = self.client.get("/api/adminpanel/orders/", {"search": order.order_number})
        self.assertEqual(listing.status_code, status.HTTP_200_OK)
        self.assertEqual(listing.data["results"][0]["id"], order.pk)

        changed = self.client.patch(
            f"/api/adminpanel/orders/{order.pk}/status/",
            {"order_status": "shipped"}, format="json",
        )
        self.assertEqual(changed.status_code, status.HTTP_200_OK)
        self.assertEqual(changed.data["order_status"], "shipped")
        self.assertTrue(OrderTracking.objects.filter(order=order, status="shipped").exists())

        invalid = self.client.patch(
            f"/api/adminpanel/orders/{order.pk}/status/",
            {"order_status": "cancelled"}, format="json",
        )
        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)

    def test_order_search_filters_pagination_and_details(self):
        orders = []
        for index in range(12):
            order = Order.objects.create(
                user=self.customer, total_amount="100.00", final_amount="100.00",
                order_status="confirmed" if index < 11 else "delivered",
            )
            Payment.objects.create(order=order, payment_method="COD", payment_status="pending", amount="100.00")
            orders.append(order)
        self.client.force_authenticate(self.admin)
        page = self.client.get("/api/adminpanel/orders/", {
            "page": 1, "page_size": 5, "status": "confirmed",
            "payment_status": "pending", "sort": "oldest",
        })
        self.assertEqual(page.status_code, status.HTTP_200_OK)
        self.assertEqual(page.data["count"], 11)
        self.assertEqual(len(page.data["results"]), 5)
        self.assertIsNotNone(page.data["next"])
        self.assertEqual(page.data["results"][0]["id"], orders[0].pk)
        final_page = self.client.get("/api/adminpanel/orders/", {"page": 3, "page_size": 5})
        self.assertEqual(len(final_page.data["results"]), 2)

        searched = self.client.get("/api/adminpanel/orders/", {"search": orders[0].order_number})
        self.assertEqual(searched.data["count"], 1)
        detail = self.client.get(f"/api/adminpanel/orders/{orders[0].pk}/")
        self.assertEqual(detail.status_code, status.HTTP_200_OK, detail.data)
        self.assertEqual(detail.data["order_number"], orders[0].order_number)

    def test_admin_cancellation_restores_stock_once_and_records_movement(self):
        self.variant.stock = 6
        self.variant.save(update_fields=["stock"])
        order = Order.objects.create(
            user=self.customer, total_amount="200.00", final_amount="200.00",
            order_status="confirmed", stock_deducted=True,
        )
        OrderItem.objects.create(
            order=order, variant=self.variant, product_name="Test Product",
            variant_details="Gold", quantity=2, unit_price="100.00", total_price="200.00",
        )
        Payment.objects.create(order=order, payment_method="COD", payment_status="pending", amount="200.00")
        self.client.force_authenticate(self.admin)
        endpoint = f"/api/adminpanel/orders/{order.pk}/cancel/"
        response = self.client.post(endpoint, {"reason": "Admin cancellation test"}, format="json")
        repeated = self.client.post(endpoint, {"reason": "Admin cancellation test"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(repeated.status_code, status.HTTP_200_OK)
        self.variant.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(self.variant.stock, 8)
        self.assertFalse(order.stock_deducted)
        self.assertEqual(StockMovement.objects.filter(operation_reference=f"order:{order.pk}:cancellation-restoration:variant:{self.variant.pk}").count(), 1)
