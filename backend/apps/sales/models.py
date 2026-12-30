"""
営業データ: 伝票(Visit)・コース適用(CourseEntry)・明細(OrderLine)・会計(Checkout)・支払い(Payment)・
返金(Refund)・未収(Receivable)・領収書の発行記録(ReceiptIssue)。

金額は取引時点の情報（価格・税率・税込区分）を明細にスナップショットする。
会計済みの伝票・明細は通常操作で直接書き換えない（取消は打消し・履歴で表現する）。
"""
from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.db import models

from apps.core.ids import ensure_unique_public_id, format_public_id, new_public_id
from apps.core.models import Store, TimestampedModel


class VisitStatus(models.TextChoices):
    OPEN = "open", "営業中"
    CLOSED = "closed", "会計済"
    CANCELLED = "cancelled", "取消"


class Visit(TimestampedModel):
    """来店（伝票）。卓に紐付き、複数のコース適用（人・グループ単位）を持つ。"""

    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="visits")
    business_date = models.DateField()
    # 外に見せる伝票 ID（連番にしないランダムな英数字。画面・印刷・CSV・集計に出す）。slip_number は店舗内の通し番号（内部用。画面・印刷には出さない）
    public_id = models.CharField("伝票ID", max_length=16, unique=True, default=new_public_id, editable=False)
    slip_number = models.PositiveIntegerField("伝票番号")
    table = models.ForeignKey("catalog.Table", on_delete=models.PROTECT, related_name="visits")
    status = models.CharField(max_length=20, choices=VisitStatus.choices, default=VisitStatus.OPEN)
    opened_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    guest_count = models.PositiveSmallIntegerField(default=1)
    customer = models.ForeignKey("customers.Customer", null=True, blank=True, on_delete=models.SET_NULL, related_name="visits")
    customer_name = models.CharField("顧客名（任意）", max_length=80, blank=True)
    primary_employee = models.ForeignKey("staff.Employee", null=True, blank=True, on_delete=models.SET_NULL, related_name="primary_visits")
    note = models.CharField(max_length=300, blank=True)
    cancel_reason = models.CharField(max_length=200, blank=True)
    # 「売上・会計履歴」から会計を消して（お客様に全額返す）取消になった伝票。店舗の方針で、取消済みの一覧・削除履歴に出さない
    # （タブレットからの取消を履歴に残す会社で、タブレットから消したときは付けない。apps/sales/void_policy.py）
    hide_from_history = models.BooleanField("取消を履歴に出さない", default=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-opened_at"]
        constraints = [models.UniqueConstraint(fields=["store", "slip_number"], name="uniq_slip_number_per_store")]
        indexes = [
            models.Index(fields=["store", "status"]),
            models.Index(fields=["store", "business_date"]),
            models.Index(fields=["store", "table", "status"]),
        ]

    def __str__(self) -> str:
        return f"伝票 {format_public_id(self.public_id)}"

    def save(self, *args, **kwargs):
        if self._state.adding:
            ensure_unique_public_id(self)
        super().save(*args, **kwargs)


class CourseEntry(TimestampedModel):
    """
    伝票内の人またはグループ単位のコース適用。開始時刻・終了予定を個別に持つ。
    planned_end_at が null なら時間無制限（アラーム対象外）。
    """

    visit = models.ForeignKey(Visit, on_delete=models.CASCADE, related_name="course_entries")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="course_entries")
    label = models.CharField("対象（例: 田中様 / グループA）", max_length=60, blank=True)
    guest_count = models.PositiveSmallIntegerField(default=1)
    course = models.ForeignKey("catalog.Course", on_delete=models.PROTECT, related_name="entries")
    course_name = models.CharField(max_length=80)
    course_price = models.DecimalField(max_digits=12, decimal_places=2)
    extension_price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    extension_minutes = models.PositiveIntegerField(default=60)
    started_at = models.DateTimeField()
    planned_end_at = models.DateTimeField(null=True, blank=True)
    is_unlimited = models.BooleanField(default=False)
    extension_count = models.PositiveSmallIntegerField(default=0)
    ended_at = models.DateTimeField(null=True, blank=True)
    employee = models.ForeignKey("staff.Employee", null=True, blank=True, on_delete=models.SET_NULL, related_name="course_entries")
    is_active = models.BooleanField(default=True)
    # 入店時のセット構成の「サービス料をかけない」（取引時点の値）。外したセット以外に 1 つでもあれば、伝票全体のサービス料を 0 にする
    no_service_charge = models.BooleanField("サービス料をかけない", default=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["store", "is_active", "planned_end_at"])]


