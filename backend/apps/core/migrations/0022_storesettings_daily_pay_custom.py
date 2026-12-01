from django.db import migrations, models


class Migration(migrations.Migration):
    """日払いの額をその日に決める店舗の設定（既定はオフ = これまでどおりその日の全額を渡す）。"""

    dependencies = [
        ("core", "0021_tablet_menu_payroll"),
    ]

    operations = [
        migrations.AddField(
            model_name="storesettings",
            name="daily_pay_custom",
            field=models.BooleanField(default=False, verbose_name="日払いの額をその日に決める（残りは月末締め・翌月払い）"),
        ),
    ]
