"""
商品・コース・卓（店舗ごとのマスタ）。
価格は取引時点で伝票明細にスナップショットされるため、ここを変更しても過去の金額は変わらない。
"""
from __future__ import annotations

from decimal import Decimal

from django.db import models

from apps.core.models import Store, TimestampedModel


class Course(TimestampedModel):
    """飲み放題などのセットコース。duration_minutes が null なら時間無制限。"""

    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="courses")
    name = models.CharField("コース名", max_length=80)
    price = models.DecimalField("料金", max_digits=12, decimal_places=2)
    duration_minutes = models.PositiveIntegerField("時間（分）", null=True, blank=True)
    extension_price = models.DecimalField("延長料金（1回あたり）", max_digits=12, decimal_places=2, default=Decimal("0"))
    extension_minutes = models.PositiveIntegerField("延長1回の分数", default=60)
    # 入店時に「チャージ 0円／この額」を選ぶ（1 人 1 行の「チャージ」明細になり、1 人分ずつ取り消せる）。0 = チャージなし
    charge_amount = models.DecimalField("チャージ料（1人あたり）", max_digits=12, decimal_places=2, default=Decimal("0"))
    tax_rate = models.DecimalField("税率(%)", max_digits=5, decimal_places=2, default=Decimal("10.00"))
    is_active = models.BooleanField("販売中", default=True)
    sort_order = models.PositiveIntegerField(default=0)
    note = models.CharField(max_length=200, blank=True)
    # 入店時の入口の区分（セット構成。例: 男性セット・店内フード・出前。店舗が自由に決める。空 = 区分なし）
    kind = models.CharField("入店時の区分", max_length=30, blank=True, default="")
    # このセットが入った伝票はサービス料（TAX）をかけない（消費税はかける）。例: ガールズバーの店のバー料金のセット。
    # 入店時にセットの記録（CourseEntry.no_service_charge）へ写すので、あとで変えても営業中・過去の伝票は変わらない
    no_service_charge = models.BooleanField("サービス料をかけない", default=False)

    class Meta:
        ordering = ["store_id", "sort_order", "id"]
        indexes = [models.Index(fields=["store", "is_active"])]

    @property
    def is_unlimited(self) -> bool:
        return self.duration_minutes is None

    def __str__(self) -> str:
        return self.name


class CourseExtensionOption(TimestampedModel):
    """
    延長の候補（30 分・60 分 など）。コースに 1 件も無ければ、Course.extension_price・extension_minutes を 1 件の候補として扱う。
    料金は延長した時点の値を明細に保存する（ここを変えても過去の明細は変わらない）。
    """

    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="extension_options")
    minutes = models.PositiveIntegerField("延長する分数")
    price = models.DecimalField("延長料金", max_digits=12, decimal_places=2)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["course_id", "sort_order", "minutes", "id"]


class CategoryKind(models.TextChoices):
    DRINK = "drink", "ドリンク"
    CAST_DRINK = "cast_drink", "キャストドリンク"
    BOTTLE = "bottle", "ボトル"
    SHOT = "shot", "ショット"
    FOOD = "food", "フード"
    OTHER = "other", "その他"


class Category(TimestampedModel):
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="categories")
    name = models.CharField(max_length=60)
    kind = models.CharField(max_length=20, choices=CategoryKind.choices, default=CategoryKind.DRINK)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["store_id", "sort_order", "id"]

    def __str__(self) -> str:
        return self.name


class StockMode(models.TextChoices):
    NONE = "none", "在庫管理しない"
    BOTTLE = "bottle", "本数管理"
    SHOT = "shot", "ショット販売（容量から理論消費）"


class Product(TimestampedModel):
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="products")
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="products")
    name = models.CharField("商品名", max_length=100)
    # 注文画面で使う短い名前（空 = 商品名をそのまま使う）。伝票の明細には商品名を保存する
    short_name = models.CharField("略称", max_length=30, blank=True, default="")
    price = models.DecimalField("販売価格", max_digits=12, decimal_places=2)
    tax_rate = models.DecimalField("税率(%)", max_digits=5, decimal_places=2, default=Decimal("10.00"))
    is_active = models.BooleanField("販売中", default=True)
    sort_order = models.PositiveIntegerField(default=0)
    # 在庫
    stock_mode = models.CharField(max_length=10, choices=StockMode.choices, default=StockMode.NONE)
    volume_ml = models.DecimalField("1本の容量(ml)", max_digits=8, decimal_places=1, null=True, blank=True)
    shot_ml = models.DecimalField("1杯量(ml)", max_digits=6, decimal_places=1, null=True, blank=True)
    reorder_point = models.DecimalField("発注点（本）", max_digits=10, decimal_places=2, null=True, blank=True)
    min_stock = models.DecimalField("最低在庫（本）", max_digits=10, decimal_places=2, null=True, blank=True)
    cost_price = models.DecimalField("原価（1本あたり・未設定可）", max_digits=12, decimal_places=2, null=True, blank=True)
    is_bottle_keepable = models.BooleanField("ボトルキープ対象", default=False)
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["store_id", "category__sort_order", "sort_order", "id"]
        indexes = [models.Index(fields=["store", "is_active"])]

    def __str__(self) -> str:
        return self.name

    def shots_per_bottle(self) -> Decimal | None:
        if self.stock_mode == StockMode.SHOT and self.volume_ml and self.shot_ml:
            return (self.volume_ml / self.shot_ml)
        return None


class Table(TimestampedModel):
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="tables")
    name = models.CharField("卓名", max_length=30)
    capacity = models.PositiveSmallIntegerField("定員", default=4)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    # ホールの卓カードの色（空 = 既定の色。"#RRGGBB"）と、営業枠の区分（BOX・カウンター・出前 など。店舗が自由に決める。空 = 区分なし）
    color = models.CharField("卓の色", max_length=9, blank=True, default="")
    kind = models.CharField("営業枠の区分", max_length=30, blank=True, default="")

    class Meta:
        ordering = ["store_id", "sort_order", "id"]
        constraints = [models.UniqueConstraint(fields=["store", "name"], name="uniq_table_name_per_store")]

    def __str__(self) -> str:
        return self.name
