import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models.functions import Lower


class Migration(migrations.Migration):
    dependencies = [
        ("promotions", "0002_coupon_customer_type_coupon_per_user_limit"),
        ("orders", "0007_order_coupon_code_snapshot"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="coupon",
            constraint=models.UniqueConstraint(Lower("code"), name="coupon_code_case_insensitive_unique"),
        ),
        migrations.CreateModel(
            name="CouponUsage",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("status", models.CharField(choices=[("reserved", "Reserved"), ("redeemed", "Redeemed"), ("released", "Released")], max_length=12)),
                ("reserved_until", models.DateTimeField(blank=True, null=True)),
                ("redeemed_at", models.DateTimeField(blank=True, null=True)),
                ("released_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("coupon", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="usages", to="promotions.coupon")),
                ("order", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name="coupon_usage", to="orders.order")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="coupon_usages", to=settings.AUTH_USER_MODEL)),
            ],
            options={"db_table": "coupon_usages", "ordering": ["-created_at", "-id"]},
        ),
    ]
