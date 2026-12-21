from django.db import migrations, models


def copy_coupon_codes(apps, schema_editor):
    Order = apps.get_model("orders", "Order")
    for order in Order.objects.filter(coupon__isnull=False, coupon_code_snapshot="").select_related("coupon").iterator():
        order.coupon_code_snapshot = order.coupon.code
        order.save(update_fields=["coupon_code_snapshot"])


class Migration(migrations.Migration):
    dependencies = [
        ("promotions", "0002_coupon_customer_type_coupon_per_user_limit"),
        ("orders", "0006_returnitem_resellable_quantity_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="order",
            name="coupon_code_snapshot",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.RunPython(copy_coupon_codes, migrations.RunPython.noop),
    ]
