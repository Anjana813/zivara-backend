import re
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from .models import OTPVerification, User


FAST_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
RATE_LIMITS = {**settings.AUTH_RATE_LIMITS, "admin_forgot": (100, 900), "admin_reset_verify": (100, 900), "admin_reset": (100, 900)}


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", PASSWORD_HASHERS=FAST_HASHERS, AUTH_RATE_LIMITS=RATE_LIMITS)
class AdminPasswordResetFlowTests(APITestCase):
    def setUp(self):
        self.email = "admin-reset@example.test"
        self.user = User.objects.create_user(self.email, "ZIVARA Admin", "OldPassword123!", is_admin=True, is_staff=True, is_active=True)

    def request_otp(self, endpoint="forgot-password"):
        return self.client.post(f"/api/accounts/admin/{endpoint}/", {"email": self.email}, format="json")

    def latest_email_otp(self):
        return re.search(r"OTP is: (\d{6})", mail.outbox[-1].body).group(1)

    def test_admin_reset_completes_only_after_valid_otp(self):
        response = self.request_otp()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        otp = self.latest_email_otp()

        invalid = self.client.post("/api/accounts/admin/verify-reset-otp/", {"email": self.email, "otp": "000000" if otp != "000000" else "000001"}, format="json")
        self.assertEqual(invalid.status_code, 400)
        verified = self.client.post("/api/accounts/admin/verify-reset-otp/", {"email": self.email, "otp": otp}, format="json")
        self.assertEqual(verified.status_code, 200)
        self.assertTrue(verified.data.get("reset_token"))
        reset = self.client.post("/api/accounts/admin/reset-password/", {
            "email": self.email,
            "reset_token": verified.data["reset_token"],
            "new_password": "NewSecurePassword123!",
            "confirm_password": "NewSecurePassword123!",
        }, format="json")
        self.assertEqual(reset.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("NewSecurePassword123!"))

    def test_resend_replaces_code_and_expired_code_is_rejected(self):
        with patch("accounts.views.secrets.randbelow", side_effect=[1, 2]):
            self.assertEqual(self.request_otp().status_code, 200)
            first_otp = self.latest_email_otp()
            OTPVerification.objects.filter(user=self.user, purpose="admin_password_reset").update(created_at=timezone.now() - timedelta(minutes=3))
            self.assertEqual(self.request_otp("resend-reset-otp").status_code, 200)
            second_otp = self.latest_email_otp()
        self.assertNotEqual(first_otp, second_otp)

        challenge = OTPVerification.objects.get(user=self.user, purpose="admin_password_reset")
        OTPVerification.objects.filter(pk=challenge.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        response = self.client.post("/api/accounts/admin/verify-reset-otp/", {"email": self.email, "otp": second_otp}, format="json")
        self.assertEqual(response.status_code, 400)
