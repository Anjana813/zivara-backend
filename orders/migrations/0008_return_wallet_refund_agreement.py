from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0007_order_coupon_code_snapshot")]

    operations = [
        migrations.AddField(model_name="returnrequest", name="wallet_refund_agreement", field=models.BooleanField(default=False)),
    ]
