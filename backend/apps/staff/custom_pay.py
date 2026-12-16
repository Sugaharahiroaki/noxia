"""
日払いの額をその日に決める店舗（StoreSettings.daily_pay_custom）のお渡し。

- その月（1 日〜その営業日）の報酬の累計 − 精算済み（渡した額＋源泉所得税＋その他控除）= 残り。
  残りの範囲で、その日に決めた額を渡す。渡さない日があってもよい（お渡し待ちにせず、レジ締めの「未渡し」にも出さない）。
- 月末の残りは、翌月に「支払集計・締め払い」（期間 = 先月）で渡す。日払いは先月の残りからは渡さない。
- 計算は締め払いと同じもの（accounting.services.settle_period_payment）を使う。一部だけ渡すときは、その時点までの控除
  （厚生費など）をその支払いでまとめて引き、ホステス報酬の源泉所得税は渡す額から逆算する（日払いの「金額を変えて渡す」と同じ考え方）。
- 支払いは EmployeePayment(kind=daily, work_date = 渡した営業日) で記録する。支払集計では渡した営業日の月に数える。
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone

from apps.core.exceptions import ApiError
from apps.core.money import D, ZERO

from . import payroll


def month_to_date(on_date: date) -> tuple[date, date]:
    """その営業日までの、その月の期間（1 日〜その日）。"""
    return on_date.replace(day=1), on_date


def _period(store, employee, start: date, end: date, *, selected: list[str] | None, lock: bool):
    """期間の残額を全部渡すときの計算（締め払いと同じ）。戻り値: (支払集計, Settlement, 店舗の控除項目の選択肢, 計算し直すときの引数)"""
    from apps.accounting import compensation
    from apps.accounting import services as accounting

    stmt = payroll.compute_statement(store, employee, start, end)
    payments = payroll._payments_qs(store, employee, start, end)
    from .payout_addition import total_for_period

    args = {
        # 厚生費などの % の控除は、お渡しのプラスを除いた報酬にかける（日払いと同じ）
        "start": start, "end": end, "period_gross": D(stmt["gross_amount"]) - total_for_period(store, employee, start, end),
        "worked_days": stmt["worked_days"],
        "deducted": compensation.deducted_by_code([{"deduction_items": p.deduction_items} for p in payments]),
        "selected": selected, "paid_on": timezone.localdate(),
    }
    full, options = accounting.settle_period_payment(store, employee, remaining_gross=D(stmt["balance_amount"]), lock=lock, **args)
    return stmt, full, options, args


def _available(full) -> Decimal:
    """いま渡せる上限（残りを全部渡すときの手渡し額）。"""
    return max(full.net, ZERO) if full.gross > 0 else ZERO


def state(store, employee, on_date: date, *, selected: list[str] | None = None, with_previous: bool = True) -> dict:
    """
    その月の累計・渡した額・残り（画面用。DB は読むだけ）。
      gross_amount: 月の報酬の累計、paid_amount: 渡した額、balance_amount: 残り（控除・源泉を引く前）
      available_amount: いま渡せる上限 = 残りから、この時点までの控除・源泉所得税を引いた額
      previous: 先月の残り（締め払いで渡す分。日払いでは渡さない）
    """
    start, end = month_to_date(on_date)
    stmt, full, options, _ = _period(store, employee, start, end, selected=selected, lock=False)
    out = {
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "worked_days": stmt["worked_days"],
        "gross_amount": stmt["gross_amount"],
        "paid_amount": stmt["paid_amount"],
        "withheld_amount": stmt["withheld_amount"],
        "deducted_amount": stmt["deducted_amount"],
        "balance_amount": stmt["balance_amount"],
        "missing_wage_setting": stmt["missing_wage_setting"],
        "deductions": full.deduction_rows,
        "deduction_options": options,
        "other_deduction_amount": str(full.other_deduction),
        "withholding_amount": str(full.withholding),
        "withholding_status": full.status,
        "category": full.category,
        "available_amount": str(_available(full)),
        "previous": None,
    }
    if with_previous:
        prev_end = start - timedelta(days=1)
        prev = payroll.compute_statement(store, employee, prev_end.replace(day=1), prev_end)
        out["previous"] = {"period_start": prev["start_date"], "period_end": prev["end_date"], "gross_amount": prev["gross_amount"],
                           "balance_amount": prev["balance_amount"]}
    return out


def settle(store, employee, on_date: date, *, cash_amount: Decimal, selected: list[str] | None):
    """
    その月の残りから cash_amount（手渡し額）を渡すときの計算。事業者の行をロックして計算する（同時の支払いで控除を二重に使わない）。
    戻り値: (Settlement, 渡す前の「いま渡せる上限」)。Settlement.net が手渡し額、gross がこの支払いで精算する報酬。
    """
    from apps.accounting import services as accounting
    from apps.accounting.withholding import solve_gross_for_net

    start, end = month_to_date(on_date)
    stmt, full, _, args = _period(store, employee, start, end, selected=selected, lock=True)
    name = employee.display_name
    if stmt["missing_wage_setting"]:
        raise ApiError("missing_wage", f"{name}さんの時給が未設定の勤務があります。「従業員管理」で時給を設定してください。", status=409)
    available = _available(full)
    if available <= 0:
        raise ApiError("nothing_to_pay", f"{name}さんの今月の残りはありません。", status=409)
    cash = D(cash_amount)
    if cash > available:
        raise ApiError("validation_error", f"今月の残り（¥{available:,.0f}）より多くは渡せません。", details={"available_amount": str(available)})
    if cash == available:
        return full, available
    # 一部だけ渡す: この時点までの控除はこの支払いでまとめて引く。ホステス報酬の源泉所得税は渡す額から逆算する
    need = cash + full.other_deduction
    if full.calc is not None and full.calc.status == "calculated":
        gross = solve_gross_for_net(need, full.calc.deduction_available, full.calc.rate_percent, rounding=full.calc.rounding)
    else:
        gross = need
    st, _ = accounting.settle_period_payment(store, employee, remaining_gross=min(gross, full.gross), lock=False, **args)
    if st.net != cash:
        raise ApiError("validation_error", "この金額では源泉所得税の計算が合いません。金額を変えてください。")
    return st, available
