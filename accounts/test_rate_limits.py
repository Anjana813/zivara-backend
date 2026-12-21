from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

from django.db import connections, close_old_connections
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import Throttled
from rest_framework.test import APIClient, APITestCase

from .models import AuthRateLimit, User
from .rate_limits import client_ip, consume, counter_key, normalized_identity


@override_settings(AUTH_TRUSTED_PROXY_CIDRS=[])
class ProxyTests(SimpleTestCase):
    def test_untrusted_forwarded_header_is_ignored(self):
        self.assertEqual(client_ip({"REMOTE_ADDR": "192.0.2.1",
            "HTTP_X_FORWARDED_FOR": "198.51.100.1"}), "192.0.2.1")

    @override_settings(AUTH_TRUSTED_PROXY_CIDRS=["10.0.0.0/8"])
    def test_trusted_proxy_walks_from_right(self):
        meta = {"REMOTE_ADDR": "10.0.0.1",
                "HTTP_X_FORWARDED_FOR": "203.0.113.9, 192.0.2.4, 10.0.0.2"}
        self.assertEqual(client_ip(meta), "192.0.2.4")
        meta["HTTP_X_FORWARDED_FOR"] = "not-an-ip"
        self.assertEqual(client_ip(meta), "10.0.0.1")

    def test_identity_normalization_and_scoped_keys(self):
        self.assertEqual(normalized_identity("  Person@Example.Test "), "person@example.test")
        self.assertEqual(counter_key("login", "person"), counter_key("login", "person"))
        self.assertNotEqual(counter_key("login", "person"), counter_key("admin_login", "person"))
        self.assertNotIn("person", counter_key("login", "person"))


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class RateLimitAPITests(APITestCase):
    def test_failed_login_limit_and_separate_admin_scope(self):
        data = {"email": "  Person@Example.Test ", "password": "wrong"}
        for _ in range(5):
            self.assertNotEqual(self.client.post(reverse("login"), data, format="json").status_code, 429)
        data["email"] = "person@example.test"
        response = self.client.post(reverse("login"), data, format="json")
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response["Retry-After"]), 0)
        self.assertNotEqual(self.client.post(reverse("admin_login"), data, format="json").status_code, 429)

    def test_successful_login_does_not_consume_failure_budget(self):
        User.objects.create_user(email="person@example.test", full_name="Person", password="test-password")
        for _ in range(6):
            response = self.client.post(reverse("login"),
                {"email": "person@example.test", "password": "test-password"}, format="json")
            self.assertEqual(response.status_code, 200)
        self.assertFalse(AuthRateLimit.objects.filter(pk=counter_key("login", "person@example.test")).exists())

    def test_otp_resend_and_forgot_are_limited_even_for_unknown_accounts(self):
        for route in ("resend_otp", "forgot_password"):
            for _ in range(3):
                self.assertNotEqual(self.client.post(reverse(route), {"email": "missing@example.test"}, format="json").status_code, 429)
            response = self.client.post(reverse(route), {"email": "MISSING@example.test"}, format="json")
            self.assertEqual(response.status_code, 429)
            self.assertIn("Retry-After", response)

    def test_google_and_registration_ip_limits_ignore_spoofed_headers(self):
        for i in range(10):
            response = self.client.post(reverse("google_auth"), {}, format="json",
                                        HTTP_X_FORWARDED_FOR=f"192.0.2.{i + 1}")
            self.assertNotEqual(response.status_code, 429)
        self.assertEqual(self.client.post(reverse("admin_google_auth"), {}, format="json").status_code, 429)
        for _ in range(5):
            self.assertNotEqual(self.client.post(reverse("register"), {}, format="json").status_code, 429)
        self.assertEqual(self.client.post(reverse("register"), {}, format="json").status_code, 429)

    def test_expired_window_allows_new_requests(self):
        key, _ = consume("forgot", "person", "forgot")
        AuthRateLimit.objects.filter(pk=key).update(hits=3, expires_at=timezone.now() - timedelta(seconds=1))
        consume("forgot", "person", "forgot")
        self.assertEqual(AuthRateLimit.objects.get(pk=key).hits, 1)


class ConcurrentRateLimitTests(TransactionTestCase):
    def test_concurrent_consumption_is_bounded(self):
        barrier = Barrier(10)
        def attempt(_):
            close_old_connections()
            try:
                barrier.wait(timeout=15)
                try:
                    consume("login", "concurrent", "login")
                    return True
                except Throttled:
                    return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(attempt, range(10)))
        self.assertEqual(sum(results), 5)
        self.assertEqual(AuthRateLimit.objects.get(pk=counter_key("login", "concurrent")).hits, 5)
