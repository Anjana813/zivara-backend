import secrets
import string

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models import User

from .models import PendingReferral, ReferralCode, ReferralReward, ReferralSettings


CODE_ALPHABET = string.ascii_uppercase + string.digits
CODE_PREFIX = "ZIV-"
CODE_RANDOM_LENGTH = 8
MAX_CODE_ATTEMPTS = 10


class ReferralError(ValueError):
    """Raised when a referral operation violates program rules."""


def get_referral_settings(*, lock=False):
    if lock:
        try:
            return ReferralSettings.objects.select_for_update().get(pk=1)
        except ReferralSettings.DoesNotExist:
            return ReferralSettings.get_solo()
    return ReferralSettings.get_solo()


def is_referral_program_available():
    return get_referral_settings().is_enabled


def normalize_referral_code(code):
    if code is None:
        raise ReferralError("Enter a referral code.")
    normalized = str(code).strip().upper()
    if not normalized or len(normalized) > 20:
        raise ReferralError("Enter a valid referral code.")
    return normalized


def _is_customer_account(user):
    return not bool(
        getattr(user, "is_staff", False)
        or getattr(user, "is_superuser", False)
        or getattr(user, "is_admin", False)
    )


def _validate_customer(user, *, role):
    if not user or not _is_customer_account(user):
        raise ReferralError(f"{role} must be a customer account.")
    if not user.is_active:
        raise ReferralError(f"{role} account is inactive.")
    if getattr(user, "is_blocked", False):
        raise ReferralError(f"{role} account is blocked.")


def get_or_generate_referral_code(user):
    """Return an existing code or create a collision-resistant customer code."""
    with transaction.atomic():
        try:
            locked_user = User.objects.select_for_update().get(pk=user.pk)
        except User.DoesNotExist as exc:
            raise ReferralError("Customer account was not found.") from exc
        _validate_customer(locked_user, role="Referrer")
        settings = get_referral_settings(lock=True)
        if not settings.is_enabled:
            raise ReferralError("The referral program is currently unavailable.")

        existing = ReferralCode.objects.filter(user=locked_user).first()
        if existing:
            return existing

        for _ in range(MAX_CODE_ATTEMPTS):
            suffix = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_RANDOM_LENGTH))
            code = f"{CODE_PREFIX}{suffix}"
            if ReferralCode.objects.filter(code__iexact=code).exists():
                continue
            try:
                with transaction.atomic():
                    return ReferralCode.objects.create(user=locked_user, code=code)
            except IntegrityError:
                # A concurrent request may have created this user's code, or
                # another request may have won the same random code.
                existing = ReferralCode.objects.filter(user=locked_user).first()
                if existing:
                    return existing
        raise ReferralError("Could not create a referral code. Please try again.")


def validate_referral_code(code, *, referred_user=None):
    normalized = normalize_referral_code(code)
    settings = get_referral_settings()
    if not settings.is_enabled:
        raise ReferralError("The referral program is currently unavailable.")

    matches = ReferralCode.objects.select_related("user").filter(code__iexact=normalized)
    if matches.count() != 1:
        raise ReferralError("Referral code is invalid.")
    referral_code = matches.first()
    _validate_customer(referral_code.user, role="Referrer")
    if referred_user is not None:
        _validate_customer(referred_user, role="Referred customer")
        if referral_code.user_id == referred_user.pk:
            raise ReferralError("You cannot use your own referral code.")
    return referral_code


@transaction.atomic
def create_referral_association(*, referred_user, code):
    """Create one association and snapshot the policy in force at that time."""
    try:
        referred_user = User.objects.select_for_update().get(pk=referred_user.pk)
    except (AttributeError, User.DoesNotExist) as exc:
        raise ReferralError("Referred customer account was not found.") from exc
    _validate_customer(referred_user, role="Referred customer")

    settings = get_referral_settings(lock=True)
    if not settings.is_enabled:
        raise ReferralError("The referral program is currently unavailable.")

    referral_code = validate_referral_code(code, referred_user=referred_user)
    existing = ReferralReward.objects.filter(referred_user=referred_user).first()
    if existing or PendingReferral.objects.filter(referred_user=referred_user).exists():
        raise ReferralError("This customer already has a referral association.")

    try:
        with transaction.atomic():
            return ReferralReward.objects.create(
                referral_code=referral_code,
                referrer=referral_code.user,
                referred_user=referred_user,
                reward_amount=settings.reward_amount,
                minimum_order_amount=settings.minimum_order_amount,
                status=ReferralReward.Status.PENDING,
            )
    except IntegrityError as exc:
        # The unique referred-user constraint is the final guard against two
        # simultaneous association requests.
        raise ReferralError("This customer already has a referral association.") from exc