class GuestStatus(models.TextChoices):
    PRESENT = "present", "在席"
    LEFT = "left", "退店"


class VisitGuest(TimestampedModel):
    """
    伝票の客の行（お客様 1・お客様 2…）。入店ウィザードで客ごとにキャストと 本指名／場内／同伴 を指定したときに作る。
    客の行が無い伝票（既存の伝票・従来の入店・予約からの入店）は、今までどおり人数（guest_count）だけで動く。
    """

    visit = models.ForeignKey(Visit, on_delete=models.CASCADE, related_name="guests")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="visit_guests")
    seq = models.PositiveSmallIntegerField("伝票内の番号（1 から）")
    label = models.CharField(max_length=60, blank=True)
    course_entry = models.ForeignKey(CourseEntry, null=True, blank=True, on_delete=models.SET_NULL, related_name="guests")
    employee = models.ForeignKey("staff.Employee", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    # 入店時の指定: "" / nomination（本指名）/ jounai（場内指名）/ yobi（呼び）/ douhan（同伴）。料金は fee_line の明細が正
    designation = models.CharField(max_length=20, blank=True, default="")
    fee_line = models.ForeignKey("OrderLine", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    status = models.CharField(max_length=10, choices=GuestStatus.choices, default=GuestStatus.PRESENT)
    joined_at = models.DateTimeField()
    left_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["visit_id", "seq"]
        constraints = [models.UniqueConstraint(fields=["visit", "seq"], name="uniq_guest_seq_per_visit")]
        indexes = [models.Index(fields=["store", "visit", "status"])]


class Tag(TimestampedModel):
    """伝票に付けるタグ（「呼び」など。店舗ごとのマスタ）。顧客の属性とは別物。"""

    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="tags")
    name = models.CharField("タグ名", max_length=30)
    color = models.CharField("色（#RRGGBB。空 = 既定）", max_length=9, blank=True, default="")
    show_on_floor = models.BooleanField("ホールの卓カードに出す", default=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["store_id", "sort_order", "id"]
        constraints = [models.UniqueConstraint(fields=["store", "name"], name="uniq_tag_name_per_store")]

    def __str__(self) -> str:
        return self.name


class VisitTag(models.Model):
    visit = models.ForeignKey(Visit, on_delete=models.CASCADE, related_name="visit_tags")
    tag = models.ForeignKey(Tag, on_delete=models.PROTECT, related_name="visit_tags")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["tag__sort_order", "tag_id"]
        constraints = [models.UniqueConstraint(fields=["visit", "tag"], name="uniq_tag_per_visit")]


class CourseEvent(models.Model):
    """延長・無制限変更・席移動などの操作記録（誰がいつ）。"""

    course_entry = models.ForeignKey(CourseEntry, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=30)  # start / extend / change_unlimited / move_table / end
    performed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    performed_at = models.DateTimeField(auto_now_add=True)
    from_planned_end_at = models.DateTimeField(null=True, blank=True)
    to_planned_end_at = models.DateTimeField(null=True, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["id"]


class LineType(models.TextChoices):
    COURSE_SET = "course_set", "セット"
    EXTENSION = "extension", "延長"
    COURSE_CHANGE = "course_change", "コース変更（無制限へ）"
    NOMINATION = "nomination", "本指名"
    JOUNAI = "jounai", "場内指名"
    YOBI = "yobi", "呼び"
    DOUHAN = "douhan", "同伴"
    PRODUCT = "product", "商品"
    DISCOUNT = "discount", "値引き"
    CHARGE = "charge", "チャージ"  # セット構成のチャージ料（1 人 1 行。チャージカットはこの行の取消）
    # 卓詳細で名前を選んでその子に付ける項目（料金は店舗設定。0 = 料金なし。バックは「指名・同伴」の設定）
    SEAT_MOVE = "seat_move", "席移動"
    CATCH = "catch", "キャッチ"


# 指名・同伴・席移動・キャッチの明細（料金は店舗設定。対象の従業員 1 人をバック対象にする）
FEE_LINE_TYPES = ("nomination", "jounai", "yobi", "douhan", "seat_move", "catch")


class LineStatus(models.TextChoices):
    ACTIVE = "active", "有効"
    CANCELLED = "cancelled", "取消"


class OrderLine(TimestampedModel):
    """伝票明細。価格・税率は登録時点のスナップショット。"""

    visit = models.ForeignKey(Visit, on_delete=models.CASCADE, related_name="lines")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="order_lines")
    line_type = models.CharField(max_length=20, choices=LineType.choices)
    course_entry = models.ForeignKey(CourseEntry, null=True, blank=True, on_delete=models.SET_NULL, related_name="lines")
    product = models.ForeignKey("catalog.Product", null=True, blank=True, on_delete=models.SET_NULL, related_name="order_lines")
    name = models.CharField(max_length=120)
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)
    quantity = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("1"))
    amount = models.DecimalField("金額（単価×数量。値引きは負）", max_digits=12, decimal_places=2)
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2)
    tax_included = models.BooleanField(default=True)
    # 延長明細が延ばした分数（取消で終了予定を戻すのに使う）。null の延長明細（古いデータ）は CourseEntry.extension_minutes を使う
    extension_minutes = models.PositiveIntegerField(null=True, blank=True)
    category_kind = models.CharField(max_length=20, blank=True)
    category_id_snapshot = models.BigIntegerField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=LineStatus.choices, default=LineStatus.ACTIVE)
    cancel_reason = models.CharField(max_length=200, blank=True)
    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    discount_reason = models.CharField(max_length=200, blank=True)
    # 商品の値引き（注文画面で商品を選んで「料金調整（値引き）」）: 1 つあたりの値引き額。unit_price・amount は値引き後の金額なので、
    # バック・サービス料・消費税は値引き後の金額で計算される。理由は discount_reason。0 = 値引きなし。
    # 伝票全体の値引きは、これまでどおり line_type=discount の明細（卓詳細の「値引き」）
    unit_discount = models.DecimalField("1 つあたりの値引き額（商品）", max_digits=12, decimal_places=2, default=Decimal("0"))
    # 会計のあとに付けた呼び・同伴など（付け忘れ用）: そのときの料金（1 回分）。お客様の会計は変えないので unit_price・amount は 0 円。
    # この額はお客様に請求していない印で、「料金の %」のバックの基準にだけ使う（backs.line_basis）。null = ふつうの明細
    uncharged_fee = models.DecimalField("請求していない料金（会計のあとに追加）", max_digits=12, decimal_places=2, null=True, blank=True)
    checkout = models.ForeignKey("Checkout", null=True, blank=True, on_delete=models.SET_NULL, related_name="lines")
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["store", "visit", "status"]), models.Index(fields=["store", "product"])]


