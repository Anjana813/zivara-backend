
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase

from accounts.models import User
from wallet.models import WalletTransaction

from .models import ReferralCode, ReferralReward, ReferralSettings
from .services import (
    ReferralError,
    create_referral_association,
    get_or_generate_referral_code,
    normalize_referral_code,
    validate_referral_code,
)


class ReferralManagementTests(TestCase):

    def make_user(self, suffix, **extra_fields):
        extra_fields.setdefault("is_active", True)

        return User.objects.create_user(
            email=f"{suffix}@example.test",
            full_name=f"Test {suffix}",
            password="TestPassword@123",
            **extra_fields,
        )

    def setUp(self):
        self.settings = ReferralSettings.get_solo()
        self.referrer = self.make_user("referrer")
        self.referred = self.make_user("referred")

    def test_generates_unique_normalized_customer_code(self):
        code = get_or_generate_referral_code(self.referrer)

        self.assertRegex(code.code, r"^ZIV-[A-Z0-9]{8}$")

        self.assertEqual(
            get_or_generate_referral_code(self.referrer).pk,
            code.pk,
        )

        another = get_or_generate_referral_code(self.referred)

        self.assertNotEqual(code.code, another.code)

    def test_code_collision_retries_without_overwriting_existing_code(self):
        existing = ReferralCode.objects.create(
            user=self.referred,
            code="ZIV-AAAAAAAA",
        )

        with patch(
            "referrals.services.secrets.choice",
            side_effect=[*(["A"] * 8), *(["B"] * 8)],
        ):
            generated = get_or_generate_referral_code(
                self.referrer
            )

        self.assertEqual(generated.code, "ZIV-BBBBBBBB")

        existing.refresh_from_db()

        self.assertEqual(existing.code, "ZIV-AAAAAAAA")

    def test_normalizes_whitespace_and_case(self):
        self.assertEqual(
            normalize_referral_code("  ziv-a1b2c3d4 \n"),
            "ZIV-A1B2C3D4",
        )

        code = ReferralCode.objects.create(
            user=self.referrer,
            code="ZIV-A1B2C3D4",
        )

        self.assertEqual(
            validate_referral_code(" ziv-a1b2c3d4 ").pk,
            code.pk,
        )

    def test_rejects_invalid_code(self):
        with self.assertRaises(ReferralError):
            validate_referral_code("NO-SUCH-CODE")

    def test_rejects_self_referral(self):
        code = ReferralCode.objects.create(
            user=self.referrer,
            code="ZIV-SELF1234",
        )

        with self.assertRaisesMessage(
            ReferralError,
            "own referral code",
        ):
            create_referral_association(
                referred_user=self.referrer,
                code=code.code,
            )

        self.assertFalse(ReferralReward.objects.exists())

    def test_rejects_duplicate_referral_association(self):
        code = ReferralCode.objects.create(
            user=self.referrer,
            code="ZIV-DUPL1234",
        )

        first = create_referral_association(
            referred_user=self.referred,
            code=code.code,
        )

        with self.assertRaisesMessage(
            ReferralError,
            "already has a referral association",
        ):
            create_referral_association(
                referred_user=self.referred,
                code=code.code,
            )

        self.assertEqual(ReferralReward.objects.count(), 1)

        self.assertEqual(
            first.referred_user_id,
            self.referred.pk,
        )

    def test_rejects_administrator_accounts(self):
        admin = self.make_user(
            "admin",
            is_staff=True,
            is_superuser=True,
            is_admin=True,
        )

        with self.assertRaises(ReferralError):
            get_or_generate_referral_code(admin)

        admin_code = ReferralCode.objects.create(
            user=admin,
            code="ZIV-ADMIN123",
        )

        with self.assertRaises(ReferralError):
            validate_referral_code(
                admin_code.code,
                referred_user=self.referred,
            )

        own_code = get_or_generate_referral_code(
            self.referrer
        )

        with self.assertRaises(ReferralError):
            create_referral_association(
                referred_user=admin,
                code=own_code.code,
            )

    def test_rejects_inactive_and_blocked_accounts(self):
        inactive = self.make_user(
            "inactive",
            is_active=False,
        )

        blocked = self.make_user(
            "blocked",
            is_blocked=True,
        )

        with self.assertRaises(ReferralError):
            get_or_generate_referral_code(inactive)

        with self.assertRaises(ReferralError):
            get_or_generate_referral_code(blocked)

        with self.assertRaises(ReferralError):
            create_referral_association(
                referred_user=inactive,
                code="ZIV-UNKNOWN",
            )

    def test_disabled_program_rejects_code_generation_and_association(self):
        self.settings.is_enabled = False
        self.settings.save()

        with self.assertRaises(ReferralError):
            get_or_generate_referral_code(self.referrer)

        code = ReferralCode.objects.create(
            user=self.referrer,
            code="ZIV-DISABLED",
        )

        with self.assertRaises(ReferralError):
            create_referral_association(
                referred_user=self.referred,
                code=code.code,
            )

    def test_settings_validate_positive_monetary_values(self):
        self.settings.reward_amount = Decimal("0.00")

        with self.assertRaises(ValidationError):
            self.settings.full_clean()

        self.settings.reward_amount = Decimal("100.00")
        self.settings.minimum_order_amount = Decimal("-1.00")

        with self.assertRaises(ValidationError):
            self.settings.full_clean()

    def test_association_snapshots_current_policy(self):
        self.settings.reward_amount = Decimal("650.00")
        self.settings.minimum_order_amount = Decimal("2499.00")
        self.settings.save()

        code = ReferralCode.objects.create(
            user=self.referrer,
            code="ZIV-SNAPSHOT",
        )

        reward = create_referral_association(
            referred_user=self.referred,
            code=code.code,
        )

        self.settings.reward_amount = Decimal("700.00")
        self.settings.minimum_order_amount = Decimal("2999.00")
        self.settings.save()

        reward.refresh_from_db()

        self.assertEqual(
            reward.reward_amount,
            Decimal("650.00"),
        )

        self.assertEqual(
            reward.minimum_order_amount,
            Decimal("2499.00"),
        )

        another = self.make_user("another")
        new_reward = create_referral_association(referred_user=another, code=code.code)
        self.assertEqual(new_reward.reward_amount, Decimal("700.00"))
        self.assertEqual(new_reward.minimum_order_amount, Decimal("2999.00"))

    def test_wallet_reward_cannot_be_credited_by_setting_status_alone(self):
        code = ReferralCode.objects.create(
            user=self.referrer,
            code="ZIV-CREDIT12",
        )

        reward = create_referral_association(
            referred_user=self.referred,
            code=code.code,
        )

        with self.assertRaisesMessage(
            ReferralError,
            "not eligible",
        ):
            reward.credit_to_wallet()

        from django.utils import timezone

        reward.status = ReferralReward.Status.ELIGIBLE
        reward.eligible_at = timezone.now()

        reward.save(
            update_fields=["status", "eligible_at"]
        )

        with self.assertRaisesMessage(ReferralError, "not eligible"):
            reward.credit_to_wallet()
        self.assertFalse(WalletTransaction.objects.filter(purpose="referral_reward").exists())
