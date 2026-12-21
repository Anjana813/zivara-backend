from decimal import Decimal

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import F, Q


def preserve_existing_reward_states(apps, schema_editor):
    ReferralSettings = apps.get_model("referrals", "ReferralSettings")
    ReferralReward = apps.get_model("referrals", "ReferralReward")

    ReferralSettings.objects.using(schema_editor.connection.alias).get_or_create(
        pk=1,
        defaults={
            "is_enabled": True,
            "reward_amount": Decimal("500.00"),
            "minimum_order_amount": Decimal("1999.00"),
        },
    )
    ReferralReward.objects.using(schema_editor.connection.alias).filter(
        is_credited=True
    ).update(status="credited")


class Migration(migrations.Migration):
    dependencies = [
        ("referrals", "0001_initial"),
        ("orders", "0009_reorderrequest"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ReferralSettings",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("is_enabled", models.BooleanField(default=True)),
                ("reward_amount", models.DecimalField(decimal_places=2, default=Decimal("500.00"), max_digits=10, validators=[django.core.validators.MinValueValidator(Decimal("0.01"))])),
                ("minimum_order_amount", models.DecimalField(decimal_places=2, default=Decimal("1999.00"), max_digits=10, validators=[django.core.validators.MinValueValidator(Decimal("0.01"))])),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={"db_table": "referral_settings"},
        ),
        migrations.AddField(
            model_name="referralreward",
            name="minimum_order_amount",
            field=models.DecimalField(decimal_places=2, default=Decimal("1999.00"), max_digits=10, validators=[django.core.validators.MinValueValidator(Decimal("0.01"))]),
        ),
        migrations.AlterField(
            model_name="referralreward",
            name="reward_amount",
            field=models.DecimalField(decimal_places=2, default=Decimal("500.00"), max_digits=10, validators=[django.core.validators.MinValueValidator(Decimal("0.01"))]),
        ),
        migrations.AddField(
            model_name="referralreward",
            name="status",
            field=models.CharField(choices=[("pending", "Pending"), ("eligible", "Eligible"), ("credited", "Credited"), ("ineligible", "Ineligible")], default="pending", max_length=12),
        ),
        migrations.AddField(
            model_name="referralreward",
            name="qualifying_order",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="referral_qualifications", to="orders.order"),
        ),
        migrations.AddField(
            model_name="referralreward",
            name="eligible_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="referralreward",
            name="ineligibility_reason",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="referralreward",
            name="wallet_transaction_reference",
            field=models.CharField(blank=True, max_length=128, null=True, unique=True),
        ),
        migrations.AlterField(
            model_name="referralcode",
            name="user",
            field=models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name="referral_code", to=settings.AUTH_USER_MODEL),
        ),
        migrations.AlterField(
            model_name="referralreward",
            name="referral_code",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="referrals", to="referrals.referralcode"),
        ),
        migrations.AlterField(
            model_name="referralreward",
            name="referrer",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="referral_rewards_given", to=settings.AUTH_USER_MODEL),
        ),
        migrations.AlterField(
            model_name="referralreward",
            name="referred_user",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="referral_reward_received", to=settings.AUTH_USER_MODEL),
        ),
        migrations.RunPython(preserve_existing_reward_states, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="referralsettings",
            constraint=models.CheckConstraint(condition=Q(reward_amount__gt=0), name="referral_settings_reward_positive"),
        ),
        migrations.AddConstraint(
            model_name="referralsettings",
            constraint=models.CheckConstraint(condition=Q(minimum_order_amount__gt=0), name="referral_settings_minimum_positive"),
        ),
        migrations.AddConstraint(
            model_name="referralreward",
            constraint=models.CheckConstraint(condition=~Q(referrer=F("referred_user")), name="referral_reward_not_self"),
        ),
        migrations.AddConstraint(
            model_name="referralreward",
            constraint=models.CheckConstraint(condition=Q(reward_amount__gt=0), name="referral_reward_amount_positive"),
        ),
        migrations.AddConstraint(
            model_name="referralreward",
            constraint=models.CheckConstraint(condition=Q(minimum_order_amount__gt=0), name="referral_minimum_amount_positive"),
        ),
        migrations.AddConstraint(
            model_name="referralreward",
            constraint=models.CheckConstraint(condition=(Q(status="credited", is_credited=True) | (~Q(status="credited") & Q(is_credited=False))), name="referral_credit_state_consistent"),
        ),
    ]
