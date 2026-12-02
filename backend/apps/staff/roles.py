"""
店舗での役割（従業員の配属）が「オーナー」の人の扱い。どの会社でも同じ（店舗ごとの設定ではない）。

- 出勤・退勤を記録しない: 出勤・退勤の一覧に出さず、出勤・押し忘れの登録も受け付けない。
  役割を変える前の勤務は残す（その日の一覧には出て、退勤・時刻の直しはできる）。
- バックを付けない: ドリンクや指名を付けても BackEntry を作らない。お客様への料金（明細）は変わらない。
  役割を変える前に付いたバックは書き換えない。
- 役割は店舗ごと（配属ごと）。別の店舗ではキャストやスタッフ、という人はその店舗ではこれまでどおり。

ログインの店舗権限（core.StoreRole）に「owner」は無い。StoreAccess.role の "owner" は会社オーナーを指すので、
配属がオーナーの人のログインは店舗管理者と同じ権限にする（会社オーナーの権限は、会社の権限で別に付ける）。
"""
from __future__ import annotations

from apps.core.exceptions import ApiError
from apps.core.models import StoreRole

from .models import EmployeeRole, EmployeeStoreAssignment


def owner_ids(store) -> set[int]:
    """この店舗にオーナーとして配属されている従業員の ID。"""
    return set(EmployeeStoreAssignment.objects.filter(store=store, role=EmployeeRole.OWNER).values_list("employee_id", flat=True))


def is_owner(store, employee) -> bool:
    return EmployeeStoreAssignment.objects.filter(store=store, employee=employee, role=EmployeeRole.OWNER).exists()


def login_role(role: str) -> str:
    """配属の役割 → ログインの店舗権限（StoreMembership.role）。"""
    return StoreRole.MANAGER.value if role == EmployeeRole.OWNER else role


def require_attendance(store, employee):
    """出勤・勤務の登録の前に呼ぶ。オーナーは出勤・退勤を記録しない。"""
    if is_owner(store, employee):
        raise ApiError("owner_no_attendance", f"{employee.display_name}さんは役割がオーナーのため、出勤・退勤は記録しません。", status=409)
