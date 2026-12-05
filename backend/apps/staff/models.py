"""
従業員・配属・時給・バック設定・勤怠・支払い。

- Employee は会社に所属（1人1レコード）。店舗配属は EmployeeStoreAssignment で分ける。
- ログインアカウント(User)は任意で紐付ける（在籍情報とは分離）。
- 時給・バック設定は適用開始日付きの履歴として保存し、過去の確定済み集計は変えない。
"""
from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.db import models

from apps.core.models import BackConfirmTiming, Company, RoundingMode, Store, StoreRole, TimestampedModel


class Employee(TimestampedModel):
    company = models.ForeignKey(Company, on_delete=models.PROTECT, related_name="employees")
    user = models.OneToOneField(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="employee")
    full_name = models.CharField("氏名", max_length=80)
    display_name = models.CharField("表示名（源氏名など）", max_length=60)
    hired_on = models.DateField("入店日", null=True, blank=True)
    left_on = models.DateField("退職日", null=True, blank=True)
    is_active = models.BooleanField("在籍中", default=True)
    note = models.TextField(blank=True)

    class Meta:
        ordering = ["company_id", "display_name", "id"]
        indexes = [models.Index(fields=["company", "is_active"])]

    def __str__(self) -> str:
        return self.display_name


class EmployeeRole(models.TextChoices):
    """
    店舗での役割（従業員の配属）。ログインの店舗権限（core.StoreRole）と同じ値に「オーナー」を足したもの。
    オーナーは配属だけにある役割で、どの会社でも選べる（店舗ごとの設定ではない）:
    出勤・退勤を記録せず、バックも付かない（roles.py）。ログインの店舗権限は店舗管理者と同じにする。
    """
    MANAGER = StoreRole.MANAGER.value, StoreRole.MANAGER.label
    STAFF = StoreRole.STAFF.value, StoreRole.STAFF.label
    CAST = StoreRole.CAST.value, StoreRole.CAST.label
    OWNER = "owner", "オーナー"


class EmployeeStoreAssignment(TimestampedModel):
    """店舗配属。複数店舗勤務でも Employee は1つ。"""

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="assignments")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="employee_assignments")
    role = models.CharField(max_length=20, choices=EmployeeRole.choices, default=EmployeeRole.CAST)
    is_active = models.BooleanField(default=True)
    started_on = models.DateField(null=True, blank=True)
    ended_on = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["employee", "store"], name="uniq_employee_store_assignment")]
        indexes = [models.Index(fields=["store", "is_active"])]


class WageSetting(TimestampedModel):
    """時給設定（店舗別・個人別・適用開始日付き）。"""

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="wage_settings")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="wage_settings")
    hourly_wage = models.DecimalField("時給", max_digits=10, decimal_places=2)
    # ドライバーの「送り 1 件いくら」。0 = 送りの報酬なし（勤怠で送り件数を入れても報酬にしない）。時給と同じく適用開始日で切り替える
    per_send_amount = models.DecimalField("送り 1 件の額", max_digits=10, decimal_places=2, default=Decimal("0"))
    effective_from = models.DateField("適用開始日")
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-effective_from", "-id"]
        indexes = [models.Index(fields=["store", "employee", "effective_from"])]


class BackTargetType(models.TextChoices):
    ALL_PRODUCTS = "all_products", "全商品"
    CATEGORY_KIND = "category_kind", "カテゴリ種別（ドリンク／ボトル等）"
    CATEGORY = "category", "カテゴリ"
    PRODUCT = "product", "商品"
    NOMINATION = "nomination", "本指名"
    JOUNAI = "jounai", "場内指名"
    YOBI = "yobi", "呼び"
    DOUHAN = "douhan", "同伴"
    # 会計に対するバック（会計の何%）。会計の確定時に、その種類の明細の対象の人に付く。
    # 本指名・場内指名・呼びは「呼び売上バック」（BackEntry.kind = yobi_subtotal）、同伴は「同伴売上バック」（douhan_subtotal）として集計する
    NOMINATION_SUBTOTAL = "nomination_subtotal", "本指名のある会計"
    JOUNAI_SUBTOTAL = "jounai_subtotal", "場内指名のある会計"
    YOBI_SUBTOTAL = "yobi_subtotal", "呼びのある会計"
    DOUHAN_SUBTOTAL = "douhan_subtotal", "同伴のある会計"
    # 席移動・キャッチ（卓詳細で名前を選んで付ける）。会計の%は「席移動バック」（seat_move_subtotal）・「キャッチバック」（catch_subtotal）として
    # ほかのバックとは別に付く（同じ人に本指名のバックがあっても上乗せ）
    SEAT_MOVE = "seat_move", "席移動"
    CATCH = "catch", "キャッチ"
    SEAT_MOVE_SUBTOTAL = "seat_move_subtotal", "席移動のある会計"
    CATCH_SUBTOTAL = "catch_subtotal", "キャッチのある会計"


