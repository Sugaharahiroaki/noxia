"""
契約（CastContract）の登録・変更。

「キャスト契約・税務区分」の画面（accounting.views）と、「従業員管理」の画面（staff.employee_setup）の両方から呼ぶ。
どちらから保存しても同じ決まりになるように、ここ 1 か所に置く:
  - 入力の確かめは CastContractSerializer（日払い＋締め払いは 1 日の額が必要、など）
  - 契約区分・計算期間が変わったら、税務区分の確認をやり直す（契約名称だけで区分を決めない）
  - 操作履歴（accounting.contract.create / update）を残す
権限の確かめと取引（transaction）は呼び出し側で行う。
"""
from __future__ import annotations

from apps.core.audit import audit

from .models import CastContract, TaxReviewStatus
from .serializers import CastContractSerializer


def create_contract(request, data, *, via: str = "") -> CastContract:
    ser = CastContractSerializer(data=data, context={"request": request})
    ser.is_valid(raise_exception=True)
    c = ser.save(company=request.store.company, created_by=request.user)
    changes = {"employee": c.employee.display_name, "contract_type": c.contract_type}
    if via:
        changes.update({"payment_method": c.payment_method, "start_date": str(c.start_date), "via": via})
    audit(request, "accounting.contract.create", target=c, changes=changes)
    return c


def update_contract(request, c: CastContract, data) -> CastContract:
    before = {"contract_type": c.contract_type, "calc_period": c.calc_period, "deductions": c.deductions, "start_date": str(c.start_date),
              "end_date": str(c.end_date)}
    ser = CastContractSerializer(c, data=data, partial=True, context={"request": request})
    ser.is_valid(raise_exception=True)
    ser.save()
    # 契約区分・計算期間が変わったら、税務区分の確認をやり直す（契約名称だけで区分を決めない）
    if c.tax_review_status == TaxReviewStatus.CONFIRMED and (before["contract_type"] != c.contract_type or before["calc_period"] != c.calc_period):
        c.tax_review_status = TaxReviewStatus.UNREVIEWED
        c.save(update_fields=["tax_review_status", "updated_at"])
    audit(request, "accounting.contract.update", target=c, changes={"before": before, "after": data})
    return c
