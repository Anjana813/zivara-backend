from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("orders", "0008_return_wallet_refund_agreement")]

    operations = [migrations.CreateModel(
        name="ReorderRequest",
        fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("request_key", models.UUIDField(unique=True)),
            ("cart_signature", models.CharField(max_length=64)),
            ("result", models.JSONField()),
            ("created_at", models.DateTimeField(auto_now_add=True)),
            ("order", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="reorder_requests", to="orders.order")),
        ],
        options={"db_table": "order_reorder_requests", "ordering": ["-id"]},
    )]