class OrderLineBackTarget(models.Model):
    """明細のバック対象従業員（複数可）。share_type=percent なら合計100%を検証する。"""

    order_line = models.ForeignKey(OrderLine, on_delete=models.CASCADE, related_name="back_targets")
    employee = models.ForeignKey("staff.Employee", on_delete=models.PROTECT, related_name="+")
    share_type = models.CharField(max_length=10, default="percent")  # percent / fixed
    share_value = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("100"))

    class Meta:
        constraints = [models.UniqueConstraint(fields=["order_line", "employee"], name="uniq_back_target_per_line")]


class CheckoutStatus(models.TextChoices):
    CONFIRMED = "confirmed", "確定"
    VOIDED = "voided", "取消"


class Checkout(TimestampedModel):
    """
    会計。伝票全体(kind=full)または一部明細(kind=partial: 分割・個別会計)。
    金額内訳は確定時に計算して保存し、以後は再計算しない（手書き領収書の転記はこの値を参照する）。
    """

    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="checkouts")
    visit = models.ForeignKey(Visit, on_delete=models.PROTECT, related_name="checkouts")
    # 外に見せる会計 ID（連番にしないランダムな英数字）。number は店舗内の通し番号（内部用）
    public_id = models.CharField("会計ID", max_length=16, unique=True, default=new_public_id, editable=False)
    number = models.PositiveIntegerField("会計番号")
    kind = models.CharField(max_length=10, default="full")  # full / partial
    status = models.CharField(max_length=20, choices=CheckoutStatus.choices, default=CheckoutStatus.CONFIRMED)
    business_date = models.DateField()
    confirmed_at = models.DateTimeField()
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    # 内訳スナップショット
    subtotal = models.DecimalField("明細合計（値引き前）", max_digits=12, decimal_places=2)
    discount_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    service_charge = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    tax_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    tax_breakdown = models.JSONField(default=list, blank=True)  # [{rate, taxable_excl, tax, total_incl}]
    total_before_rounding = models.DecimalField(max_digits=12, decimal_places=2)
    rounding_adjustment = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    total = models.DecimalField("請求額（税込）", max_digits=12, decimal_places=2)
    total_excl_tax = models.DecimalField("税抜金額", max_digits=12, decimal_places=2)
    # カード払いの手数料（total に含む。total_before_rounding + rounding_adjustment + card_fee = total）。料率・外したかは settings_snapshot
    card_fee = models.DecimalField("カード払いの手数料", max_digits=12, decimal_places=2, default=Decimal("0"))
    breakdown = models.JSONField(default=dict, blank=True)  # セット/延長/商品/指名/同伴/値引き の内訳
    settings_snapshot = models.JSONField(default=dict, blank=True)
    void_reason = models.CharField(max_length=200, blank=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-confirmed_at"]
        constraints = [models.UniqueConstraint(fields=["store", "number"], name="uniq_checkout_number_per_store")]
        indexes = [models.Index(fields=["store", "business_date"]), models.Index(fields=["store", "status"])]

    def __str__(self) -> str:
        return f"会計 {format_public_id(self.public_id)}"

    def save(self, *args, **kwargs):
        if self._state.adding:
            ensure_unique_public_id(self)
        super().save(*args, **kwargs)

    @property
    def paid_total(self) -> Decimal:
        return sum((p.amount for p in self.payments.filter(status="valid")), Decimal("0"))


class PaymentMethod(models.TextChoices):
    CASH = "cash", "現金"
    CARD = "card", "カード"
    RECEIVABLE = "receivable", "ツケ・未収"


class Payment(TimestampedModel):
    """支払い記録。カードは既存端末で決済後にスタッフが記録する（カード番号は保存しない）。"""

    checkout = models.ForeignKey(Checkout, on_delete=models.CASCADE, related_name="payments")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="payments")
    business_date = models.DateField()
    method = models.CharField(max_length=20, choices=PaymentMethod.choices)
    amount = models.DecimalField("充当額", max_digits=12, decimal_places=2)
    tendered = models.DecimalField("預り額（現金）", max_digits=12, decimal_places=2, null=True, blank=True)
    change_amount = models.DecimalField("釣銭", max_digits=12, decimal_places=2, default=Decimal("0"))
    paid_at = models.DateTimeField()
    status = models.CharField(max_length=20, default="valid")  # valid / refunded / voided
    card_reference = models.CharField("端末の伝票番号など（任意）", max_length=60, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["store", "business_date", "method"])]


