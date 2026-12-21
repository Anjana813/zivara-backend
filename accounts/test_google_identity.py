from datetime import timedelta
from time import time
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.contrib.auth.hashers import make_password
from rest_framework.test import APITestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from .models import User, OTPVerification
from .google_auth import verify_google_id_token, GoogleTokenVerificationError


@override_settings(GOOGLE_OAUTH_CLIENT_ID="test-client")
class GoogleClaimsTests(SimpleTestCase):
    @patch("accounts.rate_limits.consume", return_value=None)
    @patch("accounts.google_identity.recover_unverified_google_account")
    @patch("accounts.serializers.verify_google_id_token")
    def test_recovery_denial_uses_authentication_challenge(self, verify, recover, consume):
        from rest_framework.exceptions import AuthenticationFailed
        recover.side_effect = AuthenticationFailed("Recovery denied.")
        verify.return_value = {"sub": "subject", "email": "person@example.test",
                               "full_name": "Person", "email_authoritative": False}
        response = APIClient().post(reverse("google_recover"),
                                    {"id_token": "test", "confirm_recovery": True}, format="json")
        self.assertEqual(response.status_code, 401)
        self.assertTrue(response["WWW-Authenticate"].startswith("Bearer"))

    @patch("accounts.google_auth.google_id_token.verify_oauth2_token")
    def test_rejects_invalid_claims(self, verify):
        claims = {"iss": "https://accounts.google.com", "aud": "test-client",
                  "exp": int(time()) + 600, "sub": "subject",
                  "email": "person@gmail.com", "email_verified": True}
        for change in ({"iss": "wrong"}, {"aud": "wrong"}, {"exp": int(time()) - 1},
                       {"email_verified": False}, {"sub": ""}):
            with self.subTest(change=change):
                verify.return_value = {**claims, **change}
                with self.assertRaises(GoogleTokenVerificationError):
                    verify_google_id_token("test")

    @patch("accounts.google_auth.google_id_token.verify_oauth2_token")
    def test_rejects_signature_verification_failure(self, verify):
        verify.side_effect = ValueError("invalid")
        with self.assertRaises(GoogleTokenVerificationError):
            verify_google_id_token("test")


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class GoogleIdentityTests(APITestCase):
    claims = {"sub": "subject-1", "email": "person@gmail.com",
              "full_name": "Person", "email_authoritative": True}

    def post_google(self, name="google_auth", **extra):
        with patch("accounts.serializers.verify_google_id_token", return_value=self.claims):
            return self.client.post(reverse(name), {"id_token": "test", **extra}, format="json")

    def test_new_and_linked_login_and_subject_mismatch(self):
        self.assertEqual(self.post_google().status_code, 200)
        user = User.objects.get(email=self.claims["email"])
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.google_subject, "subject-1")
        self.assertFalse(self.post_google().data["is_new_user"])
        self.claims = {**self.claims, "sub": "different"}
        self.assertEqual(self.post_google().status_code, 401)
        self.assertEqual(User.objects.count(), 1)

    def test_password_account_requires_authenticated_password_and_matching_identity(self):
        user = User.objects.create_user(email=self.claims["email"], full_name="Person", password="secret")
        self.assertEqual(self.post_google().status_code, 401)
        self.client.force_authenticate(user)
        response = self.post_google("google_link", password="wrong")
        self.assertEqual(response.status_code, 400)
        self.assertIn("password", response.data)
        self.assertEqual(self.post_google("google_link", password="secret").status_code, 200)
        self.client.force_authenticate(None)
        self.assertEqual(self.post_google().status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.check_password("secret"))

    def test_unverified_recovery_invalidates_credentials_challenges_and_sessions(self):
        user = User.objects.create_user(email=self.claims["email"], full_name="Untrusted",
                                        password="old-secret", is_active=False, phone="1234567890")
        otp = OTPVerification.objects.create(user=user, purpose="registration",
            otp_hash=make_password("123456"), expires_at=timezone.now() + timedelta(minutes=5))
        reset = OTPVerification.objects.create(user=user, purpose="password_reset", is_verified=True,
            reset_token_hash="a" * 64, reset_token_expires_at=timezone.now() + timedelta(minutes=5),
            expires_at=timezone.now() + timedelta(minutes=5))
        old_refresh = RefreshToken.for_user(user)
        old_refresh["token_version"] = user.token_version
        old_access = str(old_refresh.access_token)
        self.assertEqual(self.post_google().status_code, 401)
        self.assertEqual(self.post_google("google_recover", confirm_recovery=False).status_code, 400)
        self.assertEqual(self.post_google("google_recover", confirm_recovery=True).status_code, 200)
        user.refresh_from_db()
        otp.refresh_from_db()
        reset.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertFalse(user.check_password("old-secret"))
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.token_version, 1)
        self.assertEqual(user.phone, "")
        self.assertIsNone(otp.otp_hash)
        self.assertIsNone(reset.reset_token_hash)
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + old_access)
        self.assertEqual(self.client.get(reverse("profile")).status_code, 401)

    def test_recovery_rejects_non_authoritative_or_privileged_accounts(self):
        user = User.objects.create_user(email=self.claims["email"], full_name="Person",
                                        password="secret", is_active=False)
        OTPVerification.objects.create(user=user, purpose="registration",
            otp_hash=make_password("123456"), expires_at=timezone.now() + timedelta(minutes=5))
        self.claims = {**self.claims, "email_authoritative": False}
        self.assertEqual(self.post_google("google_recover", confirm_recovery=True).status_code, 401)
        self.claims = {**self.claims, "email_authoritative": True}
        for field in ("is_blocked", "is_staff", "is_admin", "is_superuser"):
            with self.subTest(field=field):
                setattr(user, field, True)
                user.save(update_fields=[field])
                self.assertEqual(self.post_google("google_recover", confirm_recovery=True).status_code, 401)
                setattr(user, field, False)
                user.save(update_fields=[field])

    def test_blocked_linked_and_admin_accounts_are_not_customer_logins(self):
        user = User.objects.create_user(email=self.claims["email"], full_name="Person",
                                        google_subject=self.claims["sub"], is_blocked=True)
        self.assertEqual(self.post_google().status_code, 401)
        user.is_blocked = False
        user.is_admin = True
        user.save()
        self.assertEqual(self.post_google().status_code, 401)
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.db import close_old_connections
from django.test import TransactionTestCase
from rest_framework.exceptions import AuthenticationFailed

from .google_identity import google_login_account


class GoogleConcurrentRegistrationTests(TransactionTestCase):
    def test_concurrent_registration_never_creates_duplicate_accounts(self):
        barrier = Barrier(2)
        claims = {"sub": "concurrent-subject", "email": "race@gmail.com", "full_name": "Race"}

        def register():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                try:
                    return google_login_account(claims)[0].pk
                except AuthenticationFailed:
                    return None
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: register(), range(2)))
        self.assertTrue(any(results))
        self.assertEqual(User.objects.filter(email="race@gmail.com").count(), 1)
        self.assertEqual(len({pk for pk in results if pk is not None}), 1)
