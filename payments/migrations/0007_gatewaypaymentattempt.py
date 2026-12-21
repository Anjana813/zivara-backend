from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("payments", "0006_mixed_return_refund_allocations")]

    operations = [
        migrations.AddField(model_name="payment", name="retry_token", field=models.UUIDField(blank=True, null=True)),
        migrations.AddField(model_name="payment", name="retry_expires_at", field=models.DateTimeField(blank=True, null=True)),
        migrations.CreateModel(
            name="GatewayPaymentAttempt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("gateway_payment_id", models.CharField(max_length=255, unique=True)),
                ("status", models.CharField(choices=[("failed", "Failed"), ("captured", "Captured"), ("duplicate", "Requires reconciliation")], max_length=20)),
                ("amount", models.DecimalField(decimal_places=2, max_digits=10)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("payment", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="gateway_attempts", to="payments.payment")),
            ],
            options={"db_table": "gateway_payment_attempts", "ordering": ["-created_at", "-id"]},
        ),
    ]
