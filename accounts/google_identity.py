"""Account linking requires independent proof of the existing account."""
from django.contrib.auth.hashers import check_password
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, ValidationError

from .models import User, OTPVerification, EmailChangeRequest
from referrals.services import invalidate_staged_referral


def denied():
    raise AuthenticationFailed("Google sign-in is unavailable for this account. Use password sign-in to link Google, or contact support for recovery.")


def claims_identity(claims):
    subject = claims.get("sub")
    email = claims.get("email", "").strip().lower()
    if not isinstance(subject, str) or not subject or len(subject) > 255 or subject != subject.strip() or not email:
        denied()
    return subject, email


def active_account(user):
    return user and user.is_active and not user.is_blocked


def customer_account(user):
    return not (user.is_admin or user.is_staff or user.is_superuser)


@transaction.atomic
def google_login_account(claims, *, admin=False):
    subject, email = claims_identity(claims)
    user = User.objects.select_for_update().filter(google_subject=subject).first()
    if user:
        if not active_account(user) or (not user.is_admin if admin else not customer_account(user)):
            denied()
        return user, False
    # Email matches never establish a link, even for active or passwordless users.
    if admin or User.objects.filter(email__iexact=email).exists():
        denied()
    try:
        with transaction.atomic():
            user = User.objects.create_user(email=email, full_name=claims["full_name"],
                                            password=None, is_active=True, google_subject=subject)
    except IntegrityError:
        denied()  # Concurrent creation or an email/subject conflict.
    return user, True


@transaction.atomic
def link_google_account(user_id, claims, password):
    subject, email = claims_identity(claims)
    user = User.objects.select_for_update().get(pk=user_id)
    if not active_account(user) or not user.has_usable_password():
        denied()
    if not check_password(password, user.password):
        raise ValidationError({"password": "Current password is incorrect."})
    if user.email.casefold() != email.casefold() or user.google_subject not in (None, subject):
        denied()
    if User.objects.filter(google_subject=subject).exclude(pk=user.pk).exists():
        denied()
    try:
        with transaction.atomic():
            user.google_subject = subject
            user.save(update_fields=["google_subject", "updated_at"])
    except IntegrityError:
        denied()
    return user


def has_account_history(user):
    """Recovery is restricted to unused registrations; preserve all other data."""
    allowed = {("accounts", "otpverification", "user"),
               ("accounts", "emailchangerequest", "user"),
               ("referrals", "pendingreferral", "referred_user"),
               ("token_blacklist", "outstandingtoken", "user")}
    for relation in user._meta.related_objects:
        model = relation.related_model
        key = (model._meta.app_label, model._meta.model_name, relation.field.name)
        if key not in allowed and model._default_manager.filter(**{relation.field.name: user}).exists():
            return True
    from referrals.models import PendingReferral
    return (user.groups.exists() or user.user_permissions.exists() or
            PendingReferral.objects.filter(referred_user=user).exclude(status__in=["pending", "ineligible"]).exists())


@transaction.atomic
def recover_unverified_google_account(claims):
    subject, email = claims_identity(claims)
    if not claims.get("email_authoritative"):
        denied()
    user = User.objects.select_for_update().filter(email__iexact=email).first()
    if (not user or user.is_active or user.is_blocked or not customer_account(user)
            or user.google_subject or not user.has_usable_password()
            or not OTPVerification.objects.filter(user=user, purpose="registration", is_verified=False).exists()
            or OTPVerification.objects.filter(user=user, purpose="registration", is_verified=True).exists()
            or has_account_history(user)
            or User.objects.filter(google_subject=subject).exists()):
        denied()
    now = timezone.now()
    # Keep audit rows, but make every old challenge and session unusable.
    OTPVerification.objects.filter(user=user).update(
        otp="", otp_hash=None, reset_token_hash=None, reset_token_expires_at=None, expires_at=now)
    EmailChangeRequest.objects.filter(user=user).update(otp_hash="", expires_at=now)
    invalidate_staged_referral(referred_user=user)
    user.set_unusable_password()
    user.token_version += 1
    user.google_subject = subject
    user.full_name = claims["full_name"]
    user.phone = ""
    user.profile_photo = None
    user.last_login = None
    user.is_active = True
    try:
        with transaction.atomic():
            user.save(update_fields=["password", "token_version", "google_subject", "full_name",
                "phone", "profile_photo", "last_login", "is_active", "updated_at"])
    except IntegrityError:
        denied()
    return user
