"""
勤務・バックに基づく支払集計（給与の法定控除・割増賃金は未対応。正式な給与計算ではない）。

- 支給対象額 = 時給 × 勤務時間（休憩除く、円未満切り捨て） + 送り件数 × 送り 1 件の額 + 確定バック
  時給を計算する勤務時間（pay_minutes）は、店舗設定「時給の計算」の単位（分単位・5 分・15 分など）で出勤・退勤の時刻をそろえてから出す
  （出勤 20:03 → 20:15、退勤 1:10 → 1:00 など。そろえ方は出勤・退勤それぞれ切り上げ／切り捨て）。勤務を登録した時点の設定を Shift に保存して使う。
  画面に出す勤務時間（shift_minutes）は、記録した時刻のままの分数。
- 実支払額 = 期間内の EmployeePayment（日払い・前払い・締め支払い）の合計（取消分を除く）
  締め払いの対象期間（period_end）がある支払いは、払った日ではなく period_end の期間に数える
- 精算済み = 実支払額 + 源泉所得税（預り金）+ その他控除
- 残額 = 支給対象額 - 精算済み
時給・送り 1 件の額は勤務日（営業日）時点で有効な WageSetting を使う。締め後は PayStatement に固定する。
ホステス報酬の源泉徴収は accounting.services（日払いの「お渡し」で計算・記録）。
月払いの人（契約の支払方法が月払い）は日払いの対象にしない（お渡しの画面・レジ締めの「未渡し」に出さない）。
店舗設定「日払いの額をその日に決める」（StoreSettings.daily_pay_custom）の店舗は、日払いをその日に決めた額で渡す
（お渡し待ちにしない。月の残りの範囲で渡し、月末の残りは翌月に締め払い。計算は custom_pay.py）。
"""
from __future__ import annotations

import calendar
from datetime import date
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from apps.core.business_date import align_to_unit, store_tz
from apps.core.money import D, ZERO, round_yen

from .models import BackEntry, BackEntryStatus, EmployeePayment, PayStatement, Shift, WageSetting


def _wage_setting(employee, store, on_date: date) -> WageSetting | None:
    return WageSetting.objects.filter(employee=employee, store=store, effective_from__lte=on_date).order_by("-effective_from", "-id").first()


def wage_for(employee, store, on_date: date) -> Decimal | None:
    ws = _wage_setting(employee, store, on_date)
    return D(ws.hourly_wage) if ws else None


def send_rate_for(employee, store, on_date: date) -> Decimal | None:
    """送り 1 件の額（その日に有効な設定）。0・未設定なら None（送りの報酬がない人）。"""
    ws = _wage_setting(employee, store, on_date)
    return D(ws.per_send_amount) if ws is not None and ws.per_send_amount > 0 else None


