from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

from django.db import close_old_connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from datetime import timedelta
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from accounts.models import Address, User
from cart.models import Cart, CartItem
from categories.models import Category
from orders.models import Order, OrderItem
from orders.services import create_cod_order
from payments.models import Payment
from products.models import Product, ProductVariant

from .models import Coupon, CouponUsage
from .services import calculate_coupon_discount, redeem_order_coupon, release_order_coupon, validate_coupon


class CouponModuleTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.customer = User.objects.create_user("coupon-customer@example.test", "Coupon Customer", password="test")
        self.admin = User.objects.create_user("coupon-admin@example.test", "Coupon Admin", password="test", is_admin=True)
        self.category = Category.objects.create(name="Coupon Test Category")
        self.product = Product.objects.create(name="Coupon Test Jewellery", category=self.category, is_active=True)
        self.variant = ProductVariant.objects.create(product=self.product, colour="Gold", price="799.00", stock=10)
        self.cart = Cart.objects.create(user=self.customer)
        CartItem.objects.create(cart=self.cart, variant=self.variant, quantity=1)
        self.address = Address.objects.create(user=self.customer, full_name="Coupon Customer", mobile="9999999999", street_address="1 Test Street", city="Pune", state="Maharashtra", postal_code="411001")
        self.coupon = self.make_coupon()

    def make_coupon(self, **kwargs):
        data = {
            "code": "WELCOME10", "description": "Test offer", "discount_type": "percentage",
            "discount_value": Decimal("10.00"), "min_order_amount": Decimal("499.00"),
            "max_discount": Decimal("150.00"), "usage_limit": 100, "per_user_limit": 1,
            "customer_type": "new", "start_date": timezone.now() - timedelta(days=1),
            "expiry_date": timezone.now() + timedelta(days=30), "is_active": True,
        }
        data.update(kwargs)
        return Coupon.objects.create(**data)

    def test_percentage_fixed_maximum_and_minimum_subtotal(self):
        coupon, discount = validate_coupon("welcome10", Decimal("799.00"), self.customer)
        self.assertEqual(coupon.pk, self.coupon.pk)
        self.assertEqual(discount, Decimal("79.90"))
        self.coupon.discount_value = Decimal("50.00")
        self.coupon.save()
        self.assertEqual(calculate_coupon_discount(self.coupon, Decimal("799.00")), Decimal("150.00"))
        self.coupon.discount_type = "fixed"
        self.coupon.discount_value = Decimal("2000.00")
        self.coupon.save()
        self.assertEqual(calculate_coupon_discount(self.coupon, Decimal("799.00")), Decimal("799.00"))
        with self.assertRaises(ValidationError):
            validate_coupon("WELCOME10", Decimal("498.99"), self.customer)

    def test_coupon_status_dates_customer_type_and_usage_limit(self):
        self.make_coupon(code="INACTIVE", customer_type="all", is_active=False)
        self.make_coupon(code="UPCOMING", customer_type="all", start_date=timezone.now() + timedelta(days=1))
        self.make_coupon(code="EXPIRED", customer_type="all", expiry_date=timezone.now() - timedelta(seconds=1))
        for code in ("INACTIVE", "UPCOMING", "EXPIRED"):
            with self.assertRaises(ValidationError):
                validate_coupon(code, Decimal("799.00"), self.customer)
        self.make_coupon(code="RETURNING", customer_type="returning")
        with self.assertRaises(ValidationError):
            validate_coupon("RETURNING", Decimal("799.00"), self.customer)
        order = Order.objects.create(user=self.customer, total_amount="1.00", final_amount="1.00")
        Payment.objects.create(order=order, payment_method="Online", payment_status="paid", amount="1.00")
        self.assertTrue(validate_coupon("RETURNING", Decimal("799.00"), self.customer))
        with self.assertRaises(ValidationError):
            validate_coupon("WELCOME10", Decimal("799.00"), self.customer)
        self.coupon.customer_type = "all"
        self.coupon.used_count = self.coupon.usage_limit
        self.coupon.save(update_fields=["customer_type", "used_count", "updated_at"])
        with self.assertRaises(ValidationError):
            validate_coupon("WELCOME10", Decimal("799.00"), self.customer)

    def test_development_coupon_seed_is_idempotent(self):
        from io import StringIO
        from django.core.management import call_command
        call_command("seed_development_coupons", stdout=StringIO())
        seeded = Coupon.objects.get(code="GLOW5")
        seeded.used_count = 7
        seeded.description = "Preserve this edit"
        seeded.save()
        call_command("seed_development_coupons", stdout=StringIO())
        seeded.refresh_from_db()
        self.assertEqual(seeded.used_count, 7)
        self.assertEqual(seeded.description, "Preserve this edit")

    def test_admin_api_permissions_validation_and_delete_preserves_history(self):
        client = APIClient()
        client.force_authenticate(self.customer)
        forbidden = client.post("/api/adminpanel/coupons/", {"code": "PRIVATE", "discount_type": "fixed", "discount_value": "10.00"}, format="json")
        self.assertEqual(forbidden.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(client.patch(f"/api/adminpanel/coupons/{self.coupon.pk}/", {"is_active": False}, format="json").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(client.delete(f"/api/adminpanel/coupons/{self.coupon.pk}/").status_code, status.HTTP_403_FORBIDDEN)
        client.force_authenticate(self.admin)
        listing = client.get("/api/adminpanel/coupons/", {"search": "welcome", "sort": "code_asc"})
        self.assertEqual(listing.status_code, status.HTTP_200_OK)
        self.assertEqual(listing.data["results"][0]["code"], "WELCOME10")
        duplicate = client.post("/api/adminpanel/coupons/", {"code": "welcome10", "discount_type": "fixed", "discount_value": "10.00", "min_order_amount": "0.00", "customer_type": "all", "per_user_limit": 1}, format="json")
        self.assertEqual(duplicate.status_code, status.HTTP_400_BAD_REQUEST)
        invalid = client.post("/api/adminpanel/coupons/", {"code": "BAD20", "discount_type": "percentage", "discount_value": "101.00", "min_order_amount": "0.00", "customer_type": "all", "per_user_limit": 0}, format="json")
        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)
        order = Order.objects.create(user=self.customer, coupon=self.coupon, coupon_code_snapshot=self.coupon.code, total_amount="799.00", coupon_discount="79.90", final_amount="719.10")
        deleted = client.delete(f"/api/adminpanel/coupons/{self.coupon.pk}/")
        self.assertEqual(deleted.status_code, status.HTTP_200_OK)
        self.coupon.refresh_from_db()
        self.assertFalse(self.coupon.is_active)
        order.refresh_from_db()
        self.assertEqual(order.coupon_code_snapshot, "WELCOME10")

    def test_customer_apply_api_and_cod_order_preserve_shipping_snapshot(self):
        client = APIClient()
        client.force_authenticate(self.customer)
        available = client.get("/api/promotions/available/")
        self.assertEqual(available.status_code, status.HTTP_200_OK)
        self.assertEqual(available.data[0]["code"], "WELCOME10")
        self.assertNotIn("used_count", available.data[0])
        preview = client.post("/api/promotions/validate/", {"code": "welcome10"}, format="json")
        self.assertEqual(preview.status_code, status.HTTP_200_OK)
        self.assertEqual(preview.data["coupon_discount"], "79.90")
        self.assertEqual(CouponUsage.objects.count(), 0, "Applying a coupon must not reserve or redeem it.")
        order, created = create_cod_order(self.customer, self.address.pk, uuid4(), coupon_code="WELCOME10")
        self.assertTrue(created)
        self.assertEqual(order.total_amount, Decimal("799.00"))
        self.assertEqual(order.coupon_discount, Decimal("79.90"))
        self.assertEqual(order.shipping_charge, Decimal("50.00"))
        self.assertEqual(order.final_amount, Decimal("769.10"))
        self.assertEqual(order.coupon_code_snapshot, "WELCOME10")
        self.coupon.refresh_from_db()
        self.assertEqual(self.coupon.used_count, 1)
        self.assertEqual(CouponUsage.objects.get(order=order).status, "redeemed")

    def test_available_coupon_api_filters_inactive_expired_and_exhausted_offers(self):
        self.make_coupon(code="INACTIVE", is_active=False)
        self.make_coupon(code="EXPIRED", expiry_date=timezone.now() - timedelta(seconds=1))
        self.make_coupon(code="EXHAUSTED", usage_limit=1, used_count=1)
        self.make_coupon(code="UPCOMING", start_date=timezone.now() + timedelta(days=1))
        client = APIClient()
        client.force_authenticate(self.customer)

        response = client.get("/api/promotions/available/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        visible = {item["code"]: item for item in response.data}
        self.assertEqual(set(visible), {"WELCOME10", "UPCOMING"})
        self.assertFalse(visible["UPCOMING"]["eligible"])
        self.assertNotIn("used_count", visible["WELCOME10"])

    def test_admin_coupon_creation_and_activation_control_public_visibility(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        response = client.post("/api/adminpanel/coupons/", {
            "code": "ADMINOFFER", "description": "Created by admin",
            "discount_type": "fixed", "discount_value": "50.00",
            "min_order_amount": "100.00", "usage_limit": 20,
            "per_user_limit": 1, "customer_type": "all", "is_active": False,
        }, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        coupon_id = response.data["id"]

        public = self.client.get("/api/promotions/available/")
        self.assertNotIn("ADMINOFFER", {item["code"] for item in public.data})
        activated = client.patch(
            f"/api/adminpanel/coupons/{coupon_id}/", {"is_active": True}, format="json"
        )
        self.assertEqual(activated.status_code, status.HTTP_200_OK, activated.data)
        public = self.client.get("/api/promotions/available/")
        self.assertIn("ADMINOFFER", {item["code"] for item in public.data})

    def test_buy_now_coupon_preview_uses_selected_item_when_cart_is_empty(self):
        CartItem.objects.filter(cart=self.cart).delete()
        direct_variant = ProductVariant.objects.create(
            product=self.product, colour="Silver", price="600.00", stock=5,
        )
        client = APIClient()
        client.force_authenticate(self.customer)

        response = client.post("/api/promotions/validate/", {
            "code": "welcome10",
            "direct_variant_id": direct_variant.pk,
            "direct_quantity": 1,
        }, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["subtotal"], "600.00")
        self.assertEqual(response.data["coupon_discount"], "60.00")
        self.assertEqual(CouponUsage.objects.count(), 0)

    def test_buy_now_coupon_preview_rejects_incomplete_selection(self):
        client = APIClient()
        client.force_authenticate(self.customer)
        response = client.post("/api/promotions/validate/", {
            "code": "welcome10", "direct_variant_id": self.variant.pk,
        }, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_full_cod_cancellation_releases_redemption_once(self):
        from orders.services import cancel_customer_order
        key = uuid4()
        order, created = create_cod_order(self.customer, self.address.pk, key, coupon_code="WELCOME10")
        self.assertTrue(created)
        cancelled, changed = cancel_customer_order(self.customer, order.pk, "Customer requested cancellation")
        self.assertTrue(changed)
        self.coupon.refresh_from_db()
        self.assertEqual(self.coupon.used_count, 0)
        self.assertEqual(CouponUsage.objects.get(order=order).status, "released")
        repeated, changed_again = cancel_customer_order(self.customer, order.pk, "Duplicate")
        self.assertFalse(changed_again)
        self.assertEqual(CouponUsage.objects.get(order=order).status, "released")

    def test_online_reservation_redeem_and_release_are_idempotent(self):
        from payments.services import create_pending_online_order

        order, payment = create_pending_online_order(self.customer, self.address.pk, uuid4(), coupon_code="WELCOME10")
        usage = CouponUsage.objects.get(order=order)
        self.assertEqual(usage.status, "reserved")
        self.assertEqual(payment.amount, Decimal("769.10"))
        self.assertEqual(self.coupon.used_count, 0)
        redeem_order_coupon(order)
        redeem_order_coupon(order)
        self.coupon.refresh_from_db()
        usage.refresh_from_db()
        self.assertEqual(usage.status, "redeemed")
        self.assertEqual(self.coupon.used_count, 1)
        release_order_coupon(order)
        release_order_coupon(order)
        self.coupon.refresh_from_db()
        self.assertEqual(self.coupon.used_count, 0)
        self.assertEqual(CouponUsage.objects.get(order=order).status, "released")

    def test_gateway_verified_online_capture_redeems_coupon_once(self):
        from unittest.mock import Mock, patch
        from payments.services import create_pending_online_order, process_captured_payment

        order, payment = create_pending_online_order(self.customer, self.address.pk, uuid4(), coupon_code="WELCOME10")
        payment.razorpay_order_id = "order_test_coupon"
        payment.save(update_fields=["razorpay_order_id"])
        client = Mock()
        client.payment.fetch.return_value = {
            "id": "pay_test_coupon", "order_id": payment.razorpay_order_id,
            "amount": 76910, "currency": "INR", "status": "captured",
        }
        with patch("payments.services.get_razorpay_client", return_value=client):
            process_captured_payment(self.customer, order, payment, "pay_test_coupon")
            process_captured_payment(self.customer, order, payment, "pay_test_coupon")
        self.coupon.refresh_from_db()
        self.assertEqual(self.coupon.used_count, 1)
        self.assertEqual(CouponUsage.objects.get(order=order).status, "redeemed")
        order.refresh_from_db()
        self.assertEqual(order.order_status, "confirmed")
        self.assertEqual(order.coupon_code_snapshot, "WELCOME10")

    def test_expired_test_gateway_order_releases_reservation(self):
        from io import StringIO
        from unittest.mock import Mock, patch
        from django.core.management import call_command
        from django.test import override_settings
        from payments.services import create_pending_online_order

        order, payment = create_pending_online_order(self.customer, self.address.pk, uuid4(), coupon_code="WELCOME10")
        payment.razorpay_order_id = f"order_test_{order.pk}"
        payment.save(update_fields=["razorpay_order_id"])
        usage = CouponUsage.objects.get(order=order)
        usage.reserved_until = timezone.now() - timedelta(minutes=1)
        usage.save(update_fields=["reserved_until"])
        client = Mock()
        client.order.fetch.return_value = {"id": payment.razorpay_order_id, "receipt": f"zivara_{order.pk}", "status": "expired"}
        with override_settings(RAZORPAY_KEY_ID="rzp_test_coupon", RAZORPAY_KEY_SECRET="test-secret"):
            with patch("promotions.management.commands.expire_coupon_reservations.get_razorpay_client", return_value=client):
                call_command("expire_coupon_reservations", stdout=StringIO())
        usage.refresh_from_db()
        order.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(usage.status, "released")
        self.assertEqual(order.order_status, "cancelled")
        self.assertEqual(payment.payment_status, "cancelled")

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_redemptions_respect_total_limit(self):
        self.coupon.usage_limit = 1
        self.coupon.save(update_fields=["usage_limit"])
        users = [self.customer, User.objects.create_user("coupon-second@example.test", "Second Customer", password="test")]
        orders = [Order.objects.create(user=user, total_amount="799.00", final_amount="769.10") for user in users]
        barrier = Barrier(2)

        def reserve(order_id, user_id):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                from promotions.services import reserve_coupon_for_order
                with transaction.atomic():
                    order = Order.objects.select_related("user").get(pk=order_id)
                    reserve_coupon_for_order(order, "WELCOME10", Decimal("799.00"), consume=False)
                return "reserved"
            except ValidationError:
                return "rejected"
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda pair: reserve(*pair), [(orders[0].pk, users[0].pk), (orders[1].pk, users[1].pk)]))
        self.assertCountEqual(results, ["reserved", "rejected"])
        self.assertEqual(CouponUsage.objects.filter(coupon=self.coupon, status="reserved").count(), 1)

