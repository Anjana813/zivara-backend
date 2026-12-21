from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("payments", "0003_alter_payment_payment_status_refundattempt")]

    operations = [
        migrations.AlterField(
            model_name="payment", name="payment_method",
            field=models.CharField(blank=True, choices=[("COD", "Cash on Delivery"), ("Online", "Online Payment"), ("Wallet", "ZIVARA Wallet")], max_length=20, null=True),
        ),
    ]
