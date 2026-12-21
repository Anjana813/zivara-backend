import django.db.models.deletion
from django.db import migrations, models


def seed_opening_balances(apps, schema_editor):
    Variant = apps.get_model("products", "ProductVariant")
    Movement = apps.get_model("products", "StockMovement")
    database = schema_editor.connection.alias
    Movement.objects.using(database).bulk_create([
        Movement(
            variant_id=variant.pk,
            previous_quantity=0,
            changed_quantity=variant.stock,
            updated_quantity=variant.stock,
            movement_type="opening",
            reason="Opening balance recorded when inventory history was introduced.",
            operation_reference=f"migration:opening:variant:{variant.pk}",
        )
        for variant in Variant.objects.using(database).all().iterator()
    ])


class Migration(migrations.Migration):
    dependencies = [
        ("products", "0006_remove_productimage_unique_primary_image_per_product_and_more"),
        ("accounts", "0010_otpverification_attempts_otpverification_otp_hash_and_more"),
        ("orders", "0005_returnitem_replacement_colour_and_more"),
    ]

    operations = [
        migrations.CreateModel(
            name="StockMovement",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("previous_quantity", models.PositiveIntegerField()),
                ("changed_quantity", models.IntegerField()),
                ("updated_quantity", models.PositiveIntegerField()),
                ("reserved_quantity_delta", models.IntegerField(default=0)),
                ("movement_type", models.CharField(choices=[("opening", "Opening Balance"), ("adjustment", "Inventory Setting Updated"), ("addition", "Stock Added"), ("reduction", "Stock Reduced"), ("deduction", "Order Deduction"), ("restoration", "Stock Restored"), ("reservation", "Stock Reserved"), ("reservation_release", "Reservation Released"), ("reservation_deduction", "Reserved Stock Dispatched")], max_length=30)),
                ("reason", models.CharField(max_length=500)),
                ("operation_reference", models.CharField(max_length=255, unique=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("administrator", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="stock_movements", to="accounts.user")),
                ("order", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="stock_movements", to="orders.order")),
                ("return_request", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="stock_movements", to="orders.returnrequest")),
                ("variant", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="stock_movements", to="products.productvariant")),
            ],
            options={"db_table": "stock_movements", "ordering": ["-created_at", "-id"]},
        ),
        migrations.AddConstraint(model_name="stockmovement", constraint=models.CheckConstraint(condition=models.Q(("updated_quantity__gte", 0)), name="stock_movement_quantity_nonnegative")),
        migrations.AddConstraint(model_name="stockmovement", constraint=models.CheckConstraint(condition=models.Q(("previous_quantity__gte", 0)), name="stock_movement_previous_nonnegative")),
        migrations.RunPython(seed_opening_balances, migrations.RunPython.noop),
    ]