class BackCalcType(models.TextChoices):
    FIXED = "fixed", "固定額"
    PERCENT = "percent", "割合(%)"


class BackBasis(models.TextChoices):
    TAX_INCLUDED = "tax_included", "税込金額"
    TAX_EXCLUDED = "tax_excluded", "税抜金額"


class SubtotalBackBasis(models.TextChoices):
    """会計に対するバック（呼び売上バック・同伴売上バック）の基準額。"""
    SUBTOTAL = "subtotal", "会計全体（TAX・サービス料の前）"
    SET_EXTENSION = "set_extension", "セット料金＋延長だけ"
    TOTAL = "total", "会計全体（TAX・サービス料込みの請求額）"


class SubtotalBackSplit(models.TextChoices):
    """
    1 つの会計に対象のキャストが複数いるときの分け方。
    half_each はダブル指名など: 2 人以上なら会計の半分を基準額にして、それぞれの % をかける（3 人でも半分ずつ。1 人なら全額）。
    """
    EQUAL = "equal", "人数で均等に割る"
    HALF_EACH = "half_each", "それぞれに半分"
    FULL_EACH = "full_each", "それぞれに全額"


class BackRule(TimestampedModel):
    """
    バック設定。employee が null なら店舗共通ルール、指定ありなら個人別ルール。
    優先順位: 個人別 > 共通、対象の具体性: 商品 > カテゴリ > カテゴリ種別 > 全商品。
    """

    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="back_rules")
    employee = models.ForeignKey(Employee, null=True, blank=True, on_delete=models.CASCADE, related_name="back_rules")
    name = models.CharField(max_length=80)
    target_type = models.CharField(max_length=20, choices=BackTargetType.choices)
    category_kind = models.CharField(max_length=20, blank=True)
    category = models.ForeignKey("catalog.Category", null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    product = models.ForeignKey("catalog.Product", null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    calc_type = models.CharField(max_length=10, choices=BackCalcType.choices)
    value = models.DecimalField("固定額(円) または 割合(%)", max_digits=10, decimal_places=2)
    basis = models.CharField(max_length=20, choices=BackBasis.choices, default=BackBasis.TAX_INCLUDED)
    include_discount = models.BooleanField("値引きを反映する（伝票の値引き割合を按分）", default=True)
    include_service_charge = models.BooleanField("サービス料を含める", default=False)
    rounding = models.CharField(max_length=10, choices=RoundingMode.choices, default=RoundingMode.FLOOR)
    # 対象が「〜のある会計」（*_subtotal）のときだけ使う（ほかの対象では無視）
    subtotal_basis = models.CharField("基準額", max_length=20, choices=SubtotalBackBasis.choices, default=SubtotalBackBasis.SUBTOTAL)
    split_mode = models.CharField("複数人のときの分け方", max_length=20, choices=SubtotalBackSplit.choices, default=SubtotalBackSplit.EQUAL)
    confirm_timing = models.CharField(max_length=20, choices=BackConfirmTiming.choices, default=BackConfirmTiming.CHECKOUT)
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["store_id", "-effective_from", "-id"]
        indexes = [models.Index(fields=["store", "is_active", "effective_from"])]

    def specificity(self) -> int:
        return {
            BackTargetType.PRODUCT: 4,
            BackTargetType.CATEGORY: 3,
            BackTargetType.CATEGORY_KIND: 2,
            BackTargetType.ALL_PRODUCTS: 1,
            BackTargetType.NOMINATION: 4,
            BackTargetType.JOUNAI: 4,
            BackTargetType.YOBI: 4,
            BackTargetType.NOMINATION_SUBTOTAL: 4,
            BackTargetType.JOUNAI_SUBTOTAL: 4,
            BackTargetType.YOBI_SUBTOTAL: 4,
            BackTargetType.DOUHAN_SUBTOTAL: 4,
            BackTargetType.DOUHAN: 4,
            BackTargetType.SEAT_MOVE: 4,
            BackTargetType.CATCH: 4,
            BackTargetType.SEAT_MOVE_SUBTOTAL: 4,
            BackTargetType.CATCH_SUBTOTAL: 4,
        }.get(self.target_type, 0)

    def snapshot(self) -> dict:
        return {
            "rule_id": self.id,
            "name": self.name,
            "employee_specific": self.employee_id is not None,
            "target_type": self.target_type,
            "category_kind": self.category_kind,
            "category_id": self.category_id,
            "product_id": self.product_id,
            "calc_type": self.calc_type,
            "value": str(self.value),
            "basis": self.basis,
            "include_discount": self.include_discount,
            "include_service_charge": self.include_service_charge,
            "rounding": self.rounding,
            "subtotal_basis": self.subtotal_basis,
            "split_mode": self.split_mode,
            "confirm_timing": self.confirm_timing,
            "effective_from": self.effective_from.isoformat(),
        }


class BackEntryStatus(models.TextChoices):
    PENDING = "pending", "未確定"
    CONFIRMED = "confirmed", "確定"
    REVERSED = "reversed", "取消済"


class BackEntry(models.Model):
    """
    バック発生の記録。計算条件をスナップショットで保存し、設定変更の影響を受けない。
    取消は打消しエントリ（amount が負、reversal_of に元を設定）で履歴を残す。
    """

    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="back_entries")
    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="back_entries")
    visit = models.ForeignKey("sales.Visit", null=True, blank=True, on_delete=models.SET_NULL, related_name="back_entries")
    order_line = models.ForeignKey("sales.OrderLine", null=True, blank=True, on_delete=models.SET_NULL, related_name="back_entries")
    checkout = models.ForeignKey("sales.Checkout", null=True, blank=True, on_delete=models.SET_NULL, related_name="back_entries")
    kind = models.CharField(max_length=20, default="product")  # product / nomination / douhan / adjustment
    business_date = models.DateField()
    basis_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    share_percent = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal("100"))
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    rule = models.ForeignKey(BackRule, null=True, blank=True, on_delete=models.SET_NULL, related_name="entries")
    rule_snapshot = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=BackEntryStatus.choices, default=BackEntryStatus.PENDING)
    confirm_timing = models.CharField(max_length=20, default=BackConfirmTiming.CHECKOUT)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    reversal_of = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="reversals")
    reason = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]
        indexes = [
            models.Index(fields=["store", "business_date"]),
            models.Index(fields=["store", "employee", "business_date"]),
            models.Index(fields=["store", "status"]),
        ]


