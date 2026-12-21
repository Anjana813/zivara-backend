from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import User
from wallet.models import WalletTransaction

from .models import ReferralCode, ReferralReward, ReferralSettings


class CustomerReferralApiTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="ref-api@example.test", full_name="Referrer")
        self.summary = reverse("customer-referral-summary")
        self.history = reverse("customer-referral-history")

    def test_authentication_and_admin_exclusion(self):
        for url in (self.summary, self.history):
            self.assertIn(self.client.get(url).status_code, (401, 403))
        for flag in ("is_admin", "is_staff", "is_superuser", "is_blocked"):
            with self.subTest(flag=flag):
                user = User.objects.create_user(email=f"{flag}@example.test", full_name="Excluded", **{flag: True})
                self.client.force_authenticate(user)
                for url in (self.summary, self.history):
                    self.assertEqual(self.client.get(url).status_code, 403)
                self.assertFalse(ReferralCode.objects.filter(user=user).exists())

    def test_code_is_stable_and_share_link_contains_code(self):
        self.client.force_authenticate(self.user)
        first = self.client.get(self.summary).data
        second = self.client.get(self.summary).data
        self.assertEqual(first["code"], second["code"])
        self.assertEqual(ReferralCode.objects.filter(user=self.user).count(), 1)
        link = urlsplit(first["share_path"])
        self.assertEqual(link.path, "/register")
        self.assertEqual(parse_qs(link.query)["ref"], [first["code"]])
        self.assertFalse(WalletTransaction.objects.exists())

    def test_statistics_and_history_are_scoped_and_private(self):
        code = ReferralCode.objects.create(user=self.user, code="ZIV-API12345")
        other = User.objects.create_user(email="other@example.test", full_name="Other")
        other_code = ReferralCode.objects.create(user=other, code="ZIV-OTHER123")
        for n in range(12):
            referred = User.objects.create_user(email=f"private{n}@example.test", full_name=f"Private {n}", phone="9876543210")
            credited = n == 0
            ReferralReward.objects.create(referrer=self.user, referral_code=code, referred_user=referred,
                reward_amount=Decimal("100.00"), minimum_order_amount=Decimal("1500.00"),
                status="credited" if credited else "pending", is_credited=credited,
                credited_at=timezone.now() if credited else None)
        stranger = User.objects.create_user(email="stranger@example.test", full_name="Stranger")
        ReferralReward.objects.create(referrer=other, referral_code=other_code, referred_user=stranger,
                                      reward_amount="999.00", minimum_order_amount="1500.00")
        self.client.force_authenticate(self.user)
        stats = self.client.get(self.summary).data["statistics"]
        self.assertEqual((stats["total"], stats["pending"], stats["successful"]), (12, 11, 1))
        self.assertEqual(Decimal(stats["total_earned"]), Decimal("100.00"))
        response = self.client.get(self.history, {"page": 2})
        self.assertEqual(response.data["count"], 12)
        self.assertEqual(len(response.data["results"]), 2)
        for row in response.data["results"]:
            self.assertEqual(set(row), {"id", "status", "reward_amount", "created_at", "credited_at"})
        self.assertNotIn("@example.test", str(response.data))
        self.assertNotIn("9876543210", str(response.data))

    def test_disabled_program_does_not_generate_code(self):
        policy = ReferralSettings.get_solo()
        policy.is_enabled = False
        policy.save(update_fields=["is_enabled"])
        self.client.force_authenticate(self.user)
        response = self.client.get(self.summary)
        self.assertFalse(response.data["is_enabled"])
        self.assertIsNone(response.data["code"])
        self.assertIsNone(response.data["share_path"])
        self.assertFalse(ReferralCode.objects.filter(user=self.user).exists())
