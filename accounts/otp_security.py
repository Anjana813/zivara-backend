"""OTP checks must run while the caller holds the user and challenge row locks."""
import math
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import check_password
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

MAX_FAILED_ATTEMPTS = 5


class OTPThrottled(APIException):
    status_code = 429
    default_code = "otp_attempt_limit"


def cooldown():
    return timedelta(seconds=max(1, settings.OTP_EXHAUSTION_COOLDOWN_SECONDS))


def lock_deadline(record):
    if record.locked_until:
        return record.locked_until
    # Compatibility with challenges exhausted before the lock timestamp existed.
    return record.created_at + cooldown()


def limit_error(record):
    seconds = max(0, math.ceil((lock_deadline(record) - timezone.now()).total_seconds()))
    error = OTPThrottled({
        "otp": "Attempt limit exceeded. Please request a new OTP after the cooldown.",
        "retry_after": seconds,
    })
    error.wait = seconds
    return error


def issuance_attempts(record):
    """Carry failures across resends; only a completed challenge or cooldown resets them."""
    if not record or getattr(record, "is_verified", False):
        return 0
    if record.attempts >= MAX_FAILED_ATTEMPTS:
        if timezone.now() < lock_deadline(record):
            raise limit_error(record)
        return 0
    return record.attempts


def otp_verification_error(record, otp):
    """Return an error so callers can commit failed attempts before responding."""
    if not record:
        return ValidationError({"otp": "Invalid or expired verification code."})
    if getattr(record, "is_verified", False):
        return ValidationError({"otp": "Invalid or expired verification code."})
    if record.attempts >= MAX_FAILED_ATTEMPTS:
        return limit_error(record)
    if timezone.now() >= record.expires_at:
        return ValidationError({"otp": "Invalid or expired verification code."})
    if not record.otp_hash:
        return ValidationError({"otp": "Invalid or expired verification code."})
    if check_password(otp, record.otp_hash):
        return None
    record.attempts += 1
    fields = ["attempts"]
    if record.attempts >= MAX_FAILED_ATTEMPTS:
        record.locked_until = timezone.now() + cooldown()
        record.otp_hash = ""
        fields += ["locked_until", "otp_hash"]
    record.save(update_fields=fields)
    if record.attempts >= MAX_FAILED_ATTEMPTS:
        return limit_error(record)
    return ValidationError({"otp": "Invalid or expired verification code."})
