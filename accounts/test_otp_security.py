from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock, patch
from types import SimpleNamespace

from django.contrib.auth.hashers import make_password
from django.conf import settings
from django.db import close_old_connections
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from .models import User, OTPVerification, EmailChangeRequest
from .otp_security import issuance_attempts, otp_verification_error, OTPThrottled

FAST = ["django.contrib.auth.hashers.MD5PasswordHasher"]


@override_settings(PASSWORD_HASHERS=FAST, OTP_EXHAUSTION_COOLDOWN_SECONDS=900)
class OTPPolicyTests(SimpleTestCase):
    def test_exhaustion_invalidates_and_requires_cooldown(self):
        record = SimpleNamespace(attempts=0, locked_until=None, is_verified=False,
            otp_hash=make_password("123456"), created_at=timezone.now(),
            expires_at=timezone.now() + timedelta(minutes=2), save=Mock())
        for _ in range(4):
            self.assertEqual(otp_verification_error(record, "999999").status_code, 400)
        self.assertIsInstance(otp_verification_error(record, "999999"), OTPThrottled)
        self.assertFalse(record.otp_hash)
        self.assertIsInstance(otp_verification_error(record, "123456"), OTPThrottled)
        with self.assertRaises(OTPThrottled):
            issuance_attempts(record)
        record.locked_until = timezone.now() - timedelta(seconds=1)
        self.assertEqual(issuance_attempts(record), 0)


@override_settings(PASSWORD_HASHERS=FAST, OTP_EXHAUSTION_COOLDOWN_SECONDS=900,
    AUTH_RATE_LIMITS={**settings.AUTH_RATE_LIMITS, "otp_resend": (100, 900), "forgot": (100, 900)})
