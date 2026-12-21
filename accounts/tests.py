from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from .google_auth import (
    GoogleOAuthConfigError,
    GoogleTokenVerificationError,
    verify_google_id_token,
)

User = get_user_model()

TEST_GOOGLE_CLIENT_ID = "test-client-id.apps.googleusercontent.com"


class VerifyGoogleIdTokenTests(APITestCase):

    @override_settings(GOOGLE_OAUTH_CLIENT_ID="")
    def test_missing_client_id_raises_config_error(self):
        with self.assertRaises(GoogleOAuthConfigError):
            verify_google_id_token("some-token")

    @override_settings(GOOGLE_OAUTH_CLIENT_ID=TEST_GOOGLE_CLIENT_ID)
    @patch("accounts.google_auth.google_id_token.verify_oauth2_token")
    def test_valid_token_returns_normalized_user_info(self, mock_verify):
        mock_verify.return_value = {
            "iss": "https://accounts.google.com",
            "aud": TEST_GOOGLE_CLIENT_ID,
            "exp": 9999999999,
            "email": "  Alice.Example@Gmail.COM ",
            "email_verified": True,
            "name": "Alice Example",
            "sub": "google-sub-123",
        }

        result = verify_google_id_token("valid-token")

        self.assertEqual(result["email"], "alice.example@gmail.com")
        self.assertEqual(result["full_name"], "Alice Example")
        self.assertEqual(result["sub"], "google-sub-123")

    @override_settings(GOOGLE_OAUTH_CLIENT_ID=TEST_GOOGLE_CLIENT_ID)
    @patch("accounts.google_auth.google_id_token.verify_oauth2_token")
    def test_invalid_issuer_raises_error(self, mock_verify):
        mock_verify.return_value = {
            "iss": "https://evil.example.com",
            "aud": TEST_GOOGLE_CLIENT_ID,
            "exp": 9999999999,
            "email": "alice@gmail.com",
            "email_verified": True,
        }

        with self.assertRaises(GoogleTokenVerificationError):
            verify_google_id_token("bad-issuer-token")

    @override_settings(GOOGLE_OAUTH_CLIENT_ID=TEST_GOOGLE_CLIENT_ID)
    @patch("accounts.google_auth.google_id_token.verify_oauth2_token")
    def test_invalid_audience_raises_error(self, mock_verify):
        mock_verify.return_value = {
            "iss": "accounts.google.com",
            "aud": "other-client-id.apps.googleusercontent.com",
            "exp": 9999999999,
            "email": "alice@gmail.com",
            "email_verified": True,
        }

        with self.assertRaises(GoogleTokenVerificationError):
            verify_google_id_token("bad-aud-token")

    @override_settings(GOOGLE_OAUTH_CLIENT_ID=TEST_GOOGLE_CLIENT_ID)
    @patch("accounts.google_auth.google_id_token.verify_oauth2_token")
    def test_unverified_email_raises_error(self, mock_verify):
        mock_verify.return_value = {
            "iss": "https://accounts.google.com",
            "aud": TEST_GOOGLE_CLIENT_ID,
            "exp": 9999999999,
            "email": "alice@gmail.com",
            "email_verified": False,
        }

        with self.assertRaises(GoogleTokenVerificationError):
            verify_google_id_token("unverified-email-token")

    @override_settings(GOOGLE_OAUTH_CLIENT_ID=TEST_GOOGLE_CLIENT_ID)
    @patch("accounts.google_auth.google_id_token.verify_oauth2_token")
    def test_missing_expiry_raises_error(self, mock_verify):
        mock_verify.return_value = {
            "iss": "https://accounts.google.com",
            "aud": TEST_GOOGLE_CLIENT_ID,
            "email": "alice@gmail.com",
            "email_verified": True,
        }

        with self.assertRaises(GoogleTokenVerificationError):
            verify_google_id_token("no-exp-token")


