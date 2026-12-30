from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("orders", "0011_alter_returnimage_image"),
    ]

    operations = [
        migrations.AddField(
            model_name="order",
            name="is_direct_purchase",
            field=models.BooleanField(default=False),
        ),
    ]
