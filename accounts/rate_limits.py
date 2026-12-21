"""Atomic PostgreSQL authentication limits; counters live outside business transactions."""
import ipaddress
import math
from functools import lru_cache
from collections.abc import Mapping

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, connection
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import APIException, Throttled


class RateLimitUnavailable(APIException):
    status_code = 503
    default_detail = "Authentication is temporarily unavailable. Please try again later."


@lru_cache(maxsize=16)
def trusted_networks(cidrs):
    try:
        return tuple(ipaddress.ip_network(value.strip(), strict=False) for value in cidrs if value.strip())
    except ValueError as exc:
        raise ImproperlyConfigured("Invalid AUTH_TRUSTED_PROXY_CIDRS.") from exc


def client_ip(meta):
    def parse(value):
        try:
            return ipaddress.ip_address(value.strip())
        except (ValueError, AttributeError):
            return None

    networks = trusted_networks(tuple(settings.AUTH_TRUSTED_PROXY_CIDRS))
    def trusted(address):
        return address is not None and any(address in network for network in networks)

    peer = parse(meta.get("REMOTE_ADDR"))
    if not peer:
        return "unknown"
    if not trusted(peer):
        return str(peer)
    forwarded = meta.get("HTTP_X_FORWARDED_FOR", "")
    parts = forwarded.split(",") if forwarded else []
    if len(parts) > 20:
        return str(peer)
    chain = [parse(part) for part in parts]
    if any(address is None for address in chain):
        return str(peer)
    for address in reversed(chain):
        if not trusted(peer):
            break
        peer = address
    return str(peer)


def normalized_identity(value):
    if not isinstance(value, str):
        return ""
    return value.strip().casefold()[:254]


def counter_key(scope, identity):
    return salted_hmac("zivara.auth-rate-limit.v1", f"{scope}:{identity}", algorithm="sha256").hexdigest()


def consume(scope, identity, policy):
    limit, seconds = settings.AUTH_RATE_LIMITS[policy]
    if limit < 1 or seconds < 1:
        raise ImproperlyConfigured("Authentication rate limits and windows must be positive.")
    key = counter_key(scope, identity)
    try:
        with connection.cursor() as cursor:
            # PostgreSQL serializes conflicting inserts/updates on the unique key.
            cursor.execute("""
                INSERT INTO auth_rate_limits (key, hits, expires_at)
                VALUES (%s, 1, statement_timestamp() + %s * interval '1 second')
                ON CONFLICT (key) DO UPDATE SET
                    hits = CASE WHEN auth_rate_limits.expires_at <= statement_timestamp()
                                THEN 1 ELSE auth_rate_limits.hits + 1 END,
                    expires_at = CASE WHEN auth_rate_limits.expires_at <= statement_timestamp()
                                THEN EXCLUDED.expires_at ELSE auth_rate_limits.expires_at END
                WHERE auth_rate_limits.expires_at <= statement_timestamp() OR auth_rate_limits.hits < %s
                RETURNING expires_at
            """, [key, seconds, limit])
            row = cursor.fetchone()
            if row:
                return key, row[0]
            cursor.execute("""SELECT GREATEST(1, CEIL(EXTRACT(EPOCH FROM
                (expires_at - statement_timestamp())))) FROM auth_rate_limits WHERE key = %s""", [key])
            remaining = cursor.fetchone()
    except DatabaseError as exc:
        raise RateLimitUnavailable() from exc
    raise Throttled(wait=int(remaining[0]) if remaining else 1,
                    detail="Too many attempts. Please try again after the cooldown.")


def release(ticket):
    from django.db.models import F
    from .models import AuthRateLimit
    key, deadline = ticket
    try:
        AuthRateLimit.objects.filter(pk=key, expires_at=deadline, hits__gt=0).update(hits=F("hits") - 1)
        AuthRateLimit.objects.filter(pk=key, expires_at=deadline, hits=0).delete()
    except DatabaseError:
        # A failed refund leaves a conservative counter; never undo the login.
        pass


class AuthRateLimitedMixin:
    """Apply before endpoint work. A successful password login releases its reservation."""
    auth_rate_policy = None

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.login_ticket = None
        policy = self.auth_rate_policy
        ip = client_ip(request.META)
        def supplied_email():
            data = request.data
            return normalized_identity(data.get("email")) if isinstance(data, Mapping) else ""
        if policy in ("login", "admin_login"):
            consume("login_ip", ip, "login_ip")
            identity = supplied_email()
            self.login_ticket = consume(policy, identity, policy)
        elif policy == "registration":
            consume("registration_ip", ip, "registration_ip")
        elif policy == "google":
            consume("google_ip", ip, "google_ip")
        elif policy == "google_link":
            consume("google_ip", ip, "google_ip")
            consume("google_link", str(request.user.pk), "google_link")
        elif policy:
            consume("sensitive_ip", ip, "sensitive_ip")
            if policy.startswith("email_"):
                identity = str(request.user.pk)
            else:
                identity = supplied_email()
            consume(policy, identity, policy)

    def finalize_response(self, request, response, *args, **kwargs):
        ticket = getattr(self, "login_ticket", None)
        if ticket and 200 <= response.status_code < 300:
            release(ticket)
        return super().finalize_response(request, response, *args, **kwargs)