class Shift(TimestampedModel):
    """勤怠（出勤〜退勤）。日付をまたぐ勤務も business_date で営業日に紐付ける。"""

    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="shifts")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="shifts")
    business_date = models.DateField()
    clock_in = models.DateTimeField()
    clock_out = models.DateTimeField(null=True, blank=True)
    # ドライバーの送りの件数（退勤のとき・勤怠の修正で入れる）。報酬 = 件数 × その営業日に有効な WageSetting.per_send_amount
    send_count = models.PositiveSmallIntegerField("送り件数", default=0)
    # 時給の計算で出勤・退勤の時刻をそろえる単位（分）と、そろえ方（ceil = 切り上げ / floor = 切り捨て）。
    # 勤務を登録した時点の店舗設定を保存する（下の save）。店舗設定を変えても、退勤済みの勤務の計算は変わらない
    # （勤務中の勤務だけ、設定を変えたときに新しい値にそろえる: apply_pay_rule_to_open_shifts）。
    # null = そろえない（分単位。この項目ができる前の勤務もこれ）。計算は payroll.pay_minutes
    pay_time_unit = models.PositiveSmallIntegerField("時給計算の時刻の単位(分)", null=True, blank=True)
    pay_in_rounding = models.CharField("出勤時刻のそろえ方", max_length=10, blank=True, default="")
    pay_out_rounding = models.CharField("退勤時刻のそろえ方", max_length=10, blank=True, default="")
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-clock_in"]
        indexes = [models.Index(fields=["store", "business_date"]), models.Index(fields=["store", "employee", "business_date"])]

    @property
    def is_open(self) -> bool:
        return self.clock_out is None

    def save(self, *args, **kwargs):
        if self._state.adding and self.pay_time_unit is None:
            self.pay_time_unit, self.pay_in_rounding, self.pay_out_rounding = store_pay_rule(self.store)
        super().save(*args, **kwargs)


def store_pay_rule(store) -> tuple[int, str, str]:
    """店舗設定の時給計算の決まり（時刻の単位・出勤のそろえ方・退勤のそろえ方）。設定が無ければ分単位。"""
    st = getattr(store, "settings", None)
    if st is None:
        return 1, "ceil", "floor"
    return int(st.wage_time_unit or 1), st.wage_clock_in_rounding or "ceil", st.wage_clock_out_rounding or "floor"