class OTPAttemptTests(APITestCase):
    def user(self, active=False):
        return User.objects.create_user(email="otp@example.test", full_name="Customer",
                                        password="test-password", is_active=active)

    def challenge(self, user, purpose="registration", **kwargs):
        return OTPVerification.objects.create(user=user, purpose=purpose,
            otp_hash=make_password("123456"), expires_at=timezone.now() + timedelta(minutes=2), **kwargs)

    def verify(self, otp="123456", reset=False):
        return self.client.post(reverse("verify_reset_otp" if reset else "verify_otp"),
            {"email": "otp@example.test", "otp": otp}, format="json")

    def test_failed_attempts_persist_and_correct_code_is_rejected_after_five(self):
        user = self.user()
        challenge = self.challenge(user)
        for n in range(1, 6):
            self.assertEqual(self.verify("999999").status_code, 429 if n == 5 else 400)
            challenge.refresh_from_db()
            self.assertEqual(challenge.attempts, n)
        self.assertIsNotNone(challenge.locked_until)
        self.assertFalse(challenge.otp_hash)
        self.assertEqual(self.verify().status_code, 429)
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    def test_resend_carries_attempts_and_cooldown_expires(self):
        user = self.user()
        challenge = self.challenge(user)
        for _ in range(3):
            self.verify("999999")
        OTPVerification.objects.filter(pk=challenge.pk).update(created_at=timezone.now() - timedelta(minutes=2))
        with patch("accounts.views.send_customer_otp_email"):
            self.assertEqual(self.client.post(reverse("resend_otp"), {"email": user.email}, format="json").status_code, 200)
        challenge = OTPVerification.objects.get(user=user, purpose="registration")
        self.assertEqual(challenge.attempts, 3)
        for _ in range(2):
            self.verify("999999")
        OTPVerification.objects.filter(pk=challenge.pk).update(created_at=timezone.now() - timedelta(minutes=2))
        with patch("accounts.views.send_customer_otp_email"):
            self.assertEqual(self.client.post(reverse("resend_otp"), {"email": user.email}, format="json").status_code, 429)
            OTPVerification.objects.filter(pk=challenge.pk).update(locked_until=timezone.now() - timedelta(seconds=1))
            self.assertEqual(self.client.post(reverse("resend_otp"), {"email": user.email}, format="json").status_code, 200)
        self.assertEqual(OTPVerification.objects.get(user=user, purpose="registration").attempts, 0)

    def test_expiry_success_reuse_and_purpose_isolation(self):
        user = self.user()
        registration = self.challenge(user)
        other = self.challenge(user, "password_reset", attempts=4)
        OTPVerification.objects.filter(pk=registration.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.verify().status_code, 400)
        OTPVerification.objects.filter(pk=registration.pk).update(expires_at=timezone.now() + timedelta(minutes=1))
        self.assertEqual(self.verify().status_code, 200)
        self.assertEqual(self.verify().status_code, 400)
        other.refresh_from_db()
        self.assertEqual(other.attempts, 4)

    def test_password_reset_attempts_and_token(self):
        user = self.user(active=True)
        challenge = self.challenge(user, "password_reset")
        self.assertEqual(self.verify("999999", reset=True).status_code, 400)
        challenge.refresh_from_db()
        self.assertEqual(challenge.attempts, 1)
        response = self.verify(reset=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("reset_token", response.data)
        self.assertEqual(self.verify(reset=True).status_code, 400)

    def test_password_recovery_errors_do_not_disclose_account_or_token_state(self):
        self.user(active=True)
        unknown_email = "unknown@example.test"

        unknown_otp = self.client.post(
            reverse("verify_reset_otp"),
            {"email": unknown_email, "otp": "123456"},
            format="json",
        )
        known_without_challenge = self.client.post(
            reverse("verify_reset_otp"),
            {"email": "otp@example.test", "otp": "123456"},
            format="json",
        )
        self.assertEqual(unknown_otp.status_code, known_without_challenge.status_code)
        self.assertEqual(unknown_otp.data, known_without_challenge.data)

        reset_payload = {
            "reset_token": "not-a-valid-reset-token",
            "new_password": "A Strong New Password 2026!",
            "confirm_password": "A Strong New Password 2026!",
        }
        unknown_reset = self.client.post(
            reverse("reset_password"),
            {**reset_payload, "email": unknown_email},
            format="json",
        )
        known_without_token = self.client.post(
            reverse("reset_password"),
            {**reset_payload, "email": "otp@example.test"},
            format="json",
        )
        self.assertEqual(unknown_reset.status_code, known_without_token.status_code)
        self.assertEqual(unknown_reset.data, known_without_token.data)

    def test_registration_duplicate_email_uses_the_generic_success_contract(self):
        from unittest.mock import patch

        registration = {
            "full_name": "Registration Customer",
            "email": "new-registration@example.test",
            "phone": "9876543210",
            "password": "ZivaraSecurePassword2026!",
            "confirm_password": "ZivaraSecurePassword2026!",
        }
        with patch("accounts.views.send_customer_otp_email"):
            first = self.client.post(reverse("register"), registration, format="json")
            duplicate = self.client.post(reverse("register"), registration, format="json")

        self.assertEqual(first.status_code, 201)
        self.assertEqual(duplicate.status_code, first.status_code)
        self.assertEqual(duplicate.data.keys(), first.data.keys())
        self.assertEqual(duplicate.data["message"], first.data["message"])
        self.assertNotIn("user_id", duplicate.data)
        self.assertEqual(User.objects.filter(email__iexact=registration["email"]).count(), 1)

    def test_registration_resend_does_not_disclose_account_eligibility(self):
        self.user(active=True)
        unknown = self.client.post(
            reverse("resend_otp"), {"email": "unknown@example.test"}, format="json"
        )
        active = self.client.post(
            reverse("resend_otp"), {"email": "otp@example.test"}, format="json"
        )
        self.assertEqual(unknown.status_code, active.status_code)
        self.assertEqual(unknown.status_code, 200)
        self.assertEqual(unknown.data["message"], active.data["message"])

    def test_reset_resend_cannot_clear_exhaustion(self):
        user = self.user(active=True)
        challenge = self.challenge(user, "password_reset")
        for _ in range(5):
            self.verify("999999", reset=True)
        OTPVerification.objects.filter(pk=challenge.pk).update(created_at=timezone.now() - timedelta(minutes=2))
        with patch("accounts.views.send_customer_otp_email"):
            response = self.client.post(reverse("forgot_password"), {"email": user.email}, format="json")
            self.assertEqual(response.status_code, 200)
        self.assertEqual(self.verify(reset=True).status_code, 429)
        challenge.refresh_from_db()
        self.assertEqual(challenge.attempts, 5)

    def test_email_change_exhaustion_survives_new_destination(self):
        user = self.user(active=True)
        self.client.force_authenticate(user)
        EmailChangeRequest.objects.create(user=user, new_email="new@example.test",
            otp_hash=make_password("123456"), expires_at=timezone.now() + timedelta(minutes=2))
        for n in range(5):
            response = self.client.post(reverse("verify_change_email_otp"), {"otp": "999999"}, format="json")
            self.assertEqual(response.status_code, 429 if n == 4 else 400)
        response = self.client.post(reverse("change_email"),
            {"new_email": "other@example.test", "current_password": "test-password"}, format="json")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.client.post(reverse("verify_change_email_otp"), {"otp": "123456"}, format="json").status_code, 429)
        user.refresh_from_db()
        self.assertEqual(user.email, "otp@example.test")

    def test_successful_activation_rolls_back_if_referral_finalization_fails(self):
        user = self.user()
        challenge = self.challenge(user)
        with patch("accounts.serializers.finalize_staged_referral", side_effect=RuntimeError("failure")):
            with self.assertRaises(RuntimeError):
                self.verify()
        user.refresh_from_db()
        challenge.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertFalse(challenge.is_verified)
        self.assertTrue(challenge.otp_hash)


@override_settings(PASSWORD_HASHERS=FAST)
class ConcurrentOTPTests(APITransactionTestCase):
    def test_parallel_guesses_cannot_exceed_limit(self):
        user = User.objects.create_user(email="race@example.test", full_name="Race", is_active=False)
        challenge = OTPVerification.objects.create(user=user, purpose="registration",
            otp_hash=make_password("123456"), expires_at=timezone.now() + timedelta(minutes=2))
        barrier = Barrier(6)

        def guess(_):
            close_old_connections()
            try:
                barrier.wait(timeout=15)
                return APIClient().post(reverse("verify_otp"),
                    {"email": user.email, "otp": "999999"}, format="json").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=6) as pool:
            codes = list(pool.map(guess, range(6)))
        self.assertEqual(codes.count(400), 4)
        self.assertEqual(codes.count(429), 2)
        challenge.refresh_from_db()
        self.assertEqual(challenge.attempts, 5)