class Refund(TimestampedModel):
    """返金（会計取消に伴う返金、または一部返金）。元の会計・支払いに関連付ける。"""

    checkout = models.ForeignKey(Checkout, on_delete=models.PROTECT, related_name="refunds")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="refunds")
    payment = models.ForeignKey(Payment, null=True, blank=True, on_delete=models.SET_NULL, related_name="refunds")
    business_date = models.DateField()
    method = models.CharField(max_length=20, choices=PaymentMethod.choices)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    reason = models.CharField(max_length=200)
    refunded_at = models.DateTimeField()
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    # カードの場合、決済端末側の取消・返金はアプリとは別操作。端末側で実施したかをスタッフが記録する。
    terminal_refund_done = models.BooleanField(default=False)
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-refunded_at"]
        indexes = [models.Index(fields=["store", "business_date"])]


class Receivable(TimestampedModel):
    """ツケ・未収。回収時は売上として二重計上しない（ReceivableCollection で記録）。"""

    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="receivables")
    checkout = models.ForeignKey(Checkout, on_delete=models.PROTECT, related_name="receivables")
    payment = models.OneToOneField(Payment, on_delete=models.PROTECT, related_name="receivable")
    customer = models.ForeignKey("customers.Customer", null=True, blank=True, on_delete=models.SET_NULL, related_name="receivables")
    debtor_name = models.CharField(max_length=80, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    collected_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    status = models.CharField(max_length=20, default="open")  # open / collected / written_off
    business_date = models.DateField()
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-id"]
        indexes = [models.Index(fields=["store", "status"])]


class ReceivableCollection(TimestampedModel):
    receivable = models.ForeignKey(Receivable, on_delete=models.PROTECT, related_name="collections")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="receivable_collections")
    business_date = models.DateField()
    method = models.CharField(max_length=20, default="cash")  # cash / card
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    collected_at = models.DateTimeField()
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-collected_at"]
        indexes = [models.Index(fields=["store", "business_date"])]


