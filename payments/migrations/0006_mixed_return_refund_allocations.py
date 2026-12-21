import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("payments", "0005_payment_cash_collection_audit"),
        ("orders", "0008_return_wallet_refund_agreement"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ReturnRefundBatch",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("amount", models.DecimalField(decimal_places=2, max_digits=10)),
                ("operation_reference", models.UUIDField(unique=True)),
                ("status", models.CharField(choices=[("processing", "Processing"), ("partially_refunded", "Partially refunded"), ("successful", "Successful"), ("failed", "Failed"), ("uncertain", "Requires reconciliation")], default="processing", max_length=20)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("administrator", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="initiated_return_refund_batches", to=settings.AUTH_USER_MODEL)),
                ("return_request", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="refund_batches", to="orders.returnrequest")),
            ],
            options={"db_table": "return_refund_batches", "ordering": ["-created_at", "-id"]},
        ),
        migrations.CreateModel(
            name="ReturnRefundPortion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("source", models.CharField(choices=[("COD", "Cash on Delivery"), ("Online", "Online Payment"), ("Wallet", "ZIVARA Wallet")], max_length=20)),
                ("amount", models.DecimalField(decimal_places=2, max_digits=10)),
                ("status", models.CharField(choices=[("processing", "Processing"), ("successful", "Successful"), ("failed", "Failed"), ("uncertain", "Requires reconciliation")], default="processing", max_length=20)),
                ("operation_reference", models.CharField(max_length=128, unique=True)),
                ("wallet_transaction_reference", models.CharField(blank=True, default="", max_length=128)),
                ("response_message", models.CharField(blank=True, default="", max_length=500)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("batch", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="portions", to="payments.returnrefundbatch")),
                ("payment", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="return_refund_portions", to="payments.payment")),
            ],
            options={"db_table": "return_refund_portions", "ordering": ["created_at", "id"]},
        ),
        migrations.AddField(
            model_name="refundattempt",
            name="portion",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="gateway_attempts", to="payments.returnrefundportion"),
        ),
        migrations.AddConstraint(
            model_name="returnrefundbatch",
            constraint=models.CheckConstraint(condition=models.Q(("amount__gt", 0)), name="return_refund_batch_amount_positive"),
        ),
        migrations.AddConstraint(
            model_name="returnrefundportion",
            constraint=models.CheckConstraint(condition=models.Q(("amount__gt", 0)), name="return_refund_portion_amount_positive"),
        ),
        migrations.AddConstraint(
            model_name="returnrefundportion",
            constraint=models.UniqueConstraint(fields=("batch", "payment"), name="return_refund_portion_source_once"),
        ),
    ]
