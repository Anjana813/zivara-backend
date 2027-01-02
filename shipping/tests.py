from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Event
from unittest.mock import patch

from django.db import connections
from django.test import override_settings
from django.core.management import call_command
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITransactionTestCase

from accounts.models import User
from orders.models import Order, ReturnRequest
from shipping.models import Shipment, ShipmentTracking
from shipping.services import sync_shipment_tracking


@override_settings(
    SHIPPING_PROVIDER="shippo",
    SHIPPING_MODE="test",
    SHIPPO_API_KEY="shippo_test_unit_test_key",
)
class AdminShippingTests(APITransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.admin = User.objects.create_user(
            email="shipping-admin@example.test", full_name="Shipping Admin",
            password="test", is_admin=True,
        )
        self.customer = User.objects.create_user(
            email="shipping-customer@example.test", full_name="Shipping Customer",
            password="test",
        )
        self.other_customer = User.objects.create_user(
            email="shipping-other@example.test", full_name="Other Customer",
            password="test",
        )
        self.order = self.make_order(self.customer, "confirmed")

    def make_order(self, user, order_status):
        return Order.objects.create(
            user=user,
            total_amount="100.00",
            coupon_discount="0.00",
            shipping_charge="0.00",
            tax_amount="0.00",
            final_amount="100.00",
            order_status=order_status,
            stock_deducted=True,
        )

    def make_shipment(self, order=None, *, shipment_type="forward", return_request=None):
        return Shipment.objects.create(
            order=order or self.order,
            return_request=return_request,
            shipment_type=shipment_type,
            provider="shippo",
            carrier_name="shippo",
            is_test=True,
            tracking_number="SHIPPO_TRANSIT",
        )

    def test_admin_listing_search_filters_pagination_and_permissions(self):
        first = self.make_shipment()
        other_order = self.make_order(self.customer, "confirmed")
        second = self.make_shipment(order=other_order)

        self.client.force_authenticate(self.admin)
        response = self.client.get("/api/shipping/admin/shipments/", {
            "search": first.tracking_number, "shipment_type": "forward", "page_size": 1,
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertIsNotNone(response.data["next"])
        page_two = self.client.get("/api/shipping/admin/shipments/", {
            "page": 2, "page_size": 1,
        })
        self.assertEqual(page_two.status_code, status.HTTP_200_OK)
        self.assertEqual(len(page_two.data["results"]), 1)
        self.assertNotEqual(response.data["results"][0]["id"], page_two.data["results"][0]["id"])

        self.client.force_authenticate(self.customer)
        self.assertEqual(
            self.client.get("/api/shipping/admin/shipments/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.post("/api/shipping/admin/shipments/", {
                "order_id": self.order.pk, "shipment_type": "forward",
                "tracking_number": "SHIPPO_TRANSIT",
            }, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_test_shipment_creation_validates_relationship_and_is_idempotent(self):
        self.client.force_authenticate(self.admin)
        endpoint = "/api/shipping/admin/shipments/"
        payload = {
            "order_id": self.order.pk,
            "shipment_type": "forward",
            "tracking_number": "SHIPPO_TRANSIT",
        }
        created = self.client.post(endpoint, payload, format="json")
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
        shipment_id = created.data["id"]
        self.assertTrue(created.data["is_test"])
        self.assertEqual(created.data["provider"], "shippo")
        self.assertEqual(created.data["status"], "pending")
        self.assertEqual(Shipment.objects.count(), 1)

        repeated = self.client.post(endpoint, payload, format="json")
        self.assertEqual(repeated.status_code, status.HTTP_200_OK)
        self.assertTrue(repeated.data["already_exists"])
        self.assertEqual(repeated.data["id"], shipment_id)
        self.assertEqual(Shipment.objects.count(), 1)

        bad_scenario = self.client.post(endpoint, {
            **payload, "tracking_number": "REAL_TRACKING_NUMBER",
        }, format="json")
        self.assertEqual(bad_scenario.status_code, status.HTTP_400_BAD_REQUEST)

        pending_order = self.make_order(self.customer, "pending")
        invalid_order = self.client.post(endpoint, {
            **payload, "order_id": pending_order.pk,
        }, format="json")
        self.assertEqual(invalid_order.status_code, status.HTTP_400_BAD_REQUEST)

    def test_return_and_replacement_links_are_validated(self):
        other_order = self.make_order(self.other_customer, "delivered")
        foreign_return = ReturnRequest.objects.create(
            order=other_order, reason="Return", return_type="refund",
            status="approved",
        )
        exchange = ReturnRequest.objects.create(
            order=self.order, reason="Exchange", return_type="exchange",
            status="replacement_preparing",
        )
        self.client.force_authenticate(self.admin)
        endpoint = "/api/shipping/admin/shipments/"

        mismatch = self.client.post(endpoint, {
            "order_id": self.order.pk,
            "return_request_id": foreign_return.pk,
            "shipment_type": "reverse",
            "tracking_number": "SHIPPO_TRANSIT",
        }, format="json")
        self.assertEqual(mismatch.status_code, status.HTTP_400_BAD_REQUEST)

        invalid_exchange = self.client.post(endpoint, {
            "order_id": self.order.pk,
            "return_request_id": exchange.pk,
            "shipment_type": "reverse",
            "tracking_number": "SHIPPO_TRANSIT",
        }, format="json")
        self.assertEqual(invalid_exchange.status_code, status.HTTP_400_BAD_REQUEST)

        replacement = self.client.post(endpoint, {
            "order_id": self.order.pk,
            "return_request_id": exchange.pk,
            "shipment_type": "exchange",
            "tracking_number": "SHIPPO_DELIVERED",
        }, format="json")
        self.assertEqual(replacement.status_code, status.HTTP_201_CREATED, replacement.data)
        self.assertEqual(replacement.data["shipment_type"], "exchange")

    def test_sync_saves_deduplicated_events_and_does_not_mutate_order_or_return(self):
        return_request = ReturnRequest.objects.create(
            order=self.order,
            reason="Return for test",
            return_type="refund",
            status="approved",
        )
        shipment = self.make_shipment(
            shipment_type="reverse", return_request=return_request
        )
        provider_response = {
            "tracking_status": {
                "status": "TRANSIT",
                "status_details": "In transit",
                "status_date": "2026-12-12T10:00:00Z",
                "location": {"city": "Test City", "country": "US"},
            },
            "tracking_history": [{
                "status": "TRANSIT",
                "status_details": "In transit",
                "status_date": "2026-12-12T10:00:00Z",
                "location": {"city": "Test City", "country": "US"},
            }],
        }
        self.client.force_authenticate(self.admin)
        with patch("shipping.services.ShippoService.get_test_tracking", return_value=provider_response) as provider:
            first = self.client.post(f"/api/shipping/admin/shipments/{shipment.pk}/sync/")
            self.assertEqual(first.status_code, status.HTTP_200_OK, first.data)
            self.assertEqual(first.data["sync_result"], "synced")
            again = self.client.post(f"/api/shipping/admin/shipments/{shipment.pk}/sync/")
            self.assertEqual(again.status_code, status.HTTP_200_OK)
            self.assertEqual(again.data["sync_result"], "skipped")
            provider.assert_called_once_with("SHIPPO_TRANSIT")

        shipment.refresh_from_db()
        self.order.refresh_from_db()
        return_request.refresh_from_db()
        self.assertEqual(shipment.status, "in_transit")
        self.assertIsNotNone(shipment.last_synced_at)
        self.assertIsNone(shipment.sync_lock_until)
        self.assertEqual(ShipmentTracking.objects.filter(shipment=shipment).count(), 1)
        self.assertEqual(self.order.order_status, "confirmed")
        self.assertEqual(return_request.status, "approved")

    def test_sync_failure_clears_lease_and_leaves_status_and_history_unchanged(self):
        shipment = self.make_shipment()
        self.client.force_authenticate(self.admin)
        with patch("shipping.services.ShippoService.get_test_tracking", side_effect=RuntimeError("provider timeout")):
            response = self.client.post(f"/api/shipping/admin/shipments/{shipment.pk}/sync/")
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "pending")
        self.assertIsNone(shipment.last_synced_at)
        self.assertIsNone(shipment.sync_lock_until)
        self.assertFalse(shipment.tracking_history.exists())

    def test_concurrent_sync_uses_one_provider_request(self):
        shipment = self.make_shipment()
        started = Event()
        release = Event()
        worker_connection_closed = []
        provider_response = {
            "tracking_status": {"status": "TRANSIT", "status_date": "2026-12-12T10:00:00Z"},
            "tracking_history": [],
        }

        def delayed_response(_tracking_number):
            started.set()
            release.wait(timeout=5)
            return provider_response

        def sync_in_worker():
            try:
                return sync_shipment_tracking(shipment.pk)
            finally:
                # Django connections are thread-local. The main test runner
                # cannot close a connection retained by this executor worker.
                connections.close_all()
                worker_connection_closed.append(
                    connections["default"].connection is None
                )

        with patch("shipping.services.ShippoService.get_test_tracking", side_effect=delayed_response) as provider:
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(sync_in_worker)
                self.assertTrue(started.wait(timeout=5))
                second = sync_shipment_tracking(shipment.pk)
                self.assertFalse(second["synced"])
                self.assertEqual(second["skip_reason"], "sync_in_progress")
                release.set()
                self.assertTrue(first.result(timeout=5)["synced"])
            self.assertEqual(worker_connection_closed, [True])
            provider.assert_called_once_with("SHIPPO_TRANSIT")

    def test_customer_can_only_read_shipments_for_their_own_order(self):
        self.make_shipment()
        other_order = self.make_order(self.other_customer, "confirmed")
        other_shipment = self.make_shipment(order=other_order)

        self.client.force_authenticate(self.customer)
        own = self.client.get(f"/api/shipping/my-orders/{self.order.pk}/")
        self.assertEqual(own.status_code, status.HTTP_200_OK)
        self.assertIn("last_synced_at", own.data["shipments"][0])
        hidden = self.client.get(f"/api/shipping/my-orders/{other_order.pk}/")
        self.assertEqual(hidden.status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(self.other_customer)
        self.assertEqual(
            self.client.get(f"/api/shipping/my-orders/{self.order.pk}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_management_command_reports_synced_and_skipped_without_real_provider_calls(self):
        first = self.make_shipment()
        second_order = self.make_order(self.customer, "confirmed")
        second = self.make_shipment(order=second_order)
        recent_order = self.make_order(self.customer, "confirmed")
        recent = self.make_shipment(order=recent_order)
        recent.last_synced_at = timezone.now()
        recent.save(update_fields=["last_synced_at"])
        output = StringIO()

        with patch(
            "shipping.management.commands.sync_test_shipments.sync_shipment_tracking",
            side_effect=[
                {"shipment": first, "synced": True, "skip_reason": None},
                {"shipment": second, "synced": False, "skip_reason": "sync_in_progress"},
            ],
        ) as sync:
            call_command("sync_test_shipments", stdout=output, stderr=StringIO())

        self.assertEqual(sync.call_count, 2)
        self.assertIn("synced=1, skipped=1, failed=0", output.getvalue())
