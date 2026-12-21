import hashlib
import hmac
import json
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4
from unittest.mock import Mock, patch

from django.db import close_old_connections, transaction
from django.test import override_settings, skipUnlessDBFeature
from django.utils import timezone
from django.core.files.base import ContentFile
from tempfile import TemporaryDirectory
from PIL import Image
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITransactionTestCase

from accounts.models import Address, User
from cart.models import Cart, CartItem
from categories.models import Category
from orders.models import Order, OrderItem, OrderTracking, ReturnImage, ReturnItem, ReturnRequest, ReturnTracking
from orders.return_admin import transition_return
from orders.services import request_order_refund
from payments.models import Payment, RefundAttempt, ReturnRefundBatch, ReturnRefundPortion
from payments.test_support import record_test_capture
from payments.services import start_return_refund
from products.inventory import get_reserved_quantity
from products.models import Product, ProductVariant, StockMovement
from wallet.models import Wallet, WalletTransaction
from wallet.services import credit_wallet, debit_wallet, reserve_wallet_balance
from payments.services import _capture_wallet_for_order


class AdminReturnManagementTests(APITransactionTestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="admin-returns@example.test", full_name="Return Admin", password="test", is_admin=True)
        self.customer = User.objects.create_user(email="return-customer@example.test", full_name="Return Customer", password="test")
        category = Category.objects.create(name="Return Test Category")
        self.product = Product.objects.create(name="Return Test Product", category=category, is_active=True)
        self.original = ProductVariant.objects.create(product=self.product, colour="Gold", price="100.00", stock=10)
        self.replacement = ProductVariant.objects.create(product=self.product, colour="Silver", price="100.00", stock=4)

    def make_return(self, *, return_type="refund", variant=None, replacement=None, quantity=1, total="100.00", discount="0.00", tax="0.00", shipping="0.00", create_return_request=True, create_capture=True):
        variant = variant or self.original
        total = Decimal(total)
        discount, tax, shipping = Decimal(discount), Decimal(tax), Decimal(shipping)
        order = Order.objects.create(
            user=self.customer, total_amount=total, coupon_discount=discount,
            tax_amount=tax, shipping_charge=shipping,
            final_amount=total - discount + tax + shipping,
            order_status="delivered", stock_deducted=True,
        )
        OrderTracking.objects.create(order=order, status="delivered")
        item = OrderItem.objects.create(
            order=order, variant=variant, product_name=self.product.name,
            variant_details=variant.colour, quantity=quantity,
            unit_price=total / quantity, total_price=total,
        )
        payment = Payment.objects.create(
            order=order, payment_method="Online", payment_status="paid",
            amount=order.final_amount, razorpay_order_id=f"order_test_{order.pk}",
            razorpay_payment_id=f"pay_test_{order.pk}", paid_at=timezone.now(),
        )
        if create_capture:
            record_test_capture(payment)
        return_request = None
        if create_return_request:
            return_request = ReturnRequest.objects.create(
                order=order, reason="Product not as expected", product_condition="unused",
                return_type=return_type, refund_method="original_payment" if return_type == "refund" else None,
                refund_amount=total - discount + tax if return_type == "refund" else None,
                refund_status="not_initiated" if return_type == "refund" else "not_applicable",
                declaration_accepted=True,
            )
            ReturnTracking.objects.create(return_request=return_request, status="submitted", description="Request submitted.")
            ReturnItem.objects.create(
                return_request=return_request, order_item=item, quantity=quantity,
                refund_amount=total - discount + tax if return_type == "refund" else Decimal("0.00"),
                replacement_variant=replacement,
                replacement_colour=replacement.colour if replacement else "",
            )
        return order, item, payment, return_request

    def test_admin_order_and_return_serializers_read_cash_reference_from_cod_payment(self):
        order, _, payment, return_request = self.make_return()
        payment.payment_method = "COD"
        payment.payment_status = "paid"
        payment.cash_collection_reference = f"CASH-TEST-{order.pk}"
        payment.cash_collected_at = timezone.now()
        payment.cash_collected_by = self.admin
        payment.save(update_fields=["payment_method", "payment_status", "cash_collection_reference", "cash_collected_at", "cash_collected_by"])
        self.client.force_authenticate(self.admin)

        listing = self.client.get("/api/adminpanel/orders/", {"search": order.order_number})
        self.assertEqual(listing.status_code, status.HTTP_200_OK, listing.data)
        self.assertEqual(listing.data["results"][0]["cash_collection_reference"], payment.cash_collection_reference)
        detail = self.client.get(f"/api/adminpanel/orders/{order.pk}/")
        self.assertEqual(detail.status_code, status.HTTP_200_OK, detail.data)
        self.assertEqual(detail.data["cash_collection_reference"], payment.cash_collection_reference)
        return_detail = self.client.get(f"/api/adminpanel/returns/{return_request.pk}/")
        self.assertEqual(return_detail.status_code, status.HTTP_200_OK, return_detail.data)
        self.assertEqual(return_detail.data["cash_collection_reference"], payment.cash_collection_reference)

    def test_customer_order_details_expose_wallet_refund_for_verified_collected_cod(self):
        order, _ = self.make_delivered_order_item()
        Payment.objects.create(
            order=order, payment_method="COD", payment_status="paid", amount=order.final_amount,
            paid_at=timezone.now(), cash_collection_reference=f"COLLECTED-{order.pk}",
            cash_collected_at=timezone.now(), cash_collected_by=self.admin,
        )
        self.client.force_authenticate(self.customer)
        response = self.client.get(f"/api/orders/my-orders/{order.pk}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["return_eligibility"], {
            "eligible": True, "refund_methods": ["wallet"],
            "wallet_agreement_required": True,
            "wallet_consent_text": "I agree to receive the eligible refund as ZIVARA Wallet balance for future purchases.",
            "message": "",
        })

    @override_settings(ONLINE_WALLET_RETURN_REFUNDS_ENABLED=True)
    def test_verified_online_order_offers_original_and_wallet_destinations(self):
        order, _, _, _ = self.make_return(create_return_request=False)
        self.client.force_authenticate(self.customer)
        response = self.client.get(f"/api/orders/my-orders/{order.pk}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["return_eligibility"]["refund_methods"], ["original_payment", "wallet"])
        self.assertTrue(response.data["return_eligibility"]["wallet_agreement_required"])
        self.assertIn("future purchases", response.data["return_eligibility"]["wallet_consent_text"])

    @override_settings(ONLINE_WALLET_RETURN_REFUNDS_ENABLED=False)
    def test_online_wallet_destination_stays_disabled_until_provider_terms_are_confirmed(self):
        order, item, _, _ = self.make_return(create_return_request=False)
        self.client.force_authenticate(self.customer)
        detail = self.client.get(f"/api/orders/my-orders/{order.pk}/")
        self.assertEqual(detail.data["return_eligibility"]["refund_methods"], ["original_payment"])
        with self.assertRaises(ValidationError):
            request_order_refund(self.customer, order.pk, {
                "return_type": "refund", "reason": "Request online payment wallet refund",
                "product_condition": "unused", "declaration_accepted": True,
                "refund_method": "wallet", "wallet_refund_agreement": True,
                "items": [{"order_item_id": item.pk, "quantity": 1}], "images": [],
            })
        self.assertFalse(ReturnRequest.objects.filter(order=order).exists())

    @override_settings(ONLINE_WALLET_RETURN_REFUNDS_ENABLED=True)
    def test_online_wallet_return_requires_explicit_consent_and_does_not_credit_at_submission(self):
        order, item, _, _ = self.make_return(create_return_request=False)
        self.client.force_authenticate(self.customer)
        payload = {
            "items": json.dumps([{"order_item_id": item.pk, "quantity": 1}]),
            "return_type": "refund", "reason": "I prefer a wallet credit please",
            "product_condition": "unused", "refund_method": "wallet",
            "declaration_accepted": "true",
        }
        missing = self.client.post(f"/api/orders/my-orders/{order.pk}/return-refund/", payload, format="multipart")
        self.assertEqual(missing.status_code, status.HTTP_400_BAD_REQUEST, missing.data)
        self.assertFalse(ReturnRequest.objects.filter(order=order).exists())
        self.assertFalse(WalletTransaction.objects.filter(order=order, purpose="return_refund").exists())

        accepted = self.client.post(
            f"/api/orders/my-orders/{order.pk}/return-refund/",
            {**payload, "wallet_refund_agreement": "true"}, format="multipart",
        )
        self.assertEqual(accepted.status_code, status.HTTP_201_CREATED, accepted.data)
        request = ReturnRequest.objects.get(order=order)
        self.assertEqual(request.refund_method, "wallet")
        self.assertTrue(request.wallet_refund_agreement)
        self.assertEqual(WalletTransaction.objects.filter(order=order, purpose="return_refund").count(), 0)

    def test_customer_return_api_preserves_required_wallet_consent(self):
        order, item = self.make_delivered_order_item()
        Payment.objects.create(
            order=order, payment_method="COD", payment_status="paid", amount=order.final_amount,
            paid_at=timezone.now(), cash_collection_reference=f"COLLECTED-{order.pk}",
            cash_collected_at=timezone.now(), cash_collected_by=self.admin,
        )
        self.client.force_authenticate(self.customer)
        response = self.client.post(
            f"/api/orders/my-orders/{order.pk}/return-refund/",
            {
                "items": json.dumps([{"order_item_id": item.pk, "quantity": 1}]),
                "return_type": "refund", "reason": "Changed my mind about this item",
                "product_condition": "unused", "refund_method": "wallet",
                "wallet_refund_agreement": "true", "declaration_accepted": "true",
            }, format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return_request = ReturnRequest.objects.get(order=order)
        self.assertTrue(return_request.wallet_refund_agreement)
        self.assertEqual(WalletTransaction.objects.filter(order=order, purpose="return_refund").count(), 0)

    def test_uncollected_cod_does_not_offer_wallet_refund(self):
        order, _ = self.make_delivered_order_item()
        Payment.objects.create(
            order=order, payment_method="COD", payment_status="paid", amount=order.final_amount,
            paid_at=timezone.now(),
        )
        self.client.force_authenticate(self.customer)
        response = self.client.get(f"/api/orders/my-orders/{order.pk}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(response.data["return_eligibility"]["eligible"])
        self.assertEqual(response.data["return_eligibility"]["refund_methods"], [])

    @override_settings(ONLINE_WALLET_RETURN_REFUNDS_ENABLED=True)
    def test_online_wallet_refund_is_partial_idempotent_and_never_calls_razorpay(self):
        order, _, payment, return_request = self.make_return()
        return_request.refund_method = "wallet"
        return_request.wallet_refund_agreement = True
        return_request.status = "inspected"
        return_request.inspected_at = timezone.now()
        return_request.save(update_fields=["refund_method", "wallet_refund_agreement", "status", "inspected_at"])
        self.client.force_authenticate(self.admin)

        first_reference = uuid4()
        first = self.client.post(
            f"/api/adminpanel/returns/{return_request.pk}/refund/",
            {"amount": "35.00", "operation_reference": str(first_reference)}, format="json",
        )
        self.assertEqual(first.status_code, status.HTTP_200_OK, first.data)
        self.assertEqual(first.data["wallet_transaction_reference"], str(first_reference))
        self.assertEqual(Wallet.objects.get(user=self.customer).balance, Decimal("35.00"))
        payment.refresh_from_db()
        self.assertEqual(payment.payment_status, "paid")
        self.assertEqual(RefundAttempt.objects.filter(return_request=return_request).count(), 0)
        self.assertEqual(WalletTransaction.objects.filter(order=order, purpose="return_refund").count(), 1)

        duplicate = self.client.post(
            f"/api/adminpanel/returns/{return_request.pk}/refund/",
            {"amount": "35.00", "operation_reference": str(first_reference)}, format="json",
        )
        self.assertEqual(duplicate.status_code, status.HTTP_200_OK, duplicate.data)
        self.assertEqual(WalletTransaction.objects.filter(order=order, purpose="return_refund").count(), 1)

        final_reference = uuid4()
        final = self.client.post(
            f"/api/adminpanel/returns/{return_request.pk}/refund/",
            {"amount": "65.00", "operation_reference": str(final_reference)}, format="json",
        )
        self.assertEqual(final.status_code, status.HTTP_200_OK, final.data)
        self.assertEqual(Wallet.objects.get(user=self.customer).balance, Decimal("100.00"))
        self.assertEqual(WalletTransaction.objects.filter(order=order, purpose="return_refund").count(), 2)
        self.assertEqual(RefundAttempt.objects.filter(return_request=return_request).count(), 0)

        excessive = self.client.post(
            f"/api/adminpanel/returns/{return_request.pk}/refund/",
            {"amount": "0.01", "operation_reference": str(uuid4())}, format="json",
        )
        self.assertEqual(excessive.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Wallet.objects.get(user=self.customer).balance, Decimal("100.00"))

    @override_settings(ONLINE_WALLET_RETURN_REFUNDS_ENABLED=True)
    def test_wallet_refund_rejects_unverified_online_payment(self):
        order, _, payment, return_request = self.make_return()
        payment.razorpay_payment_id = ""
        payment.save(update_fields=["razorpay_payment_id"])
        return_request.refund_method = "wallet"
        return_request.wallet_refund_agreement = True
        return_request.status = "inspected"
        return_request.save(update_fields=["refund_method", "wallet_refund_agreement", "status"])
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            f"/api/adminpanel/returns/{return_request.pk}/refund/",
            {"amount": "100.00", "operation_reference": str(uuid4())}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertFalse(Wallet.objects.filter(user=self.customer).exists())
        self.assertFalse(WalletTransaction.objects.filter(order=order, purpose="return_refund").exists())

    def make_delivered_order_item(self, *, total="100.00"):
        total = Decimal(total)
        order = Order.objects.create(
            user=self.customer, total_amount=total, final_amount=total,
            order_status="delivered", stock_deducted=True,
        )
        OrderTracking.objects.create(order=order, status="delivered")
        item = OrderItem.objects.create(
            order=order, variant=self.original, product_name=self.product.name,
            variant_details=self.original.colour, quantity=1, unit_price=total,
            total_price=total,
        )
        return order, item

    @override_settings(ONLINE_WALLET_RETURN_REFUNDS_ENABLED=True)
    def test_mixed_wallet_razorpay_and_wallet_cod_returns_require_verified_tender(self):
        online_order, online_item = self.make_delivered_order_item()
        online = Payment.objects.create(order=online_order, payment_method="Online", payment_status="paid", amount="60.00",
                               razorpay_order_id=f"order_mix_{online_order.pk}", razorpay_payment_id=f"pay_mix_{online_order.pk}", paid_at=timezone.now())
        record_test_capture(online)
        Payment.objects.create(order=online_order, payment_method="Wallet", payment_status="paid", amount="40.00", paid_at=timezone.now())
        credit_wallet(self.customer, "40.00", purpose="referral_reward", operation_reference=f"seed-wallet-online:{online_order.pk}")
        debit_wallet(self.customer, "40.00", operation_reference=f"wallet-online:{online_order.pk}", order=online_order)
        self.client.force_authenticate(self.customer)
        online_detail = self.client.get(f"/api/orders/my-orders/{online_order.pk}/")
        self.assertEqual(online_detail.data["return_eligibility"]["refund_methods"], ["original_payment", "wallet"])
        base = {
            "return_type": "refund", "reason": "The item did not meet expectations",
            "product_condition": "unused", "declaration_accepted": True,
            "items": [{"order_item_id": online_item.pk, "quantity": 1}], "images": [],
            "refund_method": "original_payment",
        }
        accepted_online_mix = request_order_refund(self.customer, online_order.pk, base)
        self.assertEqual(accepted_online_mix.order_id, online_order.pk)

        cod_order, cod_item = self.make_delivered_order_item()
        Payment.objects.create(order=cod_order, payment_method="COD", payment_status="paid", amount="60.00",
                               cash_collection_reference=f"COD-COLLECTED-{cod_order.pk}", cash_collected_at=timezone.now(), cash_collected_by=self.admin, paid_at=timezone.now())
        Payment.objects.create(order=cod_order, payment_method="Wallet", payment_status="paid", amount="40.00", paid_at=timezone.now())
        credit_wallet(self.customer, "40.00", purpose="referral_reward", operation_reference=f"seed-wallet-cod:{cod_order.pk}")
        debit_wallet(self.customer, "40.00", operation_reference=f"wallet-cod:{cod_order.pk}", order=cod_order)
        cod_data = {**base, "refund_method": "wallet", "wallet_refund_agreement": True,
                    "items": [{"order_item_id": cod_item.pk, "quantity": 1}]}
        accepted_cod_mix = request_order_refund(self.customer, cod_order.pk, cod_data)
        self.assertEqual(accepted_cod_mix.order_id, cod_order.pk)

        uncollected_order, uncollected_item = self.make_delivered_order_item()
        Payment.objects.create(order=uncollected_order, payment_method="COD", payment_status="pending", amount="100.00")
        uncollected_result = None
        with self.assertRaises(ValidationError):
            uncollected_result = request_order_refund(self.customer, uncollected_order.pk, {
                **base, "refund_method": "wallet", "wallet_refund_agreement": True,
                "items": [{"order_item_id": uncollected_item.pk, "quantity": 1}],
            })
        self.assertIsNone(uncollected_result)

    def test_mixed_refund_rejects_wallet_tender_without_captured_debit(self):
        order, item = self.make_delivered_order_item()
        Payment.objects.create(
            order=order, payment_method="Online", payment_status="paid", amount="60.00",
            razorpay_order_id=f"order_unverified_{order.pk}",
            razorpay_payment_id=f"pay_unverified_{order.pk}", paid_at=timezone.now(),
        )
        # A paid-looking Wallet row is insufficient: successful checkout must
        # have captured a reservation and written its order-linked debit.
        Payment.objects.create(
            order=order, payment_method="Wallet", payment_status="paid",
            amount="40.00", paid_at=timezone.now(),
        )
        payload = {
            "return_type": "refund", "reason": "Unverified wallet tender",
            "product_condition": "unused", "declaration_accepted": True,
            "items": [{"order_item_id": item.pk, "quantity": 1}], "images": [],
            "refund_method": "original_payment",
        }
        with self.assertRaises(ValidationError):
            request_order_refund(self.customer, order.pk, payload)

    def test_wallet_only_and_collected_cod_returns_use_verified_sources(self):
        wallet_order, wallet_item = self.make_delivered_order_item()
        Payment.objects.create(order=wallet_order, payment_method="Wallet", payment_status="paid", amount="100.00", paid_at=timezone.now())
        credit_wallet(self.customer, "100.00", purpose="referral_reward", operation_reference=f"seed-wallet-only:{wallet_order.pk}")
        debit_wallet(self.customer, "100.00", operation_reference=f"wallet-only:{wallet_order.pk}", order=wallet_order)
        payload = {
            "return_type": "refund", "reason": "The item did not meet expectations",
            "product_condition": "unused", "declaration_accepted": True,
            "items": [{"order_item_id": wallet_item.pk, "quantity": 1}], "images": [],
            "refund_method": "wallet", "wallet_refund_agreement": True,
        }
        wallet_return = request_order_refund(self.customer, wallet_order.pk, payload)
        self.assertEqual(wallet_return.refund_method, "wallet")

        cod_order, cod_item = self.make_delivered_order_item()
        Payment.objects.create(
            order=cod_order, payment_method="COD", payment_status="paid", amount="100.00", paid_at=timezone.now(),
            cash_collection_reference=f"COD-ONLY-{cod_order.pk}", cash_collected_at=timezone.now(), cash_collected_by=self.admin,
        )
        cod_payload = {**payload, "wallet_refund_agreement": True,
                       "items": [{"order_item_id": cod_item.pk, "quantity": 1}]}
        cod_return = request_order_refund(self.customer, cod_order.pk, cod_payload)
        self.assertEqual(cod_return.refund_method, "wallet")

    def test_admin_list_search_filter_pagination_details_and_permissions(self):
        _, _, _, refund = self.make_return()
        _, _, _, exchange = self.make_return(return_type="exchange", replacement=self.replacement)
        self.make_return(return_type="exchange", replacement=self.replacement)
        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/adminpanel/returns/", {"search": refund.return_number, "status": "pending", "return_type": "refund", "page_size": 1})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["return_number"], refund.return_number)
        oldest = self.client.get("/api/adminpanel/returns/", {"sort": "oldest", "page_size": 10})
        self.assertEqual(oldest.status_code, status.HTTP_200_OK)
        self.assertEqual(oldest.data["results"][0]["id"], refund.pk)
        pages = self.client.get("/api/adminpanel/returns/", {"return_type": "exchange", "page_size": 1})
        self.assertEqual(pages.data["count"], 2)
        self.assertIsNotNone(pages.data["next"])
        self.assertEqual(self.client.get(f"/api/adminpanel/returns/{exchange.pk}/").status_code, status.HTTP_200_OK)
        self.client.force_authenticate(self.customer)
        self.assertEqual(self.client.get("/api/adminpanel/returns/").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(f"/api/adminpanel/returns/{refund.pk}/status/", {"status": "approved"}, format="json").status_code, status.HTTP_403_FORBIDDEN)

    def test_return_approval_rejection_pickup_inspection_and_only_resellable_stock_restore(self):
        _, _, _, return_request = self.make_return(quantity=3, total="300.00")
        self.client.force_authenticate(self.admin)
        endpoint = f"/api/adminpanel/returns/{return_request.pk}/status/"
        invalid_rejection = self.client.patch(endpoint, {"status": "rejected"}, format="json")
        self.assertEqual(invalid_rejection.status_code, status.HTTP_400_BAD_REQUEST)
        rejected = self.client.patch(endpoint, {"status": "rejected", "admin_response": "Evidence does not match."}, format="json")
        self.assertEqual(rejected.status_code, status.HTTP_200_OK, rejected.data)
        self.assertEqual(rejected.data["status"], "rejected")
        self.assertTrue(ReturnTracking.objects.filter(return_request=return_request, status="rejected").exists())

        _, _, _, return_request = self.make_return(quantity=3, total="300.00")
        endpoint = f"/api/adminpanel/returns/{return_request.pk}/status/"
        self.assertEqual(self.client.patch(endpoint, {"status": "approved"}, format="json").status_code, status.HTTP_200_OK)
        self.original.refresh_from_db()
        self.assertEqual(self.original.stock, 10)
        self.assertFalse(StockMovement.objects.filter(return_request=return_request, movement_type="restoration").exists())
        scheduled = self.client.patch(endpoint, {"status": "pickup_scheduled", "pickup_scheduled_at": "2026-12-13T10:00:00Z"}, format="json")
        self.assertEqual(scheduled.status_code, status.HTTP_200_OK, scheduled.data)
        self.assertIn("no courier booking", scheduled.data["tracking_history"][-1]["description"].lower())
        self.assertEqual(self.client.patch(endpoint, {"status": "picked_up"}, format="json").status_code, status.HTTP_200_OK)
        item = return_request.items.get()
        before = self.original.stock
        inspected = self.client.patch(endpoint, {"status": "inspected", "items": [{"id": item.pk, "resellable_quantity": 1}]}, format="json")
        self.assertEqual(inspected.status_code, status.HTTP_200_OK, inspected.data)
        self.original.refresh_from_db()
        self.assertEqual(self.original.stock, before + 1)
        self.assertEqual(StockMovement.objects.filter(return_request=return_request, movement_type="restoration").count(), 1)
        self.assertEqual(inspected.data["items"][0]["resellable_quantity"], 1)
        self.assertEqual(self.client.patch(endpoint, {"status": "approved"}, format="json").status_code, status.HTTP_400_BAD_REQUEST)

    def test_exchange_reserves_stock_checkout_respects_it_and_dispatch_deducts_once(self):
        order, _, _, return_request = self.make_return(return_type="exchange", replacement=self.replacement, quantity=2, total="200.00")
        self.client.force_authenticate(self.admin)
        endpoint = f"/api/adminpanel/returns/{return_request.pk}/status/"
        approved = self.client.patch(endpoint, {"status": "approved"}, format="json")
        self.assertEqual(approved.status_code, status.HTTP_200_OK, approved.data)
        self.replacement.refresh_from_db()
        self.assertEqual(self.replacement.stock, 4)
        self.assertEqual(get_reserved_quantity(self.replacement.pk), 2)
        self.assertEqual(StockMovement.objects.filter(return_request=return_request, movement_type="reservation").count(), 1)

        self.client.force_authenticate(self.customer)
        product_detail = self.client.get(f"/api/products/shop/{self.product.pk}/")
        self.assertEqual(product_detail.status_code, status.HTTP_200_OK)
        replacement_data = next(row for row in product_detail.data["product"]["variants"] if row["id"] == self.replacement.pk)
        self.assertEqual(replacement_data["stock"], 2)
        self.assertTrue(replacement_data["is_in_stock"])
        self.client.force_authenticate(self.admin)

        address = Address.objects.create(user=self.customer, full_name=self.customer.full_name, mobile="0000000000", street_address="Test Street", city="Test City", state="Test State", postal_code="00000")
        cart = Cart.objects.create(user=self.customer)
        CartItem.objects.create(cart=cart, variant=self.replacement, quantity=3)
        with self.assertRaises(ValidationError):
            from orders.services import create_cod_order
            create_cod_order(self.customer, address.pk, uuid4())

        self.client.patch(endpoint, {"status": "pickup_scheduled", "pickup_scheduled_at": "2026-12-13T10:00:00Z"}, format="json")
        self.client.patch(endpoint, {"status": "picked_up"}, format="json")
        return_item = return_request.items.get()
        self.client.patch(endpoint, {"status": "inspected", "items": [{"id": return_item.pk, "resellable_quantity": 0}]}, format="json")
        self.assertEqual(self.client.patch(endpoint, {"status": "replacement_preparing"}, format="json").status_code, status.HTTP_200_OK)
        dispatched = self.client.patch(endpoint, {"status": "replacement_shipped"}, format="json")
        self.assertEqual(dispatched.status_code, status.HTTP_200_OK, dispatched.data)
        self.replacement.refresh_from_db()
        self.assertEqual(self.replacement.stock, 2)
        self.assertEqual(get_reserved_quantity(self.replacement.pk), 0)
        self.assertEqual(StockMovement.objects.filter(return_request=return_request, movement_type="reservation_deduction").count(), 1)
        self.assertIn("no courier booking", dispatched.data["tracking_history"][-1]["description"].lower())
        self.assertEqual(self.client.patch(endpoint, {"status": "replacement_delivered"}, format="json").status_code, status.HTTP_200_OK)
        completed = self.client.patch(endpoint, {"status": "completed"}, format="json")
        self.assertEqual(completed.status_code, status.HTTP_200_OK)
        self.assertTrue(ReturnTracking.objects.filter(return_request=return_request, status="completed").exists())

    def test_exchange_cancellation_releases_reservation_once(self):
        _, _, _, return_request = self.make_return(return_type="exchange", replacement=self.replacement, quantity=2, total="200.00")
        self.client.force_authenticate(self.admin)
        endpoint = f"/api/adminpanel/returns/{return_request.pk}/status/"
        self.client.patch(endpoint, {"status": "approved"}, format="json")
        response = self.client.patch(endpoint, {"status": "cancelled", "admin_response": "Customer request cancelled."}, format="json")
        repeated = self.client.patch(endpoint, {"status": "cancelled", "admin_response": "Customer request cancelled."}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(repeated.status_code, status.HTTP_200_OK)
        self.assertEqual(get_reserved_quantity(self.replacement.pk), 0)
        self.assertEqual(StockMovement.objects.filter(return_request=return_request, movement_type="reservation_release").count(), 1)

    @override_settings(RAZORPAY_KEY_ID="rzp_test_phase3", RAZORPAY_KEY_SECRET="test-only")
    @patch("payments.services.get_razorpay_client")
    def test_partial_refund_is_verified_idempotent_and_stored_in_history(self, get_client):
        _, _, payment, return_request = self.make_return(total="200.00", discount="10.00", tax="9.00", shipping="5.00")
        self.client.force_authenticate(self.admin)
        endpoint = f"/api/adminpanel/returns/{return_request.pk}/status/"
        self.client.patch(endpoint, {"status": "approved"}, format="json")
        self.client.patch(endpoint, {"status": "pickup_scheduled", "pickup_scheduled_at": "2026-12-13T10:00:00Z"}, format="json")
        self.client.patch(endpoint, {"status": "picked_up"}, format="json")
        item = return_request.items.get()
        self.client.patch(endpoint, {"status": "inspected", "items": [{"id": item.pk, "resellable_quantity": 0}]}, format="json")

        client = Mock()
        client.payment.fetch.return_value = {"id": payment.razorpay_payment_id, "order_id": payment.razorpay_order_id, "amount": 20400, "currency": "INR", "status": "captured"}
        client.payment.fetch_multiple_refund.return_value = {"items": []}
        refund = {"id": "rfnd_test_partial", "payment_id": payment.razorpay_payment_id, "amount": 2000, "currency": "INR", "receipt": "set-by-test", "status": "processed"}
        def create_refund(payment_id, options):
            refund["receipt"] = options["receipt"]
            return refund.copy()
        client.payment.refund.side_effect = create_refund
        get_client.return_value = client
        operation = str(uuid4())
        payload = {"amount": "20.00", "operation_reference": operation}
        response = self.client.post(f"/api/adminpanel/returns/{return_request.pk}/refund/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["refund_attempt"]["status"], "successful")
        self.assertEqual(response.data["return_request"]["eligible_refund_amount"], "179.00")
        self.assertEqual(RefundAttempt.objects.filter(return_request=return_request).count(), 1)
        self.assertEqual(ReturnTracking.objects.filter(return_request=return_request, status="partially_refunded").count(), 1)
        payment.refresh_from_db()
        self.assertEqual(payment.payment_status, "partially_refunded")

        repeated = self.client.post(f"/api/adminpanel/returns/{return_request.pk}/refund/", payload, format="json")
        self.assertEqual(repeated.status_code, status.HTTP_200_OK)
        self.assertEqual(RefundAttempt.objects.filter(return_request=return_request).count(), 1)
        self.assertEqual(client.payment.refund.call_count, 1)
        self.client.force_authenticate(self.customer)
        customer_status = self.client.get(f"/api/orders/my-orders/{return_request.order_id}/return-status/")
        self.assertEqual(customer_status.status_code, status.HTTP_200_OK, customer_status.data)
        customer_return = customer_status.data["return_request"]
        self.assertEqual(customer_return["refund_status"], "partially_refunded")
        self.assertEqual(customer_return["eligible_refund_amount"], "179.00")
        self.assertEqual(customer_return["refunded_amount"], "20.00")

    @override_settings(RAZORPAY_KEY_ID="rzp_test_phase3", RAZORPAY_KEY_SECRET="test-only")
    @patch("payments.services.get_razorpay_client")
    def test_failed_gateway_refund_records_failure_and_excessive_amount_is_rejected(self, get_client):
        _, _, payment, return_request = self.make_return()
        self.client.force_authenticate(self.admin)
        endpoint = f"/api/adminpanel/returns/{return_request.pk}/status/"
        for target, extra in (("approved", {}), ("pickup_scheduled", {"pickup_scheduled_at": "2026-12-13T10:00:00Z"}), ("picked_up", {})):
            self.client.patch(endpoint, {"status": target, **extra}, format="json")
        item = return_request.items.get()
        self.client.patch(endpoint, {"status": "inspected", "items": [{"id": item.pk, "resellable_quantity": 0}]}, format="json")
        operation = str(uuid4())
        excessive = self.client.post(f"/api/adminpanel/returns/{return_request.pk}/refund/", {"amount": "100.01", "operation_reference": operation}, format="json")
        self.assertEqual(excessive.status_code, status.HTTP_400_BAD_REQUEST)
        get_client.return_value.payment.fetch.return_value = {"id": payment.razorpay_payment_id, "order_id": payment.razorpay_order_id, "amount": 10000, "currency": "INR", "status": "captured"}
        get_client.return_value.payment.fetch_multiple_refund.return_value = {"items": []}
        failed_refund = {"id": "rfnd_test_failed", "payment_id": payment.razorpay_payment_id, "amount": 10000, "currency": "INR", "receipt": "", "status": "failed"}
        def fail_refund(payment_id, options):
            failed_refund["receipt"] = options["receipt"]
            return failed_refund.copy()
        get_client.return_value.payment.refund.side_effect = fail_refund
        failed = self.client.post(f"/api/adminpanel/returns/{return_request.pk}/refund/", {"amount": "100.00", "operation_reference": str(uuid4())}, format="json")
        self.assertEqual(failed.status_code, status.HTTP_200_OK, failed.data)
        self.assertEqual(failed.data["refund_attempt"]["status"], "failed")
        self.assertEqual(failed.data["return_request"]["status"], "refund_failed")
        self.assertTrue(ReturnTracking.objects.filter(return_request=return_request, status="refund_failed").exists())

    @override_settings(RAZORPAY_KEY_ID="rzp_test_phase3", RAZORPAY_KEY_SECRET="test-only")
    @patch("payments.services.get_razorpay_client")
    def test_uncertain_gateway_response_is_not_retried(self, get_client):
        _, _, payment, return_request = self.make_return()
        self.client.force_authenticate(self.admin)
        endpoint = f"/api/adminpanel/returns/{return_request.pk}/status/"
        for target, extra in (("approved", {}), ("pickup_scheduled", {"pickup_scheduled_at": "2026-12-13T10:00:00Z"}), ("picked_up", {})):
            self.client.patch(endpoint, {"status": target, **extra}, format="json")
        item = return_request.items.get()
        self.client.patch(endpoint, {"status": "inspected", "items": [{"id": item.pk, "resellable_quantity": 0}]}, format="json")
        client = Mock()
        client.payment.fetch.return_value = {"id": payment.razorpay_payment_id, "order_id": payment.razorpay_order_id, "amount": 10000, "currency": "INR", "status": "captured"}
        client.payment.fetch_multiple_refund.return_value = {"items": []}
        client.payment.refund.side_effect = TimeoutError("simulated timeout after gateway call")
        get_client.return_value = client
        payload = {"amount": "30.00", "operation_reference": str(uuid4())}
        first = self.client.post(f"/api/adminpanel/returns/{return_request.pk}/refund/", payload, format="json")
        self.assertEqual(first.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(first.data["refund_attempt"]["status"], "uncertain")
        second = self.client.post(f"/api/adminpanel/returns/{return_request.pk}/refund/", payload, format="json")
        self.assertEqual(second.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(client.payment.refund.call_count, 1)
        self.assertEqual(RefundAttempt.objects.filter(return_request=return_request).count(), 1)

    @override_settings(RAZORPAY_WEBHOOK_SECRET="phase3-webhook-test")
    def test_signed_refund_webhook_is_required_for_success_updates(self):
        _, _, payment, return_request = self.make_return()
        return_request.approved_refund_amount = Decimal("25.00")
        return_request.status = "refund_processing"
        return_request.refund_status = "processing"
        return_request.save(update_fields=["approved_refund_amount", "status", "refund_status"])
        attempt = RefundAttempt.objects.create(payment=payment, return_request=return_request, amount="25.00", receipt="ret-webhook-test", operation_reference=uuid4(), status="uncertain")
        payload = {"event": "refund.processed", "payload": {"refund": {"entity": {"id": "rfnd_webhook", "payment_id": payment.razorpay_payment_id, "amount": 2500, "currency": "INR", "receipt": attempt.receipt, "status": "processed"}}}}
        body = json.dumps(payload).encode()
        signature = hmac.new(b"phase3-webhook-test", body, hashlib.sha256).hexdigest()
        response = self.client.generic("POST", "/api/payments/razorpay-webhook/", body, content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE=signature)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "successful")
        invalid = self.client.generic("POST", "/api/payments/razorpay-webhook/", body, content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE="bad")
        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)

    @override_settings(RAZORPAY_KEY_ID="rzp_test_phase3", RAZORPAY_KEY_SECRET="test-only")
    @patch("payments.services.get_razorpay_client")
    def test_pending_refund_remains_pending_until_verified_webhook(self, get_client):
        _, _, payment, return_request = self.make_return()
        self.client.force_authenticate(self.admin)
        return_request.status = "inspected"
        return_request.inspected_at = __import__("django.utils.timezone", fromlist=["now"]).now()
        return_request.save(update_fields=["status", "inspected_at"])
        attempt_uuid = str(uuid4())
        client = Mock()
        client.payment.fetch.return_value = {"id": payment.razorpay_payment_id, "order_id": payment.razorpay_order_id, "amount": 10000, "currency": "INR", "status": "captured"}
        client.payment.fetch_multiple_refund.return_value = {"items": []}
        refund = {"id": "rfnd_pending_test", "payment_id": payment.razorpay_payment_id, "amount": 2500, "currency": "INR", "receipt": "", "status": "pending"}
        def pending_refund(payment_id, options):
            refund["receipt"] = options["receipt"]
            return refund.copy()
        client.payment.refund.side_effect = pending_refund
        get_client.return_value = client
        pending = self.client.post(f"/api/adminpanel/returns/{return_request.pk}/refund/", {"amount": "25.00", "operation_reference": attempt_uuid}, format="json")
        self.assertEqual(pending.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(pending.data["refund_attempt"]["status"], "processing")
        self.assertEqual(pending.data["return_request"]["status"], "refund_processing")
        payload = {"event": "refund.processed", "payload": {"refund": {"entity": {**refund, "status": "processed"}}}}
        body = json.dumps(payload).encode()
        signature = hmac.new(b"phase3-webhook-test", body, hashlib.sha256).hexdigest()
        with override_settings(RAZORPAY_WEBHOOK_SECRET="phase3-webhook-test"):
            confirmed = self.client.generic("POST", "/api/payments/razorpay-webhook/", body, content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE=signature)
        self.assertEqual(confirmed.status_code, status.HTTP_200_OK)
        attempt = RefundAttempt.objects.get(operation_reference=attempt_uuid)
        self.assertEqual(attempt.status, "successful")

    def test_return_evidence_is_private_to_owner_or_admin(self):
        _, _, _, return_request = self.make_return()
        outsider = User.objects.create_user(email="outsider-evidence@example.test", full_name="Outsider", password="test")
        image = BytesIO()
        Image.new("RGB", (8, 8), "green").save(image, format="PNG")
        image_bytes = image.getvalue()
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root), \
             patch("config.private_media.cloudinary.uploader.upload") as upload, \
             patch("config.private_media.cloudinary_url", return_value=("https://example.test/private", {})), \
             patch("requests.get") as get:
            upload.side_effect = lambda content, **kw: {
                "public_id": kw["public_id"], "type": "authenticated",
                "resource_type": "image", "format": "png",
            }
            upstream = get.return_value.__enter__.return_value
            upstream.status_code = 200
            upstream.iter_content.return_value = [image_bytes]
            for cloud in (False, True):
                with self.subTest(cloud=cloud), override_settings(
                    CLOUDINARY_PRIVATE_MEDIA_ENABLED=cloud, CLOUDINARY_CLOUD_NAME="test-cloud",
                    CLOUDINARY_API_KEY="test-key", CLOUDINARY_API_SECRET="test-secret",
                ):
                    evidence = ReturnImage(return_request=return_request)
                    evidence.image.save("proof.png", ContentFile(image_bytes), save=True)
                    path = f"/api/orders/private-evidence/{evidence.pk}/"
                    admin_path = f"/api/adminpanel/returns/evidence/{evidence.pk}/"
                    get.reset_mock()
                    self.client.force_authenticate(outsider)
                    self.assertEqual(self.client.get(path).status_code, status.HTTP_403_FORBIDDEN)
                    self.assertEqual(self.client.get(admin_path).status_code, status.HTTP_403_FORBIDDEN)
                    get.assert_not_called()
                    self.client.force_authenticate(self.customer)
                    owner = self.client.get(path)
                    self.assertEqual(owner.status_code, status.HTTP_200_OK)
                    self.assertEqual(b"".join(owner.streaming_content), image_bytes)
                    self.assertIn("no-store", owner["Cache-Control"])
                    owner.close()
                    self.client.force_authenticate(self.admin)
                    admin_response = self.client.get(admin_path)
                    self.assertEqual(admin_response.status_code, status.HTTP_200_OK)
                    admin_response.close()
                    self.assertEqual(get.call_count, 2 if cloud else 0)
                    if cloud:
                        self.assertFalse(get.call_args.kwargs["allow_redirects"])
                        self.assertEqual(upload.call_args.kwargs["type"], "authenticated")

    @patch("payments.services.get_razorpay_client")
    def test_unsupported_payment_and_non_test_credentials_never_start_refunds(self, get_client):
        _, _, payment, return_request = self.make_return()
        return_request.status = "inspected"
        return_request.save(update_fields=["status"])
        self.client.force_authenticate(self.admin)
        endpoint = f"/api/adminpanel/returns/{return_request.pk}/refund/"
        payload = {"amount": "10.00", "operation_reference": str(uuid4())}
        with override_settings(RAZORPAY_KEY_ID="rzp_live_placeholder", RAZORPAY_KEY_SECRET="placeholder"):
            live = self.client.post(endpoint, payload, format="json")
        self.assertEqual(live.status_code, status.HTTP_400_BAD_REQUEST)
        get_client.assert_not_called()
        self.assertFalse(RefundAttempt.objects.filter(return_request=return_request).exists())

        payment.payment_method = "COD"
        payment.save(update_fields=["payment_method"])
        with override_settings(RAZORPAY_KEY_ID="rzp_test_phase3", RAZORPAY_KEY_SECRET="test-only"):
            unsupported = self.client.post(endpoint, {**payload, "operation_reference": str(uuid4())}, format="json")
        self.assertEqual(unsupported.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Unsupported payment method", unsupported.data["detail"])
        get_client.assert_not_called()

    def make_mixed_return(self, *, total="100.00", wallet_amount="40.00", quantity=1, returned_quantity=None, eligible_amount=None):
        order, item, online_payment, return_request = self.make_return(total=total, quantity=quantity, create_capture=False)
        wallet_amount = Decimal(wallet_amount)
        online_payment.amount = order.final_amount - wallet_amount
        online_payment.save(update_fields=["amount"])
        record_test_capture(online_payment)
        # Mirror successful checkout: fund the wallet, reserve the tender, then
        # capture it through the production service so the order debit ledger
        # and paid timestamp are genuine verification evidence.
        credit_wallet(self.customer, wallet_amount + Decimal("10.00"), purpose="referral_reward",
                      operation_reference=f"mixed-wallet-seed:{order.pk}")
        reservation = reserve_wallet_balance(
            self.customer, wallet_amount, order=order,
            operation_reference=f"order:{order.pk}:wallet-reservation",
        )
        wallet_payment = Payment.objects.create(
            order=order, payment_method="Wallet", payment_status="pending", amount=wallet_amount,
            transaction_id=f"wallet-reservation:{reservation.pk}",
        )
        with transaction.atomic():
            _capture_wallet_for_order(order)
        wallet_payment.refresh_from_db()
        self.assertEqual(wallet_payment.payment_status, "paid")
        self.assertIsNotNone(wallet_payment.paid_at)
        self.assertTrue(WalletTransaction.objects.filter(
            order=order, transaction_type="debit", purpose="order_payment",
            amount=wallet_amount,
        ).exists())
        if returned_quantity is not None:
            return_item = return_request.items.get()
            return_item.quantity = returned_quantity
            return_item.refund_amount = Decimal(eligible_amount)
            return_item.save(update_fields=["quantity", "refund_amount"])
            return_request.refund_amount = Decimal(eligible_amount)
            return_request.save(update_fields=["refund_amount"])
        return_request.status = "inspected"
        return_request.inspected_at = timezone.now()
        return_request.save(update_fields=["status", "inspected_at"])
        return order, item, wallet_payment, online_payment, return_request

    @override_settings(ONLINE_WALLET_RETURN_REFUNDS_ENABLED=True)
    def test_mixed_online_wallet_tender_can_be_refunded_entirely_to_wallet(self):
        order, _, wallet_payment, online_payment, return_request = self.make_mixed_return()
        return_request.refund_method = "wallet"
        return_request.wallet_refund_agreement = True
        return_request.save(update_fields=["refund_method", "wallet_refund_agreement"])
        initial_balance = Wallet.objects.get(user=self.customer).balance
        self.client.force_authenticate(self.admin)
        operation_reference = uuid4()
        response = self.client.post(
            f"/api/adminpanel/returns/{return_request.pk}/refund/",
            {"amount": "100.00", "operation_reference": str(operation_reference)}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(Wallet.objects.get(user=self.customer).balance, initial_balance + Decimal("100.00"))
        self.assertEqual(WalletTransaction.objects.filter(order=order, purpose="return_refund").count(), 1)
        self.assertEqual(ReturnRefundBatch.objects.filter(return_request=return_request).count(), 0)
        self.assertEqual(RefundAttempt.objects.filter(return_request=return_request).count(), 0)
        wallet_payment.refresh_from_db(); online_payment.refresh_from_db()
        self.assertEqual(wallet_payment.payment_status, "paid")
        self.assertEqual(online_payment.payment_status, "paid")
        self.assertEqual(response.data["return_request"]["refund_method"], "wallet")
        self.assertTrue(response.data["return_request"]["wallet_refund_agreement"])

    @override_settings(ONLINE_WALLET_RETURN_REFUNDS_ENABLED=True)
    def test_mixed_partial_return_wallet_destination_reduces_remaining_capacity(self):
        order, _, _, _, return_request = self.make_mixed_return(
            total="200.00", wallet_amount="80.00", quantity=2,
            returned_quantity=1, eligible_amount="100.00",
        )
        return_request.refund_method = "wallet"
        return_request.wallet_refund_agreement = True
        return_request.save(update_fields=["refund_method", "wallet_refund_agreement"])
        self.client.force_authenticate(self.admin)
        first = self.client.post(
            f"/api/adminpanel/returns/{return_request.pk}/refund/",
            {"amount": "40.00", "operation_reference": str(uuid4())}, format="json",
        )
        self.assertEqual(first.status_code, status.HTTP_200_OK, first.data)
        self.assertEqual(first.data["return_request"]["eligible_refund_amount"], "60.00")
        before_second = Wallet.objects.get(user=self.customer).balance
        second = self.client.post(
            f"/api/adminpanel/returns/{return_request.pk}/refund/",
            {"amount": "60.00", "operation_reference": str(uuid4())}, format="json",
        )
        self.assertEqual(second.status_code, status.HTTP_200_OK, second.data)
        self.assertEqual(Wallet.objects.get(user=self.customer).balance, before_second + Decimal("60.00"))
        self.assertEqual(WalletTransaction.objects.filter(order=order, purpose="return_refund").count(), 2)
        payments = list(Payment.objects.filter(order=order).order_by("id"))
        from payments.services import get_verified_order_payment_totals
        _, capacity, _ = get_verified_order_payment_totals(order, payments)
        self.assertEqual(capacity, Decimal("100.00"))
        # The order still has its original verified tender capacity; the two
        # wallet credits consume only the eligible $100 return allocation.
        self.assertEqual(second.data["return_request"]["refunded_amount"], "100.00")

    @skipUnlessDBFeature("has_select_for_update")
    @override_settings(ONLINE_WALLET_RETURN_REFUNDS_ENABLED=True)
    def test_concurrent_duplicate_online_wallet_credits_are_idempotent(self):
        order, _, _, return_request = self.make_return()
        return_request.refund_method = "wallet"
        return_request.wallet_refund_agreement = True
        return_request.status = "inspected"
        return_request.save(update_fields=["refund_method", "wallet_refund_agreement", "status"])
        reference = str(uuid4())
        barrier = Barrier(2)
        return_id, administrator_id = return_request.pk, self.admin.pk

        def issue():
            close_old_connections()
            try:
                administrator = User.objects.get(pk=administrator_id)
                barrier.wait(timeout=5)
                from wallet.services import process_return_wallet_refund
                _, tx = process_return_wallet_refund(
                    return_id=return_id, amount=Decimal("100.00"),
                    operation_reference=reference, administrator=administrator,
                )
                return tx.pk
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: issue(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(WalletTransaction.objects.filter(order=order, purpose="return_refund").count(), 1)
        self.assertEqual(Wallet.objects.get(user=self.customer).balance, Decimal("100.00"))

    def mock_mixed_gateway(self, get_client, payment, *, outcome="processed"):
        client = Mock()
        client.payment.fetch.return_value = {
            "id": payment.razorpay_payment_id, "order_id": payment.razorpay_order_id,
            "amount": int(payment.amount * 100), "currency": "INR", "status": "captured",
        }
        client.payment.fetch_multiple_refund.return_value = {"items": []}
        def submit(payment_id, options):
            if outcome == "timeout":
                raise TimeoutError("simulated gateway timeout")
            return {
                "id": f"rfnd_mixed_{options['receipt'][-8:]}", "payment_id": payment_id,
                "amount": options["amount"], "currency": "INR", "receipt": options["receipt"],
                "status": outcome,
            }
        client.payment.refund.side_effect = submit
        get_client.return_value = client
        return client

    @override_settings(RAZORPAY_KEY_ID="rzp_test_mixed", RAZORPAY_KEY_SECRET="test-only")
    @patch("payments.services.get_razorpay_client")
    def test_mixed_full_refund_is_allocated_proportionally_and_duplicate_safe(self, get_client):
        order, _, wallet_payment, online_payment, return_request = self.make_mixed_return()
        client = self.mock_mixed_gateway(get_client, online_payment)
        self.client.force_authenticate(self.admin)
        payload = {"amount": "100.00", "operation_reference": str(uuid4())}
        response = self.client.post(f"/api/adminpanel/returns/{return_request.pk}/refund/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        batch = ReturnRefundBatch.objects.get(return_request=return_request)
        portions = {row.source: row for row in batch.portions.all()}
        self.assertEqual(portions["Wallet"].amount, Decimal("40.00"))
        self.assertEqual(portions["Online"].amount, Decimal("60.00"))
        self.assertEqual(batch.status, "successful")
        wallet_payment.refresh_from_db(); online_payment.refresh_from_db(); return_request.refresh_from_db()
        self.assertEqual(wallet_payment.payment_status, "refunded")
        self.assertEqual(online_payment.payment_status, "refunded")
        self.assertEqual(return_request.refunded_amount, Decimal("100.00"))
        wallet = Wallet.objects.get(user=self.customer)
        self.assertEqual(wallet.balance, Decimal("50.00"))

        repeated = self.client.post(f"/api/adminpanel/returns/{return_request.pk}/refund/", payload, format="json")
        self.assertEqual(repeated.status_code, status.HTTP_200_OK, repeated.data)
        self.assertEqual(WalletTransaction.objects.filter(order=order, purpose="return_refund").count(), 1)
        self.assertEqual(RefundAttempt.objects.filter(return_request=return_request).count(), 1)
        self.assertEqual(client.payment.refund.call_count, 1)
        self.assertEqual(response.data["return_request"]["refund_batches"][0]["portions"][0]["status"], "successful")
        self.client.force_authenticate(self.customer)
        customer_status = self.client.get(f"/api/orders/my-orders/{return_request.order_id}/return-status/")
        self.assertEqual(customer_status.status_code, status.HTTP_200_OK, customer_status.data)
        customer_batch = customer_status.data["return_request"]["refund_batches"][0]
        self.assertEqual({portion["source"] for portion in customer_batch["portions"]}, {"Wallet", "Online"})
        self.assertTrue(all(portion["status"] == "successful" for portion in customer_batch["portions"]))

    @override_settings(RAZORPAY_KEY_ID="rzp_test_mixed", RAZORPAY_KEY_SECRET="test-only")
    @patch("payments.services.get_razorpay_client")
    def test_mixed_partial_product_return_refunds_only_allocated_amount(self, get_client):
        _, _, wallet_payment, online_payment, return_request = self.make_mixed_return(
            total="200.00", wallet_amount="80.00", quantity=2,
            returned_quantity=1, eligible_amount="100.00",
        )
        self.mock_mixed_gateway(get_client, online_payment)
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            f"/api/adminpanel/returns/{return_request.pk}/refund/",
            {"amount": "100.00", "operation_reference": str(uuid4())}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        batch = ReturnRefundBatch.objects.get(return_request=return_request)
        self.assertEqual(batch.amount, Decimal("100.00"))
        self.assertEqual(batch.portions.get(source="Wallet").amount, Decimal("40.00"))
        self.assertEqual(batch.portions.get(source="Online").amount, Decimal("60.00"))
        self.assertEqual(wallet_payment.amount + online_payment.amount, Decimal("200.00"))
        self.assertEqual(response.data["return_request"]["eligible_refund_amount"], "0.00")

    @override_settings(RAZORPAY_KEY_ID="rzp_test_mixed", RAZORPAY_KEY_SECRET="test-only")
    @patch("payments.services.get_razorpay_client")
    def test_mixed_gateway_timeout_reconciles_without_duplicate_submission(self, get_client):
        order, _, _, online_payment, return_request = self.make_mixed_return()
        client = self.mock_mixed_gateway(get_client, online_payment, outcome="timeout")
        self.client.force_authenticate(self.admin)
        payload = {"amount": "100.00", "operation_reference": str(uuid4())}
        first = self.client.post(f"/api/adminpanel/returns/{return_request.pk}/refund/", payload, format="json")
        self.assertEqual(first.status_code, status.HTTP_202_ACCEPTED, first.data)
        batch = ReturnRefundBatch.objects.get(return_request=return_request)
        self.assertEqual(batch.portions.get(source="Wallet").status, "successful")
        self.assertEqual(batch.portions.get(source="Online").status, "uncertain")
        second = self.client.post(f"/api/adminpanel/returns/{return_request.pk}/refund/", payload, format="json")
        self.assertEqual(second.status_code, status.HTTP_202_ACCEPTED, second.data)
        self.assertEqual(client.payment.refund.call_count, 1)
        self.assertEqual(WalletTransaction.objects.filter(order=order, purpose="return_refund").count(), 1)
        self.assertEqual(batch.portions.get(source="Wallet").amount, Decimal("40.00"))

    @override_settings(RAZORPAY_KEY_ID="rzp_test_mixed", RAZORPAY_KEY_SECRET="test-only")
    @patch("payments.services.get_razorpay_client")
    def test_mixed_failed_gateway_leg_retries_without_recrediting_wallet(self, get_client):
        order, _, _, online_payment, return_request = self.make_mixed_return()
        client = self.mock_mixed_gateway(get_client, online_payment, outcome="failed")
        self.client.force_authenticate(self.admin)
        reference = str(uuid4())
        endpoint = f"/api/adminpanel/returns/{return_request.pk}/refund/"
        payload = {"amount": "100.00", "operation_reference": reference}
        failed = self.client.post(endpoint, payload, format="json")
        self.assertEqual(failed.status_code, status.HTTP_200_OK, failed.data)
        batch = ReturnRefundBatch.objects.get(return_request=return_request)
        self.assertEqual(batch.portions.get(source="Wallet").status, "successful")
        self.assertEqual(batch.portions.get(source="Online").status, "failed")
        client.payment.refund.side_effect = lambda payment_id, options: {
            "id": "rfnd_mixed_retry", "payment_id": payment_id, "amount": options["amount"],
            "currency": "INR", "receipt": options["receipt"], "status": "processed",
        }
        retried = self.client.post(endpoint, payload, format="json")
        self.assertEqual(retried.status_code, status.HTTP_200_OK, retried.data)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "successful")
        self.assertEqual(WalletTransaction.objects.filter(order=order, purpose="return_refund").count(), 1)
        self.assertEqual(batch.portions.get(source="Wallet").amount, Decimal("40.00"))
        self.assertEqual(RefundAttempt.objects.filter(return_request=return_request).count(), 2)

    @skipUnlessDBFeature("has_select_for_update")
    @override_settings(RAZORPAY_KEY_ID="rzp_test_mixed", RAZORPAY_KEY_SECRET="test-only")
    @patch("payments.services.get_razorpay_client")
    def test_concurrent_duplicate_mixed_refunds_create_one_gateway_operation(self, get_client):
        order, _, _, online_payment, return_request = self.make_mixed_return()
        client = self.mock_mixed_gateway(get_client, online_payment)
        barrier = Barrier(2)
        reference = uuid4()
        admin_id, return_id = self.admin.pk, return_request.pk

        def issue():
            close_old_connections()
            try:
                admin = User.objects.get(pk=admin_id)
                barrier.wait(timeout=5)
                return start_return_refund(return_id=return_id, amount=Decimal("100.00"),
                                           operation_reference=reference, administrator=admin)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: issue(), range(2)))
        self.assertEqual(ReturnRefundBatch.objects.filter(return_request=return_request).count(), 1)
        self.assertEqual(RefundAttempt.objects.filter(return_request=return_request).count(), 1)
        self.assertLessEqual(client.payment.refund.call_count, 1)
        self.assertEqual(WalletTransaction.objects.filter(order=order, purpose="return_refund").count(), 1)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_exchange_approval_reserves_available_stock_once(self):
        _, _, _, first = self.make_return(return_type="exchange", replacement=self.replacement, quantity=3, total="300.00")
        _, _, _, second = self.make_return(return_type="exchange", replacement=self.replacement, quantity=3, total="300.00")
        self.replacement.stock = 4
        self.replacement.save(update_fields=["stock"])
        barrier = Barrier(2)

        def approve(return_id):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                transition_return(return_id, target="approved", administrator=self.admin)
                return "approved"
            except ValidationError:
                return "rejected"
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(approve, [first.pk, second.pk]))
        self.assertCountEqual(results, ["approved", "rejected"])
        self.replacement.refresh_from_db()
        self.assertEqual(self.replacement.stock, 4)
        self.assertEqual(get_reserved_quantity(self.replacement.pk), 3)
        self.assertEqual(StockMovement.objects.filter(variant=self.replacement, movement_type="reservation").count(), 1)


class ReturnRequestCalculationTests(APITransactionTestCase):
    def test_item_refund_uses_historical_unit_prices_and_allocated_tax_discount(self):
        customer = User.objects.create_user(email="refund-calc@example.test", full_name="Refund Calc", password="test")
        category = Category.objects.create(name="Refund Calculation")
        product = Product.objects.create(name="Historical Product", category=category, is_active=True)
        variant = ProductVariant.objects.create(product=product, colour="Gold", price="150.00", stock=4)
        order = Order.objects.create(user=customer, total_amount="200.00", coupon_discount="10.00", tax_amount="9.00", shipping_charge="5.00", final_amount="204.00", order_status="delivered", stock_deducted=True)
        OrderTracking.objects.create(order=order, status="delivered")
        one = OrderItem.objects.create(order=order, variant=variant, product_name=product.name, variant_details="Old Gold", quantity=1, unit_price="100.00", total_price="100.00")
        OrderItem.objects.create(order=order, variant=variant, product_name=product.name, variant_details="Old Gold", quantity=1, unit_price="100.00", total_price="100.00")
        payment = Payment.objects.create(order=order, payment_method="Online", payment_status="paid", amount="204.00", razorpay_order_id="order_calc", razorpay_payment_id="pay_calc", paid_at=timezone.now())
        record_test_capture(payment)
        result = request_order_refund(customer, order.pk, {
            "return_type": "refund", "reason": "Historical price calculation", "product_condition": "unused",
            "refund_method": "original_payment", "declaration_accepted": True,
            "items": [{"order_item_id": one.pk, "quantity": 1}], "images": [],
        })
        self.assertEqual(result.items.get().refund_amount, Decimal("99.50"))
        self.assertEqual(result.refund_amount, Decimal("99.50"))
