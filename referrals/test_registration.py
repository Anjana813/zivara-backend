from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import OTPVerification, User
from wallet.models import Wallet, WalletTransaction
from wallet.services import credit_wallet

from .models import PendingReferral, ReferralCode, ReferralReward, ReferralSettings


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ReferralRegistrationTests(APITestCase):
    def setUp(self):
        self.policy = ReferralSettings.get_solo()
        self.referrer = User.objects.create_user(
            email="referrer@example.test", full_name="Referrer", password="Strong!Passphrase9842"
        )
        self.code = ReferralCode.objects.create(user=self.referrer, code="ZIV-AB12CD34")
        self.payload = {
            "full_name": "New Customer",
            "email": "new@example.test",
            "phone": "9876543210",
            "password": "Strong!Passphrase9842",
            "confirm_password": "Strong!Passphrase9842",
        }
        self.send_patch = patch("accounts.views.send_customer_otp_email")
        self.send_otp = self.send_patch.start()
        self.addCleanup(self.send_patch.stop)

    def register(self, **changes):
        return self.client.post(reverse("register"), {**self.payload, **changes}, format="json")

    def verify(self, otp=None):
        if otp is None:
            otp = self.send_otp.call_args.kwargs["otp"]
        return self.client.post(reverse("verify_otp"), {"email": self.payload["email"], "otp": otp}, format="json")

    def test_registration_without_referral(self):
        self.assertEqual(self.register().status_code, status.HTTP_201_CREATED)
        self.assertFalse(PendingReferral.objects.exists())
        self.assertEqual(self.verify().status_code, status.HTTP_200_OK)
        self.assertFalse(ReferralReward.objects.exists())

    def test_valid_code_is_staged_and_finalized_with_original_policy_without_credit(self):
        credit_wallet(self.referrer, "25.00", purpose="legacy", operation_reference="test:existing-balance")
        response = self.register(referral_code="  ziv-ab12cd34  ")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertNotIn(self.referrer.email, str(response.data))
        customer = User.objects.get(email=self.payload["email"])
        pending = PendingReferral.objects.get(referred_user=customer)
        self.assertEqual(pending.status, PendingReferral.Status.PENDING)
        self.assertFalse(ReferralReward.objects.filter(referred_user=customer).exists())

        self.policy.reward_amount = Decimal("700.00")
        self.policy.minimum_order_amount = Decimal("2999.00")
        self.policy.save()
        self.assertEqual(self.verify().status_code, status.HTTP_200_OK)
        reward = ReferralReward.objects.get(referred_user=customer)
        self.assertEqual(reward.referrer, self.referrer)
        self.assertEqual(reward.status, ReferralReward.Status.PENDING)
        self.assertEqual(reward.reward_amount, Decimal("100.00"))
        self.assertEqual(reward.minimum_order_amount, Decimal("1500.00"))
        self.assertFalse(reward.is_credited)
        self.assertEqual(Wallet.objects.get(user=self.referrer).balance, Decimal("25.00"))
        self.assertEqual(WalletTransaction.objects.count(), 1)
        self.assertFalse(Wallet.objects.filter(user=customer).exists())

    def test_invalid_code_rejected_at_field_without_creating_account(self):
        response = self.register(referral_code="ZIV-INVALID")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("referral_code", response.data)
        self.assertFalse(User.objects.filter(email=self.payload["email"]).exists())

    def test_disabled_program_rejects_code_but_allows_normal_registration(self):
        self.policy.is_enabled = False
        self.policy.save()
        response = self.register(referral_code=self.code.code)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("referral_code", response.data)
        self.assertEqual(self.register().status_code, status.HTTP_201_CREATED)

    def test_self_referral_is_rejected(self):
        response = self.register(email=self.referrer.email, referral_code=self.code.code)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("referral_code", response.data)
        self.assertFalse(PendingReferral.objects.exists())

    def test_admin_blocked_and_inactive_referrers_are_rejected(self):
        for index, flags in enumerate((
            {"is_staff": True}, {"is_superuser": True}, {"is_admin": True},
            {"is_blocked": True}, {"is_active": False},
        )):
            with self.subTest(flags=flags):
                user = User.objects.create_user(
                    email=f"excluded{index}@example.test", full_name="Excluded", **flags
                )
                code = ReferralCode.objects.create(user=user, code=f"ZIV-EXCL{index:04d}")
                response = self.register(referral_code=code.code)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("referral_code", response.data)
        self.assertFalse(User.objects.filter(email=self.payload["email"]).exists())

    def test_wrong_and_expired_otp_leave_referral_unfinalized(self):
        self.register(referral_code=self.code.code)
        correct = self.send_otp.call_args.kwargs["otp"]
        wrong = "000000" if correct != "000000" else "111111"
        self.assertEqual(self.verify(wrong).status_code, status.HTTP_400_BAD_REQUEST)
        OTPVerification.objects.filter(purpose="registration", user__email=self.payload["email"]).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertEqual(self.verify(correct).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(ReferralReward.objects.exists())
        self.assertEqual(PendingReferral.objects.get().status, PendingReferral.Status.PENDING)
        self.assertFalse(User.objects.get(email=self.payload["email"]).is_active)

    def test_resend_preserves_staged_referral_and_repeat_verification_is_safe(self):
        self.register(referral_code=self.code.code)
        pending = PendingReferral.objects.get()
        OTPVerification.objects.filter(user__email=self.payload["email"], purpose="registration").update(
            created_at=timezone.now() - timedelta(seconds=61)
        )
        response = self.client.post(reverse("resend_otp"), {"email": self.payload["email"]}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(PendingReferral.objects.get().pk, pending.pk)
        self.assertEqual(self.verify().status_code, status.HTTP_200_OK)
        self.assertEqual(self.verify().status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(ReferralReward.objects.count(), 1)

    def test_disabled_program_at_verification_does_not_block_activation_or_create_reward(self):
        self.register(referral_code=self.code.code)
        self.policy.is_enabled = False
        self.policy.save()
        self.assertEqual(self.verify().status_code, status.HTTP_200_OK)
        self.assertTrue(User.objects.get(email=self.payload["email"]).is_active)
        self.assertEqual(PendingReferral.objects.get().status, PendingReferral.Status.INELIGIBLE)
        self.assertFalse(ReferralReward.objects.exists())

    def test_referrer_blocked_before_verification_is_not_rewarded(self):
        self.register(referral_code=self.code.code)
        self.referrer.is_blocked = True
        self.referrer.save(update_fields=["is_blocked"])
        self.assertEqual(self.verify().status_code, status.HTTP_200_OK)
        self.assertEqual(PendingReferral.objects.get().status, PendingReferral.Status.INELIGIBLE)
        self.assertFalse(ReferralReward.objects.exists())

    def test_repeated_registration_cannot_replace_referral(self):
        self.register(referral_code=self.code.code)
        response = self.register(referral_code="ZIV-OTHER123")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(PendingReferral.objects.get().referral_code, self.code)

    @patch("accounts.serializers.verify_google_id_token")
    def test_new_verified_google_customer_can_use_referral(self, verify_google):
        verify_google.return_value = {"email": "google@example.test", "full_name": "Google User", "sub": "sub"}
        response = self.client.post(reverse("google_auth"), {"id_token": "token", "referral_code": "ziv-ab12cd34"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["is_new_user"])
        customer = User.objects.get(email="google@example.test")
        reward = ReferralReward.objects.get(referred_user=customer)
        self.assertEqual(reward.status, ReferralReward.Status.PENDING)
        self.assertFalse(WalletTransaction.objects.exists())

    @patch("accounts.serializers.verify_google_id_token")
    def test_existing_google_customer_cannot_attach_referral(self, verify_google):
        User.objects.create_user(email="google@example.test", full_name="Existing Google", google_subject="sub")
        verify_google.return_value = {"email": "google@example.test", "full_name": "Google User", "sub": "sub"}
        response = self.client.post(reverse("google_auth"), {"id_token": "token", "referral_code": self.code.code}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["is_new_user"])
        self.assertFalse(PendingReferral.objects.exists())
        self.assertFalse(ReferralReward.objects.exists())

    @patch("accounts.serializers.verify_google_id_token")
    def test_google_activation_of_existing_pending_account_does_not_finalize_otp_referral(self, verify_google):
        self.register(referral_code=self.code.code)
        verify_google.return_value = {
            "email": self.payload["email"], "full_name": "New Customer", "sub": "sub"
        }
        response = self.client.post(reverse("google_auth"), {"id_token": "token"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        verify_google.return_value["email_authoritative"] = True
        response = self.client.post(reverse("google_recover"), {"id_token": "token", "confirm_recovery": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(PendingReferral.objects.get().status, PendingReferral.Status.INELIGIBLE)
        self.assertFalse(ReferralReward.objects.exists())

    @patch("accounts.serializers.verify_google_id_token")
    def test_invalid_google_referral_rolls_back_new_account(self, verify_google):
        verify_google.return_value = {"email": "google@example.test", "full_name": "Google User", "sub": "sub"}
        response = self.client.post(reverse("google_auth"), {"id_token": "token", "referral_code": "ZIV-INVALID"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("referral_code", response.data)
        self.assertFalse(User.objects.filter(email="google@example.test").exists())
