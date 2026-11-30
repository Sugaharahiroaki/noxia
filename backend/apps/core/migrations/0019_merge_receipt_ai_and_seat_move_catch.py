# 領収書の AI 仕分け（0018_receipt_ai_auto_confirm）と、席移動・キャッチ（0018_storesettings_seat_move_catch）は
# 別々に作ったので、両方そろった作業ツリーではここでつなぐ。
# 席移動・キャッチを先に main に入れたときは、この merge は領収書の AI 仕分けと一緒にコミットする。

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0018_receipt_ai_auto_confirm'),
        ('core', '0018_storesettings_seat_move_catch'),
    ]

    operations = []