def shift_minutes(shift: Shift, now=None) -> int:
    end = shift.clock_out or now or timezone.now()
    total = int((end - shift.clock_in).total_seconds() // 60)
    for b in shift.breaks.all():
        b_end = b.ended_at or end
        total -= int((b_end - b.started_at).total_seconds() // 60)
    return max(total, 0)


def pay_minutes(shift: Shift, now=None, *, tz=None, actual: int | None = None) -> int:
    """
    時給を計算する勤務時間（分）。勤務に保存した単位（pay_time_unit）で出勤・退勤の時刻をそろえてから、休憩を引く。
    単位が 1 分（または未設定 = 以前の勤務）なら、記録した時刻のままの勤務時間（shift_minutes。actual を渡せばそれ）。
    勤務中は、いまの時刻を退勤と同じそろえ方でそろえる。休憩は記録した分数のまま引く。
    tz: 店舗の時刻（渡さなければ勤務の店舗から読む）。
    """
    unit = int(shift.pay_time_unit or 1)
    if unit <= 1:
        return actual if actual is not None else shift_minutes(shift, now)
    tz = tz or store_tz(shift.store)
    end = shift.clock_out or now or timezone.now()
    start_at = align_to_unit(shift.clock_in, unit, shift.pay_in_rounding or "ceil", tz)
    end_at = align_to_unit(end, unit, shift.pay_out_rounding or "floor", tz)
    total = int((end_at - start_at).total_seconds() // 60)
    for b in shift.breaks.all():
        b_end = b.ended_at or end
        total -= int((b_end - b.started_at).total_seconds() // 60)
    return max(total, 0)


def shift_wage(shift: Shift, minutes: int) -> tuple[Decimal | None, Decimal]:
    wage = wage_for(shift.employee, shift.store, shift.business_date)
    if wage is None:
        return None, ZERO
    return wage, round_yen(wage * Decimal(minutes) / Decimal(60), "floor")


_UNSET = object()


def _wage_lookup(employee, store):
    """
    時給設定を 1 回だけ読んで、日付 → その日に有効な設定 を返す関数（_wage_setting と同じ決め方）。
    1 か月分の勤務をまとめて計算するとき（compute_statement）に、勤務ごとに読み直さないために使う。
    """
    rows = list(WageSetting.objects.filter(employee=employee, store=store).order_by("-effective_from", "-id"))
    return lambda on_date: next((w for w in rows if w.effective_from <= on_date), None)


def shift_pay(shift: Shift, minutes: int, ws=_UNSET, *, tz=None) -> dict:
    """
    1 回の勤務の報酬（バックを除く）。時給分と送りの分を分けて返す。
      wage: 時給（未設定なら None）、amount: 時給分、send_rate: 送り 1 件の額（0 = なし）、send_count: 送り件数、send_amount: 送りの分
      pay_minutes: 時給を計算した勤務時間（分）。出勤・退勤の時刻をそろえる店舗では、記録した時刻のままの minutes と違うことがある
    送り件数が入っていても、送り 1 件の額が 0 の人は 0 円（send_count はそのまま返す）。
    minutes: 記録した時刻のままの勤務時間（shift_minutes）。
    ws: その営業日に有効な時給設定を呼び出し側が渡すとき（_wage_lookup）。渡さなければここで読む。tz: 店舗の時刻（pay_minutes に渡す）。
    """
    if ws is _UNSET:
        ws = _wage_setting(shift.employee, shift.store, shift.business_date)
    wage = D(ws.hourly_wage) if ws is not None else None
    paid = pay_minutes(shift, tz=tz, actual=minutes)
    amount = round_yen(wage * Decimal(paid) / Decimal(60), "floor") if wage is not None else ZERO
    rate = D(ws.per_send_amount) if ws is not None else ZERO
    count = int(shift.send_count or 0)
    return {"wage": wage, "amount": amount, "send_rate": rate, "send_count": count, "send_amount": rate * count if rate > 0 else ZERO,
            "pay_minutes": paid}


def back_total(store, employee, start: date, end: date) -> Decimal:
    agg = BackEntry.objects.filter(
        store=store, employee=employee, business_date__gte=start, business_date__lte=end, status=BackEntryStatus.CONFIRMED
    ).aggregate(s=Sum("amount"))
    return agg["s"] or ZERO


def payments_in_range_q(start: date, end: date) -> Q:
    """
    支払集計の期間に数える支払い。締め払いの対象期間（period_end）がある支払いは period_end の日、ない支払いは払った営業日で数える
    （月払いの人の 11 月分を 12/15 に払っても、11 月の残額が 0 になり、12 月の集計には入らない）。
    """
    return Q(period_end__isnull=True, business_date__gte=start, business_date__lte=end) | Q(period_end__isnull=False, period_end__gte=start, period_end__lte=end)


def payment_counted_on(p: EmployeePayment) -> date:
    """その支払いを支払集計で数える日（payments_in_range_q と同じ決め方）。"""
    return p.period_end or p.business_date


def _payments_qs(store, employee, start: date, end: date, pay_period=None):
    qs = EmployeePayment.objects.filter(store=store, employee=employee, is_voided=False)
    q = payments_in_range_q(start, end)
    if pay_period is not None:
        q |= Q(pay_period=pay_period)
    return qs.filter(q)


def payments_total(store, employee, start: date, end: date, pay_period=None) -> Decimal:
    return _payments_qs(store, employee, start, end, pay_period).aggregate(s=Sum("amount"))["s"] or ZERO


# 月払い（月末締め）の支払方法。日払いの対象にせず、月末に未払金を立てる（accounting.journals）
MONTHLY_METHODS = ("monthly_cash", "monthly_bank")
PAYMENT_METHOD_LABELS = {
    "daily_cash": "日払い（レジ現金）",
    "monthly_cash": "月払い（月末締め・レジ現金）",
    "monthly_bank": "月払い（月末締め・振込）",
    "mixed": "日払い＋締め払い",
    "other": "その他",
}


def _store_settings(store):
    try:
        return store.settings
    except Exception:
        return None


def custom_daily_pay(store) -> bool:
    """店舗設定「日払いの額をその日に決める」（既定はオフ = その日の全額を渡す）。"""
    s = _store_settings(store)
    return bool(s and s.daily_pay_custom)


CUSTOM_PAY_LABEL = "日払い（その日に額を決める・残りは月末締め）"


def pay_plan(employee, on_date: date, store=None) -> dict:
    """
    その日に有効な契約の支払方法。
      method: daily_cash / monthly_cash / monthly_bank / mixed / other / ""（契約なし）
      daily_fixed: 日払い＋締め払いの人の、1日に日払いで渡す額（手渡し額）。それ以外は None（その日の全額を渡す）
      monthly: 月払い（日払いでは渡さず、締めで渡す）
      custom: 店舗設定「日払いの額をその日に決める」の対象（store を渡したときだけ見る）。その日は決めた額だけ渡し、
              残りは月末に締めて翌月に渡す。契約で月払い・1日の日払いの額を決めている人は契約のまま（対象にしない）
      kind: monthly / daily_settlement / daily_custom / daily
    """
    from apps.accounting.compensation import contract_for

    c = contract_for(employee, on_date)
    method = c.payment_method if c is not None else ""
    fixed = D(c.daily_pay_amount) if c is not None and method == "mixed" and c.daily_pay_amount and c.daily_pay_amount > 0 else None
    label = PAYMENT_METHOD_LABELS.get(method, "契約なし" if not method else method)
    if fixed is not None:
        label = f"{label}（1日 ¥{fixed:,.0f}）"
    monthly = method in MONTHLY_METHODS
    custom = store is not None and not monthly and fixed is None and custom_daily_pay(store)
    if custom:
        label = CUSTOM_PAY_LABEL
    kind = "monthly" if monthly else "daily_settlement" if fixed is not None else "daily_custom" if custom else "daily"
    return {"method": method, "label": label, "daily_fixed": fixed, "monthly": monthly, "custom": custom, "kind": kind}


def is_monthly(employee, on_date: date) -> bool:
    return pay_plan(employee, on_date)["monthly"]


def month_range(any_day: date) -> tuple[date, date]:
    return any_day.replace(day=1), any_day.replace(day=calendar.monthrange(any_day.year, any_day.month)[1])


def compute_statement(store, employee, start: date, end: date, pay_period=None) -> dict:
    shifts = Shift.objects.filter(store=store, employee=employee, business_date__gte=start, business_date__lte=end).prefetch_related("breaks").order_by("clock_in")
    rows = []
    total_minutes = 0
    total_pay_minutes = 0
    wage_amount = ZERO
    send_count = 0
    send_amount = ZERO
    missing_wage = False
    days = set()
    wage_at = _wage_lookup(employee, store)
    tz = store_tz(store)
    for s in shifts:
        minutes = shift_minutes(s)
        p = shift_pay(s, minutes, wage_at(s.business_date), tz=tz)
        if p["wage"] is None:
            missing_wage = True
        total_minutes += minutes
        total_pay_minutes += p["pay_minutes"]
        wage_amount += p["amount"]
        send_count += p["send_count"]
        send_amount += p["send_amount"]
        days.add(s.business_date)
        rows.append({
            "shift_id": s.id, "business_date": s.business_date.isoformat(), "clock_in": s.clock_in.isoformat(),
            "clock_out": s.clock_out.isoformat() if s.clock_out else None, "minutes": minutes, "pay_minutes": p["pay_minutes"],
            "hourly_wage": str(p["wage"]) if p["wage"] is not None else None, "amount": str(p["amount"]), "open": s.clock_out is None,
            "send_count": p["send_count"], "send_rate": str(p["send_rate"]) if p["send_rate"] > 0 else None, "send_amount": str(p["send_amount"]),
        })
    backs = back_total(store, employee, start, end)
    agg = _payments_qs(store, employee, start, end, pay_period).aggregate(p=Sum("amount"), w=Sum("withholding_amount"), d=Sum("deduction_amount"))
    paid = agg["p"] or ZERO
    withheld = agg["w"] or ZERO
    deducted = agg["d"] or ZERO
    gross = wage_amount + send_amount + backs
    plan = pay_plan(employee, end, store)
    return {
        "employee_id": employee.id,
        "employee_name": employee.display_name,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        # 支払方法（期間の最終日に有効な契約）。日払い＋締め払い・月払い・その日に額を決める日払いの人は、残額 = 締めで渡す額
        "payment_method": plan["method"],
        "payment_method_label": plan["label"],
        "pay_plan": plan["kind"],
        "monthly": plan["monthly"],
        "daily_fixed_amount": str(plan["daily_fixed"]) if plan["daily_fixed"] is not None else None,
        "worked_minutes": total_minutes,
        # 時給を計算した勤務時間（出勤・退勤の時刻をそろえる店舗では worked_minutes と違う）
        "pay_minutes": total_pay_minutes,
        "worked_days": len(days),
        "wage_amount": str(wage_amount),
        "send_count": send_count,
        "send_amount": str(send_amount),
        "back_amount": str(backs),
        "gross_amount": str(gross),
        "paid_amount": str(paid),
        "withheld_amount": str(withheld),
        "deducted_amount": str(deducted),
        "balance_amount": str(gross - paid - withheld - deducted),
        "missing_wage_setting": missing_wage,
        "shifts": rows,
        "notice": "勤務・送り・バックに基づく支払集計です。残額 = 支給対象額 − 渡した額（日払い・締め払いなど）− 源泉所得税 − その他控除。"
                  "ホステス報酬の源泉所得税は日払いのお渡し時に計算した額を表示します。給与の所得税・社会保険・割増賃金などの法定控除は含みません。",
    }


def statement_days(store, employee, start: date, end: date) -> dict:
    """
    支払集計の日ごとの内訳（その日の報酬・渡した額と、期間の初日からの累計・残り）。合計は compute_statement と一致する。
      報酬 = その営業日の時給分＋送り＋確定バック。渡した額 = その日に数える支払い（payment_counted_on。締め払いは対象期間の最終日）。
      残り = 報酬の累計 − 精算済みの累計（渡した額＋源泉所得税＋その他控除）。
    何もなかった日は出さない。
    """
    stmt = compute_statement(store, employee, start, end)
    days: dict[date, dict] = {}

    def row(d: date) -> dict:
        return days.setdefault(d, {"minutes": 0, "wage": ZERO, "send_count": 0, "send": ZERO, "back": ZERO, "paid": ZERO, "withheld": ZERO,
                                   "deducted": ZERO, "payments": []})

    for s in stmt["shifts"]:
        r = row(date.fromisoformat(s["business_date"]))
        r["minutes"] += s["minutes"]
        r["wage"] += D(s["amount"])
        r["send_count"] += s["send_count"]
        r["send"] += D(s["send_amount"])
    backs = (
        BackEntry.objects.filter(store=store, employee=employee, business_date__gte=start, business_date__lte=end, status=BackEntryStatus.CONFIRMED)
        .values("business_date").annotate(s=Sum("amount"))
    )
    for b in backs:
        row(b["business_date"])["back"] += b["s"] or ZERO
    for p in _payments_qs(store, employee, start, end).order_by("paid_at"):
        r = row(payment_counted_on(p))
        r["paid"] += p.amount
        r["withheld"] += p.withholding_amount
        r["deducted"] += p.deduction_amount
        r["payments"].append({
            "id": p.id, "kind": p.kind, "kind_label": p.get_kind_display(), "method": p.method, "amount": str(p.amount),
            "withholding_amount": str(p.withholding_amount), "deduction_amount": str(p.deduction_amount),
            # 実際に渡した営業日（締め払いは対象期間の最終日に数えるので、数える日と違うことがある）
            "paid_on": p.business_date.isoformat(), "paid_at": p.paid_at.isoformat(), "note": p.note,
        })
    out = []
    cum_gross = ZERO
    cum_settled = ZERO
    for d in sorted(days):
        r = days[d]
        gross = r["wage"] + r["send"] + r["back"]
        cum_gross += gross
        cum_settled += r["paid"] + r["withheld"] + r["deducted"]
        out.append({
            "date": d.isoformat(), "worked_minutes": r["minutes"], "wage_amount": str(r["wage"]), "send_count": r["send_count"],
            "send_amount": str(r["send"]), "back_amount": str(r["back"]), "gross_amount": str(gross), "cumulative_gross": str(cum_gross),
            "paid_amount": str(r["paid"]), "withheld_amount": str(r["withheld"]), "deducted_amount": str(r["deducted"]),
            "balance_amount": str(cum_gross - cum_settled), "payments": r["payments"],
        })
    return {"statement": stmt, "days": out}


def accrued_for_month(store, employee, month_start: date, month_end: date) -> Decimal:
    """
    月末に未払金として立てる額（月払いの人）= その月の支給対象額 − その月の分として月末までに精算した額（渡した額＋源泉＋控除）。
    月末より後に払った「その月の分」の締め払いは、未払金の支払い（未払金を消す）として仕訳する（accounting.journals）。
    """
    st = compute_statement(store, employee, month_start, month_end)
    agg = _payments_qs(store, employee, month_start, month_end).filter(business_date__lte=month_end).aggregate(
        p=Sum("amount"), w=Sum("withholding_amount"), d=Sum("deduction_amount"))
    settled = (agg["p"] or ZERO) + (agg["w"] or ZERO) + (agg["d"] or ZERO)
    return D(st["gross_amount"]) - settled


def settles_accrual(payment: EmployeePayment) -> bool:
    """
    この支払いが、月末に立てた未払金を消す支払いか（仕訳で費用ではなく未払金を借方にする）。
    締め払いの対象期間の終わりの月の月末より後に払っていて、その月末に月払いの契約だった人の支払い。
    """
    if payment.period_end is None:
        return False
    _, me = month_range(payment.period_end)
    return payment.business_date > me and is_monthly(payment.employee, me)


def daily_payout(store, employee, work_date: date, *, include_rate: bool = True, selected_deductions: list[str] | None = None,
                 addition: Decimal = ZERO) -> dict:
    """
    その日のお渡し額（日払い）。
      報酬総額   = 時給 × 勤務時間（休憩除く） + その日の確定バック
      未精算     = 報酬総額 − その日の勤務分として精算済みの額（渡した額＋源泉所得税＋その他控除。work_date で突き合わせ）
      お渡し額   = 未精算 − 源泉所得税 − その他控除（厚生費・チェックした備品代など）  ← remaining_amount（いま全部渡すときの額）
    源泉所得税・その他控除は accounting.services.payout_tax_preview で計算する（税務区分が未確認なら計算せず「要確認」、
    店舗設定で源泉所得税を差し引かない場合は計算しない）。selected_deductions: チェックした店舗の控除項目（None なら既定）。

    日払い＋締め払いの人（契約の支払方法 mixed と 1日の日払いの額 F）:
      今日渡す額（daily_due_amount） = min(F − その日に渡し済みの額, お渡し額)   ← 「渡した」で渡す額
      締めに回す額（carry_amount）   = お渡し額 − 今日渡す額                     ← 支払集計の残額に入り、締めで渡す
      日払い分を渡し終えたら status は paid（残りは締め）。それ以外の人は 今日渡す額 = お渡し額、締めに回す額 = 0。
      源泉所得税を差し引かない店舗では、締めに回す額 = その日の報酬 − 渡した額 − その他控除 とぴったり一致する。
    月払いの人（契約の支払方法が月払い）: 退勤後の status は monthly（今日渡す額 0・締めに回す額 = その日の報酬の未精算分）。
      お渡し待ちに数えず、レジ締めの「未渡し」にも出さない。
    お渡しのプラス（staff.payout_addition、会社ごと）: その日にプラスした額は確定バックの調整として報酬総額に入り、addition_amount に出す
      （back_confirmed からは除く）。厚生費などの % の控除は、プラスした額を除いた報酬にかける。
      addition: まだ記録していないプラスの額（「渡した」の確認画面で打った額）。その額をプラスしたときの見込みを返す（DB は変えない）。
    その日に額を決める日払いの人（店舗設定 daily_pay_custom）: 退勤後の status は custom（pay_plan = daily_custom）。
      お渡し待ちに数えず、レジ締めの「未渡し」にも出さない。渡せる額は月の残り（custom_pay.state）で決まり、ここでは出さない
      （tax は None）。paid_amount・payments はその営業日に渡した分（work_date = 渡した営業日で記録する）。
    """
    shifts = list(
        Shift.objects.filter(store=store, employee=employee, business_date=work_date).prefetch_related("breaks").order_by("clock_in")
    )
    rows = []
    minutes_total = 0
    pay_minutes_total = 0
    wage_total = ZERO
    send_count = 0
    send_total = ZERO
    missing_wage = False
    working = False
    on_break = False
    open_shift_id = None
    for s in shifts:
        if s.clock_out is None:
            working = True
            open_shift_id = s.id
            on_break = any(b.ended_at is None for b in s.breaks.all())
        minutes = shift_minutes(s)
        p = shift_pay(s, minutes)
        wage, amount = p["wage"], p["amount"]
        if wage is None:
            missing_wage = True
        minutes_total += minutes
        pay_minutes_total += p["pay_minutes"]
        wage_total += amount
        send_count += p["send_count"]
        send_total += p["send_amount"]
        rows.append({
            "shift_id": s.id, "clock_in": s.clock_in.isoformat(), "clock_out": s.clock_out.isoformat() if s.clock_out else None,
            "minutes": minutes, "pay_minutes": p["pay_minutes"],
            "hourly_wage": (str(wage) if wage is not None else None) if include_rate else None, "amount": str(amount),
            "send_count": p["send_count"], "send_amount": str(p["send_amount"]),
        })
    backs = BackEntry.objects.filter(store=store, employee=employee, business_date=work_date)
    back_confirmed = backs.filter(status=BackEntryStatus.CONFIRMED).aggregate(s=Sum("amount"))["s"] or ZERO
    back_pending = backs.filter(status=BackEntryStatus.PENDING).aggregate(s=Sum("amount"))["s"] or ZERO
    from .payout_addition import addition_enabled, total_for_day

    added = total_for_day(store, employee, work_date)  # その日にプラスした額（確定バックの調整として back_confirmed に入っている）
    extra = D(addition or 0)  # 打っただけでまだ記録していないプラスの額（見込み）
    payments = list(
        EmployeePayment.objects.filter(store=store, employee=employee, work_date=work_date, is_voided=False).order_by("paid_at")
    )
    paid = sum((p.amount for p in payments), ZERO)
    withheld = sum((p.withholding_amount for p in payments), ZERO)
    deducted = sum((p.deduction_amount for p in payments), ZERO)
    settled = paid + withheld + deducted
    gross = wage_total + send_total + back_confirmed + extra
    remaining_gross = gross - settled
    plan = pay_plan(employee, work_date, store)
    monthly = plan["monthly"]
    custom = plan["custom"]
    if working:
        status = "working"
    elif not shifts and back_confirmed == 0 and paid == 0:
        status = "absent"
    elif monthly:
        status = "monthly"  # 月払い: 日払いでは渡さない（締めで渡す）
    elif missing_wage:
        status = "missing_wage"
    elif custom:
        status = "custom"  # その日に額を決める日払い: 渡しても渡さなくてもよい（お渡し待ちにしない）
    elif remaining_gross <= 0:
        status = "paid" if paid > 0 else "nothing"
    elif paid > 0:
        status = "partial"
    else:
        status = "ready"
    items: list[dict] = []
    tax = None
    remaining = remaining_gross
    if status not in ("absent", "monthly"):
        from apps.accounting import compensation
        from apps.accounting.services import payout_tax_preview

        items = compensation.daily_items(store, employee, work_date, wage_total, send_amount=send_total)
        if extra:
            items = compensation.add_item(store, items, "back_adjustment", extra)
        if not custom:
            # その日に額を決める日払いは、その日の分ではなく月の残りで計算する（custom_pay）ので、ここでは源泉・控除を出さない
            tax = payout_tax_preview(store, employee, work_date, items=items, gross_day=gross, remaining_gross=remaining_gross,
                                     deducted=compensation.deducted_by_code([{"deduction_items": p.deduction_items} for p in payments]),
                                     selected=selected_deductions, deduction_base=gross - added - extra)
            if remaining_gross > 0:
                remaining = D(tax["net_amount"])
    # 日払い＋締め払い: 今日渡すのは固定額まで。残りは締めに回す
    fixed = plan["daily_fixed"]
    fixed_left = max(fixed - paid, ZERO) if fixed is not None else None
    if monthly or custom:
        daily_due = ZERO
    elif fixed is not None and remaining > 0:
        daily_due = min(fixed_left, remaining)
    else:
        daily_due = max(remaining, ZERO) if remaining_gross > 0 else ZERO
    carry = max(remaining - daily_due, ZERO) if remaining_gross > 0 else ZERO
    if fixed is not None and status in ("ready", "partial") and daily_due <= 0:
        status = "paid"  # 日払い分は渡し済み。残りは締めで渡す
    return {
        "employee_id": employee.id,
        "employee_name": employee.display_name,
        "work_date": work_date.isoformat(),
        "status": status,
        "working": working,
        "on_break": on_break,
        "open_shift_id": open_shift_id,
        "shifts": rows,
        "worked_minutes": minutes_total,
        "pay_minutes": pay_minutes_total,
        "wage_amount": str(wage_total),
        "send_count": send_count,
        "send_amount": str(send_total),
        # 送り 1 件の額（その日に有効な設定。0・未設定なら None）。退勤のときに送り件数を聞くかどうかに使う
        "send_rate": (str(r) if (r := send_rate_for(employee, store, work_date)) is not None else None),
        # 確定バック（お渡しのプラスは除く）と、その日にプラスした額（見込みの addition を含む）
        "back_confirmed": str(back_confirmed - added),
        "back_pending": str(back_pending),
        "addition_amount": str(added + extra),
        # 「渡した」の確認画面で、お渡しに任意の額をプラスできるか（会社ごと: staff.payout_addition。日払いの人だけ）
        "payout_addition": addition_enabled(store.company) and plan["kind"] == "daily",
        "gross_amount": str(gross),
        "paid_amount": str(paid),
        "withheld_amount": str(withheld),
        "deducted_amount": str(deducted),
        "settled_amount": str(settled),
        "remaining_gross": str(remaining_gross),
        "remaining_amount": str(remaining),
        "pay_plan": plan["kind"],
        "payment_method_label": plan["label"],
        "daily_fixed_amount": str(fixed) if fixed is not None else None,
        "daily_fixed_remaining": str(fixed_left) if fixed_left is not None else None,
        "daily_due_amount": str(daily_due),
        "carry_amount": str(carry),
        "missing_wage_setting": missing_wage,
        "items": items,
        "tax": tax,
        "payments": [
            {"id": p.id, "amount": str(p.amount), "withholding_amount": str(p.withholding_amount), "deduction_amount": str(p.deduction_amount),
             "deduction_items": p.deduction_items, "paid_at": p.paid_at.isoformat(), "cash_movement_id": p.cash_movement_id, "method": p.method}
            for p in payments
        ],
    }


def daily_payout_employees(store, work_date: date):
    """
    その日の対象者: この店舗に配属中の在籍者 ＋ その日にこの店舗で勤務・バック・支払いがあった人。
    役割がオーナーの人は出勤もバックも無いので、配属だけでは出さない（その日に勤務・バック・支払いが残っていれば出る）。
    """
    from .models import Employee
    from .roles import owner_ids

    ids = set(
        Employee.objects.filter(company=store.company, is_active=True, assignments__store=store, assignments__is_active=True).values_list("id", flat=True)
    ) - owner_ids(store)
    ids |= set(Shift.objects.filter(store=store, business_date=work_date).values_list("employee_id", flat=True))
    ids |= set(BackEntry.objects.filter(store=store, business_date=work_date).values_list("employee_id", flat=True))
    ids |= set(EmployeePayment.objects.filter(store=store, work_date=work_date).values_list("employee_id", flat=True))
    return list(Employee.objects.filter(id__in=ids, company=store.company).order_by("display_name", "id"))


def close_pay_period(period, user, employees):
    now = timezone.now()
    statements = []
    for emp in employees:
        data = compute_statement(period.store, emp, period.start_date, period.end_date, period)
        st, _ = PayStatement.objects.update_or_create(
            pay_period=period, employee=emp,
            defaults={
                "worked_minutes": data["worked_minutes"],
                "wage_amount": D(data["wage_amount"]),
                "back_amount": D(data["back_amount"]),
                "gross_amount": D(data["gross_amount"]),
                "paid_amount": D(data["paid_amount"]),
                "balance_amount": D(data["balance_amount"]),
                "details": data,
            },
        )
        statements.append(st)
    period.status = "closed"
    period.closed_at = now
    period.closed_by = user
    period.save(update_fields=["status", "closed_at", "closed_by"])
    return statements
