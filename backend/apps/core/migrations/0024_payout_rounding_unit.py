from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0023_time_units"),
    ]

    operations = [
        migrations.AddField(
            model_name="storesettings",
            name="payout_rounding_unit",
            field=models.PositiveIntegerField(default=1, verbose_name="お渡し額の端数を切り捨てる単位(円)"),
        ),
    ]
