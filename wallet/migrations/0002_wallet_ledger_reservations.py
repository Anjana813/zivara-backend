import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("wallet", "0001_initial"),
        ("orders", "0007_order_coupon_code_snapshot"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="wallettransaction", name="purpose",
            field=models.CharField(choices=[("cancellation_refund", "Cancellation refund"), ("return_refund", "Return refund"), ("referral_reward", "Referral reward"), ("order_payment", "Order payment"), ("payment_reversal", "Payment reversal"), ("legacy", "Legacy transaction")], default="legacy", max_length=32),
        ),
        migrations.AddField(
            model_name="wallettransaction", name="operation_reference",
            field=models.CharField(blank=True, max_length=128, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="wallettransaction", name="balance_after",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True),
        ),
        migrations.AddConstraint(
            model_name="wallet", constraint=models.CheckConstraint(condition=models.Q(("balance__gte", 0)), name="wallet_balance_nonnegative"),
        ),
        migrations.AddConstraint(
            model_name="wallettransaction", constraint=models.CheckConstraint(condition=models.Q(("amount__gt", 0)), name="wallet_transaction_amount_positive"),
        ),
        migrations.AddIndex(
            model_name="wallettransaction", index=models.Index(fields=["wallet", "-created_at", "-id"], name="wallet_tx_history_idx"),
        ),
        migrations.CreateModel(
            name="WalletReservation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("amount", models.DecimalField(decimal_places=2, max_digits=10)),
                ("operation_reference", models.CharField(max_length=128, unique=True)),
                ("status", models.CharField(choices=[("reserved", "Reserved"), ("captured", "Captured"), ("released", "Released")], default="reserved", max_length=12)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("order", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name="wallet_reservation", to="orders.order")),
                ("wallet", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="reservations", to="wallet.wallet")),
            ],
            options={"db_table": "wallet_reservations"},
        ),
        migrations.AddConstraint(
            model_name="walletreservation", constraint=models.CheckConstraint(condition=models.Q(("amount__gt", 0)), name="wallet_reservation_amount_positive"),
        ),
        migrations.AddIndex(
            model_name="walletreservation", index=models.Index(fields=["status", "expires_at"], name="wallet_reserve_expiry_idx"),
        ),
    ]
