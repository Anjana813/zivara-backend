import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("payments", "0004_payment_wallet_method"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(model_name="payment", name="cash_collection_reference", field=models.CharField(blank=True, max_length=128, null=True, unique=True)),
        migrations.AddField(model_name="payment", name="cash_collected_at", field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name="payment", name="cash_collected_by", field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="verified_cash_collections", to=settings.AUTH_USER_MODEL)),
    ]
