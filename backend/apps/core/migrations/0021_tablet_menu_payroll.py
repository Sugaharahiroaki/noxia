from django.db import migrations


def add_payroll_screen(apps, schema_editor):
    """
    「出勤・退勤・日払い」の画面を「出勤・退勤」（/attendance）と「給与・支払い」（/payroll）に分けた。
    これまで /attendance をタブレットに出していた店舗は、日払いのお渡しを続けられるよう /payroll も出す。
    """
    StoreSettings = apps.get_model("core", "StoreSettings")
    for st in StoreSettings.objects.all():
        menu = st.tablet_menu
        if isinstance(menu, list) and "/attendance" in menu and "/payroll" not in menu:
            st.tablet_menu = [*menu, "/payroll"]
            st.save(update_fields=["tablet_menu"])


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0020_storesettings_card_fee_rate"),
    ]

    operations = [
        migrations.RunPython(add_payroll_screen, migrations.RunPython.noop),
    ]
