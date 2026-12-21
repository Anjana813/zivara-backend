from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models import F, Q
from django.utils import timezone


class ReferralSettings(models.Model):
    """The single active policy used when new referral associations are made."""

    is_enabled = models.BooleanField(default=True)
    reward_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("100.00"),
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    minimum_order_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("1500.00"),
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "referral_settings"
        constraints = [
            models.CheckConstraint(condition=Q(reward_amount__gt=0), name="referral_settings_reward_positive"),
            models.CheckConstraint(condition=Q(minimum_order_amount__gt=0), name="referral_settings_minimum_positive"),
        ]

    def clean(self):
        super().clean()
        for field in ("reward_amount", "minimum_order_amount"):
            value = getattr(self, field)
            try:
                amount = Decimal(str(value))
            except (InvalidOperation, TypeError, ValueError):
                amount = Decimal("NaN")
            if not amount.is_finite() or amount <= 0:
                raise ValidationError({field: "Enter a valid amount greater than zero."})

    def save(self, *args, **kwargs):
        self.pk = 1
        return super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls):
        settings, _ = cls.objects.get_or_create(pk=1)
        return settings

    def __str__(self):
        return "Referral program settings"


class ReferralCode(models.Model):
    user = models.OneToOneField(
        "accounts.User",
        on_delete=models.PROTECT,
        related_name="referral_code",
    )
    code = models.CharField(max_length=20, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "referral_codes"

    def __str__(self):
        return f"{self.user.email} - {self.code}"


class PendingReferral(models.Model):
    """Referral policy captured before a new customer's identity is verified."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        FINALIZED = "finalized", "Finalized"
        INELIGIBLE = "ineligible", "Ineligible"

    referred_user = models.OneToOneField(
        "accounts.User", on_delete=models.PROTECT, related_name="pending_referral"
    )
    referrer = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, related_name="pending_referrals_given"
    )
    referral_code = models.ForeignKey(
        ReferralCode, on_delete=models.PROTECT, related_name="pending_associations"
    )
    reward_amount = models.DecimalField(max_digits=10, decimal_places=2)
    minimum_order_amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "pending_referrals"
        constraints = [
            models.CheckConstraint(condition=~Q(referrer=F("referred_user")), name="pending_referral_not_self"),
            models.CheckConstraint(condition=Q(reward_amount__gt=0), name="pending_referral_reward_positive"),
            models.CheckConstraint(condition=Q(minimum_order_amount__gt=0), name="pending_referral_minimum_positive"),
        ]


class ReferralReward(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ELIGIBLE = "eligible", "Eligible"
        CREDITED = "credited", "Credited"
        INELIGIBLE = "ineligible", "Ineligible"

    referral_code = models.ForeignKey(
        ReferralCode,
        on_delete=models.PROTECT,
        related_name="referrals",
    )
    referrer = models.ForeignKey(
        "accounts.User",
        on_delete=models.PROTECT,
        related_name="referral_rewards_given",
    )
    referred_user = models.ForeignKey(
        "accounts.User",
        on_delete=models.PROTECT,
        related_name="referral_reward_received",
    )
    reward_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    minimum_order_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("1500.00"),
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    qualifying_order = models.ForeignKey(
        "orders.Order",
        on_delete=models.PROTECT,
        related_name="referral_qualifications",
        null=True,
        blank=True,
    )
    eligible_at = models.DateTimeField(null=True, blank=True)
    is_credited = models.BooleanField(default=False)
    credited_at = models.DateTimeField(null=True, blank=True)
    ineligibility_reason = models.TextField(blank=True)
    wallet_transaction_reference = models.CharField(max_length=128, unique=True, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "referral_rewards"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["referred_user"], name="unique_referred_user"),
            models.CheckConstraint(condition=~Q(referrer=F("referred_user")), name="referral_reward_not_self"),
            models.CheckConstraint(condition=Q(reward_amount__gt=0), name="referral_reward_amount_positive"),
            models.CheckConstraint(condition=Q(minimum_order_amount__gt=0), name="referral_minimum_amount_positive"),
            models.CheckConstraint(
                condition=(Q(status="credited", is_credited=True) | (~Q(status="credited") & Q(is_credited=False))),
                name="referral_credit_state_consistent",
            ),
        ]

    def __str__(self):
        return f"{self.referrer.email} -> {self.referred_user.email} (₹{self.reward_amount})"

    def credit_to_wallet(self):
        """Keep the legacy entry point while using the idempotent wallet ledger service."""
        from .services import credit_referral_reward

        credited = credit_referral_reward(self.pk)
        if credited:
            self.refresh_from_db()
        return credited

    @property
    def status_label(self):
        return self.get_status_display()


class ReferralReconciliation(models.Model):
    """A credited reward requiring review after its qualification changed."""

    reward = models.OneToOneField(ReferralReward, on_delete=models.PROTECT, related_name="reconciliation")
    reason = models.CharField(max_length=255)
    retained_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    detected_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_note = models.TextField(blank=True)
    reviewed_by = models.ForeignKey("accounts.User", on_delete=models.PROTECT, null=True, blank=True,
                                    related_name="reviewed_referral_reconciliations")

    class Meta:
        db_table = "referral_reconciliations"
