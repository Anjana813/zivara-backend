"""Explicit production settings. Select with DJANGO_SETTINGS_MODULE=config.production."""
import os
from django.core.exceptions import ImproperlyConfigured

# python-decouple can read a local .env. Require deployment values explicitly
# so a missing production secret cannot silently fall back to development.
_required = (
    "SECRET_KEY", "DEBUG", "ALLOWED_HOSTS", "CORS_ALLOWED_ORIGINS",
    "CSRF_TRUSTED_ORIGINS", "DB_NAME", "DB_USER", "DB_PASSWORD", "DB_HOST",
    "DB_PORT", "DB_SSLMODE", "EMAIL_HOST_USER", "EMAIL_HOST_PASSWORD",
    "DEFAULT_FROM_EMAIL", "GOOGLE_OAUTH_CLIENT_ID", "RAZORPAY_KEY_ID",
    "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET", "SHIPPO_API_KEY",
    "SHIPPING_MODE", "CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY",
    "CLOUDINARY_API_SECRET",
)
if any(name not in os.environ for name in _required):
    raise ImproperlyConfigured("Production environment is incomplete; see deploy/backend.env.example.")
from .settings import *  # noqa: F403
from decouple import config, Csv
from django.core.exceptions import ImproperlyConfigured
from urllib.parse import urlsplit

DEBUG = config("DEBUG", default=False, cast=bool)
if DEBUG:
    raise ImproperlyConfigured("DEBUG must be false in production.")

ALLOWED_HOSTS = config("ALLOWED_HOSTS", cast=Csv())
CORS_ALLOWED_ORIGINS = config("CORS_ALLOWED_ORIGINS", cast=Csv())
CSRF_TRUSTED_ORIGINS = config("CSRF_TRUSTED_ORIGINS", cast=Csv())
if not ALLOWED_HOSTS or "*" in ALLOWED_HOSTS:
    raise ImproperlyConfigured("Set explicit production ALLOWED_HOSTS.")
if any(not os.environ[name].strip() for name in ("DB_NAME", "DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT")):
    raise ImproperlyConfigured("Production PostgreSQL configuration must be complete.")
for origin in [*CORS_ALLOWED_ORIGINS, *CSRF_TRUSTED_ORIGINS]:
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
        raise ImproperlyConfigured("Production origins must be HTTPS origins without paths.")

# Trust these headers only behind the supplied, header-overwriting reverse proxy.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = config("SECURE_HSTS_SECONDS", default=31536000, cast=int)
SECURE_HSTS_INCLUDE_SUBDOMAINS = False
SECURE_HSTS_PRELOAD = False
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"

DATABASES["default"]["OPTIONS"] = {"sslmode": config("DB_SSLMODE", default="require")}
if DATABASES["default"]["OPTIONS"]["sslmode"] not in ("require", "verify-ca", "verify-full"):
    raise ImproperlyConfigured("Production PostgreSQL must use TLS.")

# This preparation phase deliberately permits test-mode providers only.
if ((RAZORPAY_KEY_ID and not RAZORPAY_KEY_ID.startswith("rzp_test_"))
        or (SHIPPO_API_KEY and not SHIPPO_API_KEY.startswith("shippo_test_"))
        or SHIPPING_MODE != "test"):
    raise ImproperlyConfigured("Production preparation requires test provider keys and SHIPPING_MODE=test.")
if not SECRET_KEY or SECRET_KEY.startswith("replace-"):  # noqa: F405
    raise ImproperlyConfigured("Set a unique production Django secret key.")
