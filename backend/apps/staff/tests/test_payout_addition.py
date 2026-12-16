"""
お渡しのプラス（staff.payout_addition、会社ごと。いまは会社コード pixis だけ）。

- 日払いの「渡した」で、計算したお渡し額に任意の額を足して渡す。足した額はその勤務日の確定バックの調整として残る
- 厚生費などの % の控除は、プラスした額にもかける（7,000 プラスすると厚生費 10% が 700 増える）
- 確認画面の見込み（GET ?employee=&addition=）は DB を変えない
- お渡しを取り消すと、プラスした額も打ち消す
- 一覧に無い会社では使えない。別の店舗の従業員の ID では使えない
金額・率はこのテストの中で決めた値（店舗設定・時給・バック）で、アプリの定数ではない。
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase

from apps.accounting.models import CastContract
from apps.accounting.tests.helpers import contract, key, pay, payout, work
from apps.cash.services import current_open_day
from apps.core.models import AuditLog, StoreSettings
from apps.core.testing import client_for, standard_fixture
from apps.staff.models import BackEntry, EmployeePayment
from apps.staff.payout_addition import SNAPSHOT_KEY

D = Decimal
WELFARE = [{"code": "welfare", "label": "厚生費", "percent": "10", "default_on": True}]


def additions(emp):
    return BackEntry.objects.filter(employee=emp, rule_snapshot__has_key=SNAPSHOT_KEY).order_by("id")


class PayoutAdditionTests(TestCase):
    def setUp(self):
        self.fx = standard_fixture(company_code="pixis")
        self.manager = client_for(self.fx.users["manager"], self.fx.store)
        self.owner = client_for(self.fx.users["owner"], self.fx.store)
        self.cast = self.fx.employees["cast1"]   # 時給 1,500
        self.today = current_open_day(self.fx.store).date
        StoreSettings.objects.filter(store=self.fx.store).update(payout_deductions=WELFARE, payout_rounding_unit=10)
        work(self.fx.store, self.cast, self.today, hours=4, back=2720)  # 6,000 ＋ バック 2,720 = 8,720 → 厚生費 872 → 7,840

    def preview(self, addition, emp=None, client=None):
        emp = emp or self.cast
        return (client or self.manager).get(f"/api/staff/daily-payouts?date={self.today.isoformat()}&employee={emp.id}&addition={addition}")

    # --- 見込み ------------------------------------------------------------------------------
    def test_preview_adds_with_deduction_and_changes_nothing(self):
        r = self.manager.get(f"/api/staff/daily-payouts?date={self.today.isoformat()}")
        self.assertTrue(r.json()["payout_addition"])
        self.assertTrue(payout(self.manager, self.cast, self.today)["payout_addition"])
        r = self.preview(7000)
        self.assertEqual(r.status_code, 200, r.content)
        row = r.json()["rows"][0]
        self.assertEqual(D(row["gross_amount"]), D(15720))
        self.assertEqual((D(row["back_confirmed"]), D(row["addition_amount"])), (D(2720), D(7000)))
        # 厚生費はプラスした額も含めた 15,720 の 10% = 1,572 → 14,148 → 14,140（10円未満切り捨て）
        self.assertEqual([(d["label"], D(d["amount"])) for d in row["tax"]["other_deductions"]], [("厚生費", D(1572))])
        self.assertEqual(D(row["remaining_amount"]), D(14140))
        self.assertEqual(D(row["daily_due_amount"]), D(14140))
        # 報酬の内訳（源泉徴収の対象）にも入る
        self.assertIn(("back_adjustment", D(9720)), [(i["code"], D(i["amount"])) for i in row["items"]])
        self.assertFalse(additions(self.cast).exists())
        self.assertFalse(EmployeePayment.objects.filter(employee=self.cast).exists())
        # プラスなしの額は変わらない
        self.assertEqual(D(payout(self.manager, self.cast, self.today)["remaining_amount"]), D(7840))

    # --- 渡す --------------------------------------------------------------------------------
    def test_pay_with_addition(self):
        r = pay(self.manager, self.cast, self.today, addition=7000, addition_reason="がんばったので", expected_amount="14140")
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual((D(body["amount"]), D(body["addition_amount"])), (D(14140), D(7000)))
        self.assertEqual([(d["label"], D(d["amount"])) for d in body["other_deductions"]], [("厚生費", D(1572)), ("端数（10円未満）", D(8))])
        ep = EmployeePayment.objects.get(employee=self.cast)
        self.assertEqual((ep.amount, ep.deduction_amount, ep.cash_movement.amount), (D(14140), D(1580), D(14140)))
        [entry] = additions(self.cast)
        self.assertEqual((entry.kind, entry.status, entry.amount, entry.business_date), ("adjustment", "confirmed", D(7000), self.today))
        self.assertEqual((entry.reason, entry.rule_snapshot["payment_id"]), ("がんばったので", ep.id))
        row = payout(self.manager, self.cast, self.today)
        self.assertEqual((row["status"], D(row["gross_amount"]), D(row["back_confirmed"]), D(row["addition_amount"])), ("paid", D(15720), D(2720), D(7000)))
        log = AuditLog.objects.filter(action="payout.daily").latest("id")
        self.assertEqual((D(str(log.changes["addition"])), log.changes["addition_reason"]), (D(7000), "がんばったので"))

    def test_reason_is_optional(self):
        r = pay(self.manager, self.cast, self.today, addition="3000", expected_amount="10540")   # 11,720 − 厚生費 1,172 = 10,548 → 10,540
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(additions(self.cast).get().reason, "お渡しのプラス")

    def test_old_amount_is_rejected_and_nothing_is_kept(self):
        """プラスしたあとの額で照合する。違えば渡さず、プラスの記録も残さない"""
        r = pay(self.manager, self.cast, self.today, addition=7000, expected_amount="7840")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "amount_changed"))
        self.assertFalse(additions(self.cast).exists())
        self.assertFalse(EmployeePayment.objects.filter(employee=self.cast).exists())

    def test_after_partial_payment(self):
        """一部を渡したあとの残りにもプラスできる（厚生費はプラスした分の 10% だけ追加で引く）"""
        self.assertEqual(pay(self.manager, self.cast, self.today, amount=5000).status_code, 201)   # 5,000 ＋ 厚生費 872
        row = self.preview(1000).json()["rows"][0]
        # 残り 2,848 ＋ 1,000 = 3,848 − 厚生費の残り 100（9,720 の 10% 972 − 引いた 872）= 3,748 → 3,740
        self.assertEqual(D(row["remaining_amount"]), D(3740))
        r = pay(self.manager, self.cast, self.today, addition=1000, expected_amount="3740")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(payout(self.manager, self.cast, self.today)["status"], "paid")

    def test_void_reverses_addition(self):
        r = pay(self.manager, self.cast, self.today, addition=7000, expected_amount="14140")
        mv_id = r.json()["cash_movement_id"]
        r = self.owner.post(f"/api/cash/movements/{mv_id}/void", {"reason": "まちがい"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        entries = list(additions(self.cast))
        self.assertEqual([(e.amount, e.business_date) for e in entries], [(D(7000), self.today), (D(-7000), self.today)])
        self.assertEqual(entries[1].reversal_of_id, entries[0].id)
        row = payout(self.manager, self.cast, self.today)
        self.assertEqual((row["status"], D(row["gross_amount"]), D(row["addition_amount"]), D(row["remaining_amount"])), ("ready", D(8720), D(0), D(7840)))
        # 渡し直すとき、また別にプラスできる
        r = pay(self.manager, self.cast, self.today, addition=2000, expected_amount="9640")   # 10,720 − 厚生費 1,072 = 9,648 → 9,640
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(D(payout(self.manager, self.cast, self.today)["addition_amount"]), D(2000))

    def test_settlement_does_not_deduct_twice(self):
        """締め払いの厚生費もプラスした額を含めた報酬にかけ、日払いで引いた分は二重に引かない"""
        yesterday = self.today - timedelta(days=1)
        work(self.fx.store, self.cast, yesterday, hours=4, back=2720)
        self.assertEqual(pay(self.manager, self.cast, self.today, addition=7000, expected_amount="14140").status_code, 201)
        r = self.manager.get(f"/api/staff/settlements?employee={self.cast.id}&from={yesterday.isoformat()}&to={self.today.isoformat()}")
        self.assertEqual(r.status_code, 200, r.content)
        # 期間の報酬 8,720 ＋ 15,720 = 24,440。厚生費は 10% = 2,444 − 日払いで引いた 1,572 = 872
        self.assertEqual((D(r.json()["remaining_gross"]), [(d["label"], D(d["amount"])) for d in r.json()["deductions"]][0]), (D(8720), ("厚生費", D(872))))

    # --- 断る --------------------------------------------------------------------------------
    def test_validation(self):
        for bad in ("abc", "0.5", "-100", "2000000"):
            r = pay(self.manager, self.cast, self.today, addition=bad, expected_amount="7840")
            self.assertEqual(r.status_code, 400, (bad, r.content))
            self.assertEqual(self.preview(bad).status_code, 400, bad)
        # 「金額を変えて渡す」とは一緒に使えない
        r = pay(self.manager, self.cast, self.today, addition=1000, amount=3000)
        self.assertEqual(r.status_code, 400, r.content)
        # 見込みは 1 人ずつ
        r = self.manager.get(f"/api/staff/daily-payouts?date={self.today.isoformat()}&addition=1000")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertFalse(additions(self.cast).exists())
        self.assertFalse(EmployeePayment.objects.filter(employee=self.cast).exists())

    def test_daily_settlement_plan_is_rejected(self):
        c = contract(self.fx, self.cast, period="monthly")
        CastContract.objects.filter(id=c.id).update(payment_method="mixed", daily_pay_amount=D(5000))
        self.assertFalse(payout(self.manager, self.cast, self.today)["payout_addition"])   # 確認画面に「プラスする」を出さない
        r = pay(self.manager, self.cast, self.today, addition=1000)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "addition_not_daily"))
        self.assertFalse(additions(self.cast).exists())

    def test_addition_after_fully_paid(self):
        """渡し済みで未渡しがなくても、プラスした分だけを渡せる。取り消すとプラスだけが戻る"""
        self.assertEqual(pay(self.manager, self.cast, self.today, expected_amount="7840").status_code, 201)
        r = pay(self.manager, self.cast, self.today)   # プラスなしでは渡せない
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "nothing_to_pay"))
        row = self.preview(10000).json()["rows"][0]
        # 厚生費は 18,720 の 10% = 1,872 − 引いた 872 = 1,000 → 9,000
        self.assertEqual((D(row["remaining_gross"]), D(row["remaining_amount"])), (D(10000), D(9000)))
        [o] = row["tax"]["deduction_options"]
        self.assertEqual((o["checked"], o["done"], D(o["amount"])), (True, False, D(1000)))
        r = pay(self.manager, self.cast, self.today, addition=10000, expected_amount="9000", deductions=["welfare"])
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(D(r.json()["amount"]), D(9000))
        row = payout(self.manager, self.cast, self.today)
        self.assertEqual((row["status"], D(row["paid_amount"]), D(row["addition_amount"])), ("paid", D(16840), D(10000)))
        v = self.owner.post(f"/api/cash/movements/{r.json()['cash_movement_id']}/void", {"reason": "まちがい"}, format="json")
        self.assertEqual(v.status_code, 200, v.content)
        row = payout(self.manager, self.cast, self.today)
        self.assertEqual((row["status"], D(row["paid_amount"]), D(row["addition_amount"])), ("paid", D(7840), D(0)))

    def test_company_not_in_list_cannot_add(self):
        other = standard_fixture("s2", company_code="c2")
        client = client_for(other.users["manager"], other.store)
        cast = other.employees["cast1"]
        day = current_open_day(other.store).date
        work(other.store, cast, day, hours=4)
        r = client.get(f"/api/staff/daily-payouts?date={day.isoformat()}")
        self.assertFalse(r.json()["payout_addition"])
        self.assertFalse(next(x for x in r.json()["rows"] if x["employee_id"] == cast.id)["payout_addition"])
        r = client.get(f"/api/staff/daily-payouts?date={day.isoformat()}&employee={cast.id}&addition=1000")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "payout_addition_disabled"))
        r = client.post("/api/staff/daily-payouts/pay", {"employee_id": cast.id, "work_date": day.isoformat(), "addition": 1000}, format="json", **key())
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (403, "payout_addition_disabled"))
        self.assertFalse(additions(cast).exists())
        self.assertFalse(EmployeePayment.objects.filter(employee=cast).exists())
        # プラスなしの「渡した」はこれまでどおり
        r = client.post("/api/staff/daily-payouts/pay", {"employee_id": cast.id, "work_date": day.isoformat()}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)

    def test_other_store_employee_is_rejected(self):
        """別の店舗（別の会社）の従業員の ID では、見込みも渡すのも断る"""
        other = standard_fixture("s2", company_code="c2")
        cast = other.employees["cast1"]
        work(other.store, cast, current_open_day(other.store).date, hours=4)
        self.assertEqual(self.preview(1000, emp=cast).status_code, 404)
        r = pay(self.manager, cast, self.today, addition=1000)
        self.assertEqual(r.status_code, 400, r.content)
        self.assertFalse(additions(cast).exists())
        self.assertFalse(EmployeePayment.objects.filter(employee=cast).exists())
