from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import User
from wallet.models import WalletTransaction

from .models import ReferralReconciliation, ReferralReward, ReferralSettings
from .test_eligibility import ReferralPurchaseFixtures


class ReferralAdminTests(ReferralPurchaseFixtures, APITestCase):
    base = "/api/adminpanel/referrals/"

    def authenticate_admin(self):
        self.client.force_authenticate(self.admin)

    def test_all_endpoints_require_admin(self):
        case = ReferralReconciliation.objects.create(reward=self.reward, reason="Late return")
        paths = [self.base, self.base + "statistics/", self.base + "settings/",
                 f"{self.base}{self.reward.pk}/", self.base + "reconciliations/"]
        for path in paths:
            self.assertIn(self.client.get(path).status_code, (401, 403))
        self.client.force_authenticate(self.customer)
        for path in paths:
            self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(self.client.patch(self.base + "settings/", {"is_enabled": False}, format="json").status_code, 403)
        self.assertEqual(self.client.post(f"{self.base}reconciliations/{case.pk}/resolve/", {"resolution_note": "No"}, format="json").status_code, 403)

    def test_statistics_filters_pagination_and_snapshots(self):
        for n in range(21):
            customer = User.objects.create_user(email=f"extra{n}@example.test", full_name=f"Extra {n}")
            credited = n == 0
            ReferralReward.objects.create(referrer=self.referrer, referred_user=customer, referral_code=self.code,
                reward_amount="100.00", minimum_order_amount="1500.00", status="credited" if credited else "ineligible",
                is_credited=credited)
        self.authenticate_admin()
        stats = self.client.get(self.base + "statistics/").data
        self.assertEqual((stats["total"], stats["pending"], stats["credited"], stats["ineligible"]), (22, 1, 1, 20))
        self.assertEqual(Decimal(stats["credited_amount"]), Decimal("100"))
        self.assertEqual(Decimal(stats["pending_amount"]), Decimal("100"))
        page = self.client.get(self.base, {"page": 2, "sort": "oldest"})
        self.assertEqual(len(page.data["results"]), 2)
        filtered = self.client.get(self.base, {"search": "Extra 0", "status": "credited"})
        self.assertEqual(filtered.data["count"], 1)
        self.assertEqual(self.client.get(self.base, {"date_from": "2999-01-01"}).data["count"], 0)
        self.assertEqual(self.client.get(self.base, {"date_from": "invalid"}).status_code, 400)

    def test_policy_validation_and_snapshot_preservation(self):
        self.authenticate_admin()
        url = self.base + "settings/"
        for amount in ("0", "-1", "NaN", "1.234"):
            self.assertEqual(self.client.patch(url, {"reward_amount": amount}, format="json").status_code, 400)
        response = self.client.patch(url, {"reward_amount": "120.00", "minimum_order_amount": "1600.00",
                                           "is_enabled": False}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["return_window_days"], 7)
        self.reward.refresh_from_db()
        self.assertEqual((self.reward.reward_amount, self.reward.minimum_order_amount), (Decimal("100"), Decimal("1500")))
        self.assertFalse(ReferralSettings.get_solo().is_enabled)
        self.assertFalse(WalletTransaction.objects.filter(purpose="referral_reward").exists())

    def test_detail_and_resolution_do_not_credit_wallet(self):
        order, _ = self.make_order()
        self.reward.qualifying_order = order
        self.reward.save(update_fields=["qualifying_order"])
        case = ReferralReconciliation.objects.create(reward=self.reward, reason="Late return")
        self.authenticate_admin()
        before = WalletTransaction.objects.count()
        detail = self.client.get(f"{self.base}{self.reward.pk}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["candidate_order_number"], order.order_number)
        self.assertIsNotNone(detail.data["return_deadline"])
        self.assertEqual(detail.data["reconciliation"]["id"], case.pk)
        self.assertEqual(self.client.get(self.base + "reconciliations/").data["count"], 1)
        url = f"{self.base}reconciliations/{case.pk}/resolve/"
        self.assertEqual(self.client.post(url, {"resolution_note": " "}, format="json").status_code, 400)
        self.assertEqual(self.client.post(url, {"resolution_note": "Reviewed; no adjustment."}, format="json").status_code, 200)
        self.assertEqual(self.client.post(url, {"resolution_note": "Overwrite"}, format="json").status_code, 409)
        case.refresh_from_db()
        self.assertEqual(case.reviewed_by_id, self.admin.pk)
        self.assertIsNotNone(case.resolved_at)
        self.assertEqual(WalletTransaction.objects.count(), before)
