"""
日払いの「渡した」で、時給・バックで計算したお渡し額に、任意の額をプラスして渡す（会社ごと）。

- 使える会社は下の一覧（会社コード → True）で決める。一覧に無い会社は DEFAULT_ENABLED（使わない）。
  会社ごとの設定は NOXIA 側（開発）でこの一覧を直して main に push して変える。会社の画面・運営者画面・DB には持たない
- プラスした額は、その勤務日の確定バックの「調整」（BackEntry kind="adjustment"、rule_snapshot の payout_addition）として残す。
  報酬総額・支払集計・仕訳・集計（ボーナス）に入り、源泉所得税を差し引く店舗では源泉徴収の対象にもなる
- 厚生費などの % の控除は、プラスした額にはかけない（打った額だけお渡しが増える）。控除の計算のもとは 報酬総額 − プラスした額
- そのお渡しを取り消す（レジの出金の取消）と、プラスした額も打ち消す（打消しの記録を同じ勤務日に残す）
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from apps.core.money import ZERO

# 会社コード → お渡しにプラスの額を足せるか。一覧に無い会社は DEFAULT_ENABLED
ADDITION_BY_COMPANY: dict[str, bool] = {
    "pixis": True,  # LOUNGE PIXIS（2026-12-16 の依頼）
}
DEFAULT_ENABLED = False

# BackEntry.rule_snapshot の印
SNAPSHOT_KEY = "payout_addition"
LABEL = "お渡しのプラス"


def addition_enabled(company) -> bool:
    """この会社は、日払いのお渡しにプラスの額を足せるか。"""
    return bool(ADDITION_BY_COMPANY.get(getattr(company, "code", None), DEFAULT_ENABLED))


def _entries(store, employee):
    from .models import BackEntry, BackEntryStatus

    return BackEntry.objects.filter(store=store, employee=employee, kind="adjustment", status=BackEntryStatus.CONFIRMED,
                                    rule_snapshot__has_key=SNAPSHOT_KEY)


def total_for_day(store, employee, work_date: date) -> Decimal:
    """その勤務日にプラスした額（打ち消した分を除く）。"""
    return _entries(store, employee).filter(business_date=work_date).aggregate(s=Sum("amount"))["s"] or ZERO


def total_for_period(store, employee, start: date, end: date) -> Decimal:
    """期間にプラスした額（打ち消した分を除く）。締め払いの控除の計算のもとから除く。"""
    return _entries(store, employee).filter(business_date__gte=start, business_date__lte=end).aggregate(s=Sum("amount"))["s"] or ZERO


def record(store, employee, work_date: date, amount: Decimal, *, reason: str, user):
    """プラスする額を、その勤務日の確定バックの調整として残す（日払いの「渡した」の中で呼ぶ）。"""
    from .models import BackEntry, BackEntryStatus

    return BackEntry.objects.create(
        store=store, employee=employee, kind="adjustment", business_date=work_date, amount=amount, status=BackEntryStatus.CONFIRMED,
        confirm_timing="order", confirmed_at=timezone.now(), rule_snapshot={SNAPSHOT_KEY: True, "label": LABEL},
        reason=(reason or LABEL)[:200], created_by=user,
    )


def link_payment(entry, payment) -> None:
    """プラスした記録に、そのお渡し（EmployeePayment）を結び付ける（取消のときに打ち消すため）。"""
    entry.rule_snapshot = {**(entry.rule_snapshot or {}), "payment_id": payment.id}
    entry.save(update_fields=["rule_snapshot"])


def reverse_for_payment(payment, *, user, reason: str) -> list:
    """
    お渡しを取り消したとき、そのお渡しでプラスした額を打ち消す。
    打消しの記録（負の額）は、プラスした記録と同じ勤務日に置く（その日の報酬が元に戻る）。
    """
    from .models import BackEntry, BackEntryStatus

    created = []
    entries = BackEntry.objects.select_for_update().filter(
        store=payment.store, employee=payment.employee, kind="adjustment", status=BackEntryStatus.CONFIRMED, reversal_of__isnull=True,
        rule_snapshot__payment_id=payment.id,
    )
    for e in entries:
        if e.reversals.exists():
            continue
        created.append(BackEntry.objects.create(
            store=e.store, employee=e.employee, kind=e.kind, business_date=e.business_date, amount=-e.amount, rule_snapshot=e.rule_snapshot,
            status=BackEntryStatus.CONFIRMED, confirm_timing=e.confirm_timing, confirmed_at=timezone.now(), reversal_of=e,
            reason=f"お渡しの取消: {reason}"[:200], created_by=user,
        ))
    return created
