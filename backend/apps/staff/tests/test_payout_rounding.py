"""
お渡し額の端数の切り捨て（店舗設定 payout_rounding_unit）。

- 源泉所得税・控除を引いたあとのお渡し額を、店舗設定の単位未満で切り捨てる（1 = 切り捨てない、既定）。
- 切り捨てた分は「端数」の控除として支払いに記録し、その日（期間）の未精算を 0 にする（お渡し待ちに残さない）。
- 全額を渡すとき（日払いの「渡した」・打った額が全額と同じ・締め払い）だけ。額を打った一部払い・その日に額を決める日払いは打った額のまま。
- 切り捨てると 0 円以下になるとき（単位より少ない額だけが残っているとき）は切り捨てない。
金額・率はこのテストの中で決めた値（店舗設定・時給・バック）で、アプリの定数ではない。
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase

from apps.accounting.models import CastContract
from apps.accounting.tests.helpers import contract, key, pay, payout, work
from apps.cash.services import current_open_day
from apps.core.business_date import current_business_date
from apps.core.models import StoreSettings
from apps.core.testing import client_for, standard_fixture
from apps.staff.models import EmployeePayment

D = Decimal
WELFARE = [{"code": "welfare", "label": "厚生費", "percent": "10", "default_on": True}]


class PayoutRoundingTests(TestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.owner = client_for(self.fx.users["owner"], self.fx.store)
        self.manager = client_for(self.fx.users["manager"], self.fx.store)
        self.cast = self.fx.employees["cast1"]   # 時給 1,500
        self.boy = self.fx.employees["staff1"]   # 時給 1,200
        self.today = current_open_day(self.fx.store).date
        StoreSettings.objects.filter(store=self.fx.store).update(payout_deductions=WELFARE, payout_rounding_unit=10)

    def work_8720(self):
        work(self.fx.store, self.cast, self.today, hours=4, back=2720)  # 6,000 ＋ バック 2,720 = 8,720

    def payments(self):
        return list(EmployeePayment.objects.filter(employee=self.cast, is_voided=False).order_by("paid_at"))

    # --- 日払い ------------------------------------------------------------------------------
    def test_daily_payout_rounds_down_and_records_the_cut(self):
        """8,720 − 厚生費 872 = 7,848 → 7,840 を渡し、8 円は「端数」の控除にする"""
        self.work_8720()
        row = payout(self.manager, self.cast, self.today)
        self.assertEqual(D(row["gross_amount"]), D(8720))
        self.assertEqual(D(row["remaining_amount"]), D(7840))
        self.assertEqual((row["tax"]["rounding_unit"], D(row["tax"]["rounding_amount"])), (10, D(8)))
        self.assertEqual(D(row["tax"]["net_without_options"]), D(8720))   # 画面のチェックの計算のもと（切り捨て前）
        # 切り捨て前の額では渡さない（画面とサーバーの計算が違う）
        r = pay(self.manager, self.cast, self.today, expected_amount="7848")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "amount_changed"))
        r = pay(self.manager, self.cast, self.today, expected_amount=row["remaining_amount"])
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((D(r.json()["amount"]), D(r.json()["other_deduction_amount"])), (D(7840), D(880)))
        self.assertEqual([(d["label"], D(d["amount"])) for d in r.json()["other_deductions"]], [("厚生費", D(872)), ("端数（10円未満）", D(8))])
        ep = self.payments()[0]
        self.assertEqual((ep.amount, ep.deduction_amount, ep.cash_movement.amount), (D(7840), D(880), D(7840)))
        row = payout(self.manager, self.cast, self.today)
        self.assertEqual((row["status"], D(row["remaining_gross"])), ("paid", D(0)))

    def test_unit_one_keeps_yen(self):
        """既定（1 円）はこれまでどおり 1 円単位で渡す"""
        StoreSettings.objects.filter(store=self.fx.store).update(payout_rounding_unit=1)
        self.work_8720()
        row = payout(self.manager, self.cast, self.today)
        self.assertEqual((D(row["remaining_amount"]), D(row["tax"]["rounding_amount"])), (D(7848), D(0)))
        r = pay(self.manager, self.cast, self.today, expected_amount="7848")
        self.assertEqual((r.status_code, D(r.json()["other_deduction_amount"])), (201, D(872)))

    def test_rounding_follows_checked_deductions(self):
        """厚生費のチェックを外すと 8,720 のまま（端数なし）。チェックの状態ごとにサーバーが計算し直す"""
        work(self.fx.store, self.cast, self.today, hours=4, back=2725)  # 8,725
        row = payout(self.manager, self.cast, self.today)
        self.assertEqual(D(row["remaining_amount"]), D(7850))   # 8,725 − 872 = 7,853 → 7,850
        r = pay(self.manager, self.cast, self.today, deductions=[], expected_amount="8725")
        self.assertEqual(r.status_code, 409, r.content)
        r = pay(self.manager, self.cast, self.today, deductions=[], expected_amount="8720")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual([(d["label"], D(d["amount"])) for d in r.json()["other_deductions"]], [("端数（10円未満）", D(5))])

    def test_typed_amount_equal_to_full_is_rounded(self):
        """「金額を変えて渡す」で全額と同じ額を打ったときも、全額を渡したことにして端数を控除にする"""
        self.work_8720()
        # 切り捨て前の額は全額より多いので渡せない
        self.assertEqual(pay(self.manager, self.cast, self.today, amount=7848).status_code, 400)
        r = pay(self.manager, self.cast, self.today, amount=7840)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(D(r.json()["other_deduction_amount"]), D(880))
        self.assertEqual(payout(self.manager, self.cast, self.today)["status"], "paid")

    def test_partial_then_rest(self):
        """額を打った一部払いは切り捨てない。残りを全部渡すときに切り捨てる"""
        self.work_8720()
        r = pay(self.manager, self.cast, self.today, amount=5000)   # 5,000 ＋ 厚生費 872 = 5,872 を精算
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(D(r.json()["other_deduction_amount"]), D(872))
        row = payout(self.manager, self.cast, self.today)
        self.assertEqual((D(row["remaining_gross"]), D(row["remaining_amount"])), (D(2848), D(2840)))
        r = pay(self.manager, self.cast, self.today, expected_amount=row["remaining_amount"])
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((D(r.json()["amount"]), D(r.json()["other_deduction_amount"])), (D(2840), D(8)))
        self.assertEqual(sum(p.amount for p in self.payments()), D(7840))
        self.assertEqual(payout(self.manager, self.cast, self.today)["status"], "paid")

    def test_small_rest_is_not_rounded_to_zero(self):
        """単位より少ない額だけが残ったときは切り捨てずに渡す（0 円にしない）"""
        self.work_8720()
        self.assertEqual(pay(self.manager, self.cast, self.today, amount=7839).status_code, 201)   # 残り 9 円
        row = payout(self.manager, self.cast, self.today)
        self.assertEqual((row["status"], D(row["remaining_amount"]), D(row["tax"]["rounding_amount"])), ("partial", D(9), D(0)))
        r = pay(self.manager, self.cast, self.today, expected_amount="9")
        self.assertEqual((r.status_code, D(r.json()["amount"])), (201, D(9)))
        self.assertEqual(payout(self.manager, self.cast, self.today)["status"], "paid")

    def test_custom_daily_pay_is_not_rounded(self):
        """その日に額を決める日払いは打った額で渡すので、上限（今月の残り）も切り捨てない"""
        StoreSettings.objects.filter(store=self.fx.store).update(daily_pay_custom=True)
        self.work_8720()
        r = self.manager.get("/api/staff/daily-payouts/custom", {"employee": self.cast.id})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(D(r.json()["month"]["available_amount"]), D(7848))

    # --- 締め払い ----------------------------------------------------------------------------
    def test_settlement_rounds_down(self):
        c = contract(self.fx, self.boy, category="salary", period="monthly", contract_type="employment")
        CastContract.objects.filter(id=c.id).update(payment_method="monthly_cash")
        me = current_business_date(self.fx.store).replace(day=1) - timedelta(days=1)
        ms = me.replace(day=1)
        work(self.fx.store, self.boy, ms, hours=10, back=345)   # 12,000 ＋ 345 = 12,345
        q = {"employee": self.boy.id, "from": ms.isoformat(), "to": me.isoformat()}
        pv = self.owner.get("/api/staff/settlements", q).json()
        # 12,345 − 厚生費 1,234 = 11,111 → 11,110
        self.assertEqual((D(pv["net_amount"]), D(pv["other_deduction_amount"])), (D(11110), D(1235)))
        self.assertEqual([(d["label"], D(d["amount"])) for d in pv["deductions"]], [("厚生費", D(1234)), ("端数（10円未満）", D(1))])
        r = self.owner.post("/api/staff/settlements/pay", {"employee_id": self.boy.id, "from": ms.isoformat(), "to": me.isoformat(),
                                                           "method": "cash", "expected_amount": "11110"}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((D(r.json()["amount"]), D(r.json()["other_deduction_amount"])), (D(11110), D(1235)))
        s = self.owner.get("/api/staff/statements", {"from": ms.isoformat(), "to": me.isoformat(), "employee": self.boy.id}).json()[0]
        self.assertEqual(D(s["balance_amount"]), D(0))

    # --- 店舗設定 ----------------------------------------------------------------------------
    def test_setting_validation_and_other_store(self):
        r = self.manager.put("/api/store/settings", {"payout_rounding_unit": 7}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        r = self.manager.put("/api/store/settings", {"payout_rounding_unit": 100}, format="json")
        self.assertEqual((r.status_code, r.json()["payout_rounding_unit"]), (200, 100))
        # 店舗の控除項目に "_" で始まるコードは付けない（端数の控除と区別する）
        r = self.manager.put("/api/store/settings", {"payout_deductions": [{"code": "_rounding", "label": "備品代", "percent": "5"}]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(r.json()["payout_deductions"][0]["code"].startswith("_"))
        # 別の店舗（別の会社）は既定の 1 円のまま。この店舗の設定は効かない
        fx2 = standard_fixture("s2", company_code="c2")
        StoreSettings.objects.filter(store=fx2.store).update(payout_deductions=WELFARE)
        m2 = client_for(fx2.users["manager"], fx2.store)
        cast2 = fx2.employees["cast1"]
        d2 = current_open_day(fx2.store).date
        work(fx2.store, cast2, d2, hours=4, back=2720)
        self.assertEqual(D(payout(m2, cast2, d2)["remaining_amount"]), D(7848))
        # 別の店舗の ID で設定を書き換えることはできない
        r = client_for(self.fx.users["manager"], fx2.store).put("/api/store/settings", {"payout_rounding_unit": 10}, format="json")
        self.assertIn(r.status_code, (403, 404), r.content)
        self.assertEqual(StoreSettings.objects.get(store=fx2.store).payout_rounding_unit, 1)
