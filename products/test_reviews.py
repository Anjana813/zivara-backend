from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

from django.db import close_old_connections
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from accounts.models import User
from categories.models import Category
from orders.models import Order, OrderItem, ReturnItem, ReturnRequest
from payments.models import Payment
from .models import Product, ProductReview, ProductVariant


class ReviewFixtures:
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(email="review@example.test", full_name="Asha Test")
        self.other = User.objects.create_user(email="other-review@example.test", full_name="Other")
        self.admin = User.objects.create_user(email="review-admin@example.test", full_name="Admin", is_admin=True)
        category = Category.objects.create(name="Review category")
        self.product = Product.objects.create(name="Review ring", category=category, is_active=True)
        self.variant = ProductVariant.objects.create(product=self.product, colour="Gold", price="100.00", stock=10)
        self.order = Order.objects.create(user=self.user, order_status="delivered", total_amount="300.00", final_amount="300.00")
        self.order.refresh_from_db()
        self.item = OrderItem.objects.create(order=self.order, variant=self.variant, product_name=self.product.name,
                                             quantity=3, unit_price="100.00", total_price="300.00")
        self.payment = Payment.objects.create(order=self.order, payment_method="COD", payment_status="paid", amount="300.00",
            paid_at=timezone.now(), cash_collection_reference="review-cash", cash_collected_at=timezone.now(), cash_collected_by=self.admin)

    def submit(self, **changes):
        return self.client.post("/api/products/reviews/", {"order_item_id": self.item.pk, "rating": 5, "comment": "Lovely", **changes}, format="json")