class ReceiptIssueMethod(models.TextChoices):
    HANDWRITTEN = "handwritten", "手書き"
    PRINTED = "printed", "印刷"


class ReceiptIssue(TimestampedModel):
    """
    領収書を発行した記録（会計ごと、渡すたびに 1 行）。「もらっていない」と言われたときに、いつ・誰が・いくらで出したかを確かめるためのもの。
    金額は発行した時点の領収額（現金＋カード。未収は含めない）を保存する。2 回目からは reissue=True（領収書に「再発行」と書く）。
    記録の取消は行を消さずに cancelled_at を入れる（会計そのものを取り消すと、会計と一緒に消える。操作履歴には残る）。
    """

    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="receipt_issues")
    checkout = models.ForeignKey(Checkout, on_delete=models.CASCADE, related_name="receipt_issues")
    method = models.CharField(max_length=20, choices=ReceiptIssueMethod.choices, default=ReceiptIssueMethod.HANDWRITTEN)
    amount = models.DecimalField("領収額", max_digits=12, decimal_places=2)
    addressee = models.CharField("宛名", max_length=60, blank=True)
    proviso = models.CharField("但し書き", max_length=40, blank=True)
    reissue = models.BooleanField("再発行", default=False)
    # 1 回の発行で何枚に分けたか（人数で割るなど。amount は全部の合計）と、日付を空けて出したか（領収書の日付は手書き。発行した日時は issued_at）
    split_count = models.PositiveSmallIntegerField("分けた枚数", default=1)
    date_blank = models.BooleanField("日付なし", default=False)
    issued_at = models.DateTimeField()
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["issued_at", "id"]
        indexes = [models.Index(fields=["store", "checkout"])]