@override_settings(GOOGLE_OAUTH_CLIENT_ID=TEST_GOOGLE_CLIENT_ID)
class CustomerGoogleAuthAPITests(APITestCase):

    def setUp(self):
        self.url = reverse("google_auth")

    @patch("accounts.serializers.verify_google_id_token")
    def test_new_google_user_auto_created_and_active(self, mock_verify):
        mock_verify.return_value = {
            "email": "newuser@gmail.com",
            "full_name": "New Google User",
            "sub": "sub-1",
        }

        response = self.client.post(self.url, {"id_token": "valid-token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("access", response.data)
        self.assertIn("refresh", response.data)
        self.assertTrue(response.data["is_new_user"])

        user = User.objects.get(email="newuser@gmail.com")
        self.assertEqual(user.full_name, "New Google User")
        self.assertTrue(user.is_active)
        self.assertFalse(user.is_admin)
        self.assertFalse(user.has_usable_password())

    @patch("accounts.serializers.verify_google_id_token")
    def test_existing_customer_requires_explicit_link(self, mock_verify):
        existing = User.objects.create_user(
            email="ExistingUser@gmail.com",
            full_name="Existing User",
            password="StrongPassword@123",
            is_active=True,
        )
        mock_verify.return_value = {
            "email": "existinguser@gmail.com",
            "full_name": "Existing User",
            "sub": "sub-2",
        }

        response = self.client.post(self.url, {"id_token": "valid-token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(User.objects.filter(email__iexact="existinguser@gmail.com").count(), 1)
        self.assertEqual(existing.id, User.objects.get(email__iexact="existinguser@gmail.com").id)

    @patch("accounts.serializers.verify_google_id_token")
    def test_unverified_existing_customer_is_not_activated(self, mock_verify):
        user = User.objects.create_user(
            email="pending@gmail.com",
            full_name="Pending User",
            password="StrongPassword@123",
            is_active=False,
        )
        mock_verify.return_value = {
            "email": "pending@gmail.com",
            "full_name": "Pending User",
            "sub": "sub-3",
        }

        response = self.client.post(self.url, {"id_token": "valid-token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    @patch("accounts.serializers.verify_google_id_token")
    def test_blocked_customer_is_rejected(self, mock_verify):
        User.objects.create_user(
            email="blocked@gmail.com",
            full_name="Blocked User",
            password="StrongPassword@123",
            is_active=True,
            is_blocked=True,
        )
        mock_verify.return_value = {
            "email": "blocked@gmail.com",
            "full_name": "Blocked User",
            "sub": "sub-4",
        }

        response = self.client.post(self.url, {"id_token": "valid-token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @patch("accounts.serializers.verify_google_id_token")
    def test_admin_user_rejected_on_customer_google_endpoint(self, mock_verify):
        User.objects.create_superuser(
            email="admin@zivara.com",
            full_name="Zivara Admin",
            password="StrongPassword@123",
        )
        mock_verify.return_value = {
            "email": "admin@zivara.com",
            "full_name": "Zivara Admin",
            "sub": "sub-5",
        }

        response = self.client.post(self.url, {"id_token": "valid-token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @patch("accounts.serializers.verify_google_id_token")
    def test_invalid_token_returns_401(self, mock_verify):
        mock_verify.side_effect = GoogleTokenVerificationError("Invalid token")

        response = self.client.post(self.url, {"id_token": "bad-token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


@override_settings(GOOGLE_OAUTH_CLIENT_ID=TEST_GOOGLE_CLIENT_ID)
class AdminGoogleAuthAPITests(APITestCase):

    def setUp(self):
        self.url = reverse("admin_google_auth")

    @patch("accounts.serializers.verify_google_id_token")
    def test_existing_admin_authenticates_successfully(self, mock_verify):
        User.objects.create_superuser(
            email="admin@gmail.com",
            full_name="Admin User",
            google_subject="admin-sub-1",
            password="StrongPassword@123",
        )
        mock_verify.return_value = {
            "email": "admin@gmail.com",
            "full_name": "Admin User",
            "sub": "admin-sub-1",
        }

        response = self.client.post(self.url, {"id_token": "valid-token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["message"], "Admin login successful.")
        self.assertIn("access", response.data)
        self.assertIn("refresh", response.data)

    @patch("accounts.serializers.verify_google_id_token")
    def test_unknown_email_not_created_and_rejected(self, mock_verify):
        mock_verify.return_value = {
            "email": "stranger@gmail.com",
            "full_name": "Stranger",
            "sub": "stranger-sub",
        }

        response = self.client.post(self.url, {"id_token": "valid-token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertFalse(User.objects.filter(email="stranger@gmail.com").exists())

    @patch("accounts.serializers.verify_google_id_token")
    def test_normal_user_rejected_and_not_promoted(self, mock_verify):
        user = User.objects.create_user(
            email="customer@gmail.com",
            full_name="Normal Customer",
            password="StrongPassword@123",
            is_active=True,
        )
        mock_verify.return_value = {
            "email": "customer@gmail.com",
            "full_name": "Normal Customer",
            "sub": "cust-sub",
        }

        response = self.client.post(self.url, {"id_token": "valid-token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        user.refresh_from_db()
        self.assertFalse(user.is_admin)

    @patch("accounts.serializers.verify_google_id_token")
    def test_blocked_admin_rejected(self, mock_verify):
        User.objects.create_superuser(
            email="blockedadmin@gmail.com",
            full_name="Blocked Admin",
            password="StrongPassword@123",
            is_blocked=True,
        )
        mock_verify.return_value = {
            "email": "blockedadmin@gmail.com",
            "full_name": "Blocked Admin",
            "sub": "blocked-admin-sub",
        }

        response = self.client.post(self.url, {"id_token": "valid-token"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