class ProductReviewTests(ReviewFixtures, APITestCase):
    def test_customer_order_responses_include_per_item_review_actions(self):
        self.client.force_authenticate(self.user)
        urls = ["/api/orders/my-orders/", f"/api/orders/my-orders/{self.order.pk}/"]
        for url in urls:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, response.data)
            order = response.data["results"][0] if isinstance(response.data, dict) and "results" in response.data else response.data
            if isinstance(order, list):
                order = order[0]
            item = order["items"][0]
            self.assertEqual(item["product_id"], self.product.pk)
            self.assertEqual(item["review_action"]["order_item_id"], self.item.pk)
            self.assertTrue(item["review_action"]["eligible"])
        review = self.submit()
        self.assertEqual(review.status_code, 201)
        action = self.client.get(urls[1]).data["items"][0]["review_action"]
        self.assertFalse(action["eligible"])
        self.assertEqual(action["review"]["id"], review.data["id"])
        self.assertEqual(action["review"]["status"], "pending")

    def test_order_review_action_requires_verified_payment(self):
        self.payment.cash_collected_by = None
        self.payment.save(update_fields=["cash_collected_by"])
        self.client.force_authenticate(self.user)
        action = self.client.get(f"/api/orders/my-orders/{self.order.pk}/").data["items"][0]["review_action"]
        self.assertFalse(action["eligible"])
        self.assertIsNone(action["review"])
        self.assertIn("verified", action["reason"])
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(f"/api/orders/my-orders/{self.order.pk}/").status_code, 404)

    def test_unpurchased_and_blocked_customers_are_rejected(self):
        self.client.force_authenticate(self.other)
        self.assertEqual(self.submit().status_code, 404)
        self.user.is_blocked = True
        self.user.save(update_fields=["is_blocked"])
        self.client.force_authenticate(self.user)
        self.assertEqual(self.submit().status_code, 403)
        self.assertFalse(ProductReview.objects.exists())

    def test_rating_distribution_uses_only_approved_reviews(self):
        ProductReview.objects.create(user=self.user, product=self.product, order_item=self.item, rating=5, status="approved")
        other_order = Order.objects.create(user=self.other, order_status="delivered", total_amount="100", final_amount="100")
        other_item = OrderItem.objects.create(order=other_order, variant=self.variant, product_name=self.product.name,
                                              quantity=1, unit_price="100", total_price="100")
        ProductReview.objects.create(user=self.other, product=self.product, order_item=other_item, rating=1, status="approved")
        ProductReview.objects.create(user=self.admin, product=self.product, order_item=self.item, rating=4, status="pending")
        response = self.client.get(f"/api/products/shop/{self.product.pk}/")
        summary = response.data["product"]["rating_summary"]
        self.assertEqual(summary["review_count"], 2)
        self.assertEqual(summary["average_rating"], 3)
        self.assertEqual(summary["rating_distribution"], {"1": 1, "2": 0, "3": 0, "4": 0, "5": 1})

    def test_verified_delivered_ownership_and_permissions(self):
        self.assertIn(self.submit().status_code, (401, 403))
        for user in (self.other, self.admin):
            self.client.force_authenticate(user)
            self.assertIn(self.submit().status_code, (403, 404))
        self.client.force_authenticate(self.user)
        self.payment.cash_collected_by = None
        self.payment.save(update_fields=["cash_collected_by"])
        self.assertEqual(self.submit().status_code, 400)
        self.payment.cash_collected_by = self.admin
        self.payment.save(update_fields=["cash_collected_by"])
        for status in ("cancelled", "returned", "pending"):
            self.order.order_status = status
            self.order.save(update_fields=["order_status"])
            self.assertEqual(self.submit().status_code, 400)
        self.order.order_status = "delivered"
        self.order.save(update_fields=["order_status"])
        self.assertEqual(self.submit().status_code, 201)
        self.assertEqual(self.submit().status_code, 400)

    def test_validation_and_private_edit_delete(self):
        self.client.force_authenticate(self.user)
        for rating in (0, 6, 1.5, "bad"):
            self.assertEqual(self.submit(rating=rating).status_code, 400)
        self.assertEqual(self.submit(comment="x" * 1001).status_code, 400)
        response = self.submit(status="approved", user=self.other.pk, product=self.product.pk)
        self.assertEqual(response.data["status"], "pending")
        pk = response.data["id"]
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.patch(f"/api/products/reviews/{pk}/", {"rating": 1}, format="json").status_code, 404)
        self.assertEqual(self.client.delete(f"/api/products/reviews/{pk}/").status_code, 404)
        self.client.force_authenticate(self.user)
        ProductReview.objects.filter(pk=pk).update(status="approved")
        edited = self.client.patch(f"/api/products/reviews/{pk}/", {"comment": "Updated"}, format="json")
        self.assertEqual(edited.data["status"], "pending")
        self.assertEqual(self.client.delete(f"/api/products/reviews/{pk}/").status_code, 204)

    def test_partial_return_and_delivered_exchange(self):
        request = ReturnRequest.objects.create(order=self.order, reason="Return", status="inspected")
        row = ReturnItem.objects.create(return_request=request, order_item=self.item, quantity=2, refund_amount="0.00")
        self.client.force_authenticate(self.user)
        self.assertEqual(self.submit().status_code, 201)  # One unit retained.
        ProductReview.objects.all().delete()
        row.quantity = 3
        row.save(update_fields=["quantity"])
        self.assertEqual(self.submit().status_code, 400)
        request.return_type = "exchange"
        request.status = "replacement_delivered"
        request.save(update_fields=["return_type", "status"])
        row.replacement_variant = self.variant
        row.save(update_fields=["replacement_variant"])
        self.assertEqual(self.submit().status_code, 201)

    def test_moderation_public_summary_and_permissions(self):
        self.client.force_authenticate(self.user)
        pk = self.submit().data["id"]
        public_url = f"/api/products/shop/{self.product.pk}/reviews/"
        self.assertEqual(self.client.get(public_url).data["count"], 0)
        url = f"/api/adminpanel/reviews/{pk}/moderate/"
        review = ProductReview.objects.get(pk=pk)
        payload = {"status": "approved", "updated_at": review.updated_at.isoformat()}
        self.assertEqual(self.client.post(url, payload, format="json").status_code, 403)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.submit().status_code, 403)
        self.assertEqual(self.client.post(url, payload, format="json").status_code, 200)
        self.assertEqual(self.client.post(url, payload, format="json").status_code, 409)
        self.client.force_authenticate(None)
        result = self.client.get(public_url).data["results"][0]
        self.assertEqual(result["reviewer_name"], "Asha")
        self.assertNotIn("email", result)
        detail = self.client.get(f"/api/products/shop/{self.product.pk}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        summary = detail.data["product"]["rating_summary"]
        self.assertEqual(summary["average_rating"], 5)
        self.assertEqual(summary["rating_distribution"]["5"], 1)
        review.refresh_from_db()
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post(url, {"status": "rejected", "updated_at": review.updated_at.isoformat()}, format="json").status_code, 200)
        self.assertEqual(self.client.get(public_url).data["count"], 0)


class ConcurrentReviewTests(ReviewFixtures, TransactionTestCase):
    def test_concurrent_submissions_create_one_review(self):
        barrier = Barrier(2)
        user_id, item_id = self.user.pk, self.item.pk
        def submit(_):
            close_old_connections()
            try:
                user = User.objects.get(pk=user_id)
                client = APIClient()
                client.force_authenticate(user)
                barrier.wait(timeout=10)
                return client.post("/api/products/reviews/", {"order_item_id": item_id, "rating": 4}, format="json").status_code
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, range(2)))
        self.assertCountEqual(results, [201, 400])
        self.assertEqual(ProductReview.objects.count(), 1)