@transaction.atomic
def stage_referral(*, referred_user, code):
    """Capture policy for a newly created account until its identity is verified."""
    referred_user = User.objects.select_for_update().get(pk=referred_user.pk)
    if not _is_customer_account(referred_user) or referred_user.is_blocked:
        raise ReferralError("This account cannot use a referral code.")

    referral_code = validate_referral_code(code)
    referrer = User.objects.select_for_update().get(pk=referral_code.user_id)
    referral_code = ReferralCode.objects.select_for_update().get(pk=referral_code.pk)
    _validate_customer(referrer, role="Referrer")
    if referral_code.user_id != referrer.pk or referrer.pk == referred_user.pk:
        raise ReferralError("You cannot use your own referral code.")
    settings = get_referral_settings(lock=True)
    if not settings.is_enabled:
        raise ReferralError("The referral program is currently unavailable.")
    if (PendingReferral.objects.filter(referred_user=referred_user).exists()
            or ReferralReward.objects.filter(referred_user=referred_user).exists()):
        raise ReferralError("This customer already has a referral association.")

    return PendingReferral.objects.create(
        referred_user=referred_user,
        referrer=referrer,
        referral_code=referral_code,
        reward_amount=settings.reward_amount,
        minimum_order_amount=settings.minimum_order_amount,
    )


@transaction.atomic
def finalize_staged_referral(*, referred_user):
    """Finalize once after verification; an unavailable program never blocks activation."""
    referred_user = User.objects.select_for_update().get(pk=referred_user.pk)
    _validate_customer(referred_user, role="Referred customer")
    pending = PendingReferral.objects.select_for_update().filter(referred_user=referred_user).first()
    if not pending:
        return None
    if pending.status == PendingReferral.Status.FINALIZED:
        return ReferralReward.objects.filter(referred_user=referred_user).first()
    if pending.status != PendingReferral.Status.PENDING:
        return None

    referrer = User.objects.select_for_update().get(pk=pending.referrer_id)
    referral_code = ReferralCode.objects.select_for_update().get(pk=pending.referral_code_id)
    settings = get_referral_settings(lock=True)
    try:
        _validate_customer(referrer, role="Referrer")
        if (not settings.is_enabled or referrer.pk == referred_user.pk
                or referral_code.user_id != referrer.pk
                or ReferralReward.objects.filter(referred_user=referred_user).exists()):
            raise ReferralError("Referral is no longer eligible.")
    except ReferralError:
        pending.status = PendingReferral.Status.INELIGIBLE
        pending.resolved_at = timezone.now()
        pending.save(update_fields=["status", "resolved_at"])
        return None

    reward = ReferralReward.objects.create(
        referral_code=referral_code,
        referrer=referrer,
        referred_user=referred_user,
        reward_amount=pending.reward_amount,
        minimum_order_amount=pending.minimum_order_amount,
        status=ReferralReward.Status.PENDING,
    )
    pending.status = PendingReferral.Status.FINALIZED
    pending.resolved_at = timezone.now()
    pending.save(update_fields=["status", "resolved_at"])
    return reward


@transaction.atomic
def invalidate_staged_referral(*, referred_user):
    """Close an OTP referral when an existing account activates by another method."""
    PendingReferral.objects.select_for_update().filter(
        referred_user=referred_user, status=PendingReferral.Status.PENDING
    ).update(status=PendingReferral.Status.INELIGIBLE, resolved_at=timezone.now())


def credit_referral_reward(reward_id):
    """Credit only after the purchase has been revalidated under locks."""
    from .eligibility import process_referral_reward

    try:
        result = process_referral_reward(reward_id)
    except ReferralReward.DoesNotExist as exc:
        raise ReferralError("Referral reward was not found.") from exc
    if result == "already_credited":
        return False
    if result != "credited":
        raise ReferralError("Referral reward is not eligible for credit.")
    return True