def apply_pay_rule_to_open_shifts(store) -> int:
    """店舗設定の時給計算の決まりを変えたとき、勤務中（まだ退勤していない）の勤務を新しい決まりにそろえる。退勤済みは変えない。"""
    unit, rin, rout = store_pay_rule(store)
    return Shift.objects.filter(store=store, clock_out__isnull=True).update(pay_time_unit=unit, pay_in_rounding=rin, pay_out_rounding=rout)


class ShiftBreak(models.Model):
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="breaks")
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["started_at"]


class ShiftCorrection(models.Model):
    """勤怠の修正履歴。"""

    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="corrections")
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    reason = models.CharField(max_length=200)
    corrected_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    corrected_at = models.DateTimeField(auto_now_add=True)


class EmployeePaymentKind(models.TextChoices):
    DAILY = "daily", "日払い"
    ADVANCE = "advance", "前払い"
    SETTLEMENT = "settlement", "締め支払い（残額）"
    OTHER = "other", "その他"


class EmployeePayment(TimestampedModel):
    """
    従業員への実際の支払い記録。支給対象額（計算値）とは区別する。
    レジ現金から支払った場合は cash_movement に関連付け、現金出金と二重に控除しない。
    amount は実際に渡した額（差引支給額）。この支払いで精算した報酬 = amount + withholding_amount + deduction_amount。
    源泉徴収の計算明細は accounting.WithholdingRecord（payment と1対1）に残す。
    """

    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="payments")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="employee_payments")
    kind = models.CharField(max_length=20, choices=EmployeePaymentKind.choices, default=EmployeePaymentKind.DAILY)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    withholding_amount = models.DecimalField("源泉所得税（預り金）", max_digits=12, decimal_places=2, default=Decimal("0"))
    deduction_amount = models.DecimalField("その他控除（厚生費・備品代など）", max_digits=12, decimal_places=2, default=Decimal("0"))
    # この支払いで差し引いた控除の内訳 [{"code","label","calc","value","amount"}]。同じ勤務日の2回目以降の支払いで二重に引かないために使う
    deduction_items = models.JSONField(default=list, blank=True)
    method = models.CharField(max_length=20, default="cash")  # cash(レジ現金) / bank / other
    paid_at = models.DateTimeField()
    business_date = models.DateField()  # 支払った（レジから出した）営業日
    # どの営業日の勤務分か（日払い）。その日のお渡し額と突き合わせて二重払いを防ぐ
    work_date = models.DateField(null=True, blank=True)
    # どの期間の分の締め払いか（月払いの人の「11/1〜11/30 分」を 12/15 に払う、など）。
    # 支払集計は period_end がある支払いを、払った日ではなく period_end の期間に数える（翌月の集計に入れない）
    period_start = models.DateField("締め払いの対象期間（開始）", null=True, blank=True)
    period_end = models.DateField("締め払いの対象期間（終了）", null=True, blank=True)
    pay_period = models.ForeignKey("PayPeriod", null=True, blank=True, on_delete=models.SET_NULL, related_name="payments")
    cash_movement = models.OneToOneField("cash.CashMovement", null=True, blank=True, on_delete=models.SET_NULL, related_name="employee_payment")
    is_voided = models.BooleanField(default=False)
    void_reason = models.CharField(max_length=200, blank=True)
    note = models.CharField(max_length=200, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-paid_at"]
        indexes = [
            models.Index(fields=["store", "business_date"]),
            models.Index(fields=["store", "employee", "business_date"]),
            models.Index(fields=["store", "employee", "work_date"]),
        ]


class PayPeriod(TimestampedModel):
    """締め期間（締め日・支払日）。締め後は明細を固定する。"""

    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="pay_periods")
    start_date = models.DateField()
    end_date = models.DateField()
    pay_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, default="open")  # open / closed
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-start_date"]
        constraints = [models.UniqueConstraint(fields=["store", "start_date", "end_date"], name="uniq_pay_period_range")]


class PayStatement(models.Model):
    """締め時点の個人別明細スナップショット（支給対象額・実支払額・残額）。"""

    pay_period = models.ForeignKey(PayPeriod, on_delete=models.CASCADE, related_name="statements")
    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="pay_statements")
    worked_minutes = models.PositiveIntegerField(default=0)
    wage_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    back_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    gross_amount = models.DecimalField("支給対象額", max_digits=12, decimal_places=2, default=Decimal("0"))
    paid_amount = models.DecimalField("期間内の実支払額", max_digits=12, decimal_places=2, default=Decimal("0"))
    balance_amount = models.DecimalField("残額", max_digits=12, decimal_places=2, default=Decimal("0"))
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["pay_period", "employee"], name="uniq_statement_per_employee")]
