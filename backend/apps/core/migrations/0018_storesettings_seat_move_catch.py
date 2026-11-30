# 席移動・キャッチ（卓詳細で名前を選んでその子に付ける項目）の「使う」と料金。
# 既存の店舗の画面を変えないよう「使わない」、料金は 0（お客様の料金なし）で始める。

from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0017_storesettings_per_cast_backs'),
    ]

    operations = [
        migrations.AddField(
            model_name='storesettings',
            name='seat_move_fee',
            field=models.DecimalField(blank=True, decimal_places=2, default=Decimal('0'), max_digits=12, null=True, verbose_name='席移動の料金'),
        ),
        migrations.AddField(
            model_name='storesettings',
            name='catch_fee',
            field=models.DecimalField(blank=True, decimal_places=2, default=Decimal('0'), max_digits=12, null=True, verbose_name='キャッチの料金'),
        ),
        migrations.AddField(
            model_name='storesettings',
            name='seat_move_enabled',
            field=models.BooleanField(default=False, verbose_name='席移動を使う'),
        ),
        migrations.AddField(
            model_name='storesettings',
            name='catch_enabled',
            field=models.BooleanField(default=False, verbose_name='キャッチを使う'),
        ),
    ]
