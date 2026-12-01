"""
日払いの額をその日に決める店舗（店舗設定 daily_pay_custom）。

- 設定がオフの店舗はこれまでどおり（その日の全額がお渡し待ちになる）。
- オンの店舗は、退勤してもお渡し待ちにならず、レジ締めの「未渡し」にも出ない。月の残りの範囲で、その日に決めた額を渡せる
  （渡さない日があってもよい。数日分をまとめて渡せる）。
- 月末の残りは、翌月に「締め払い」で渡す。翌月の日払いの上限には入らない。
- 控除（店舗の控除項目）・源泉所得税は締め払いと同じ計算で、一部だけ渡すときも合計が合う。
- PC の「日ごとの内訳」で、その日の報酬・渡した額・累計・残りが分かる。
金額・率はこのテストの中で決めた値（時給設定・店舗設定）で、アプリの定数ではない。
勤務日は「先月の 13〜15 日」を使い、営業中の営業日の日付をその日に合わせる（月初に実行しても、同じ月の中で数日分を積めるように）。
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal

from django.test import TestCase

from apps.accounting.models import CastContract, WithholdingRecord
from apps.accounting.tests.helpers import contract, key, make_taxpayer, pay, payout, prev_month_first, work
from apps.cash.models import BusinessDay, CashMovement
from apps.cash.services import current_open_day, precheck
from apps.core.business_date import TOKYO
from apps.core.models import AuditLog, StoreSettings
from apps.core.testing import add_employee, client_for, make_store, standard_fixture
from apps.staff.models import EmployeePayment, Shift

D = Decimal
WELFARE = [{"code": "welfare", "label": "厚生費", "percent": "10", "default_on": True}]
CUSTOM = "/api/staff/daily-payouts/custom"


class CustomDailyPayTests(TestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.store = self.fx.store
        self.owner = client_for(self.fx.users["owner"], self.store)
        self.manager = client_for(self.fx.users["manager"], self.store)
        self.cast = self.fx.employees["cast1"]     # 時給 1,500
        self.cast2 = self.fx.employees["cast2"]    # 時給 1,500
        self.boy = self.fx.employees["staff1"]     # 時給 1,200
        self.ms = prev_month_first()
        self.d1, self.d2, self.d3 = self.ms.replace(day=13), self.ms.replace(day=14), self.ms.replace(day=15)
        self.me = (self.ms.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        self.next_day = self.me + timedelta(days=1)   # 翌月の 1 日
        self.open_on(self.d3)

    # --- 部品 ---------------------------------------------------------------------------------
    def open_on(self, d):
        """営業中の営業日の日付を d にする（その日の営業として渡す）。"""
        BusinessDay.objects.filter(store=self.store, status="open").update(date=d)

    def custom(self, on=True):
        StoreSettings.objects.filter(store=self.store).update(daily_pay_custom=on)
        self.store.refresh_from_db()

    def deductions(self, items=WELFARE):
        StoreSettings.objects.filter(store=self.store).update(payout_deductions=items)

    def give(self, emp, amount, client=None, **extra):
        return (client or self.manager).post(CUSTOM, {"employee_id": emp.id, "amount": amount, **extra}, format="json", **key())

    def month(self, emp, **params):
        r = self.manager.get(CUSTOM, {"employee": emp.id, **params})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["month"]

    def statement(self, emp, f, t):
        r = self.owner.get("/api/staff/statements", {"from": f.isoformat(), "to": t.isoformat(), "employee": emp.id})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()[0]

    def theoretical(self):
        return D(self.manager.get("/api/cash/current").json()["day"]["summary"]["theoretical_cash"])

    def three_days(self):
        """13・14 日に 4 時間ずつ、15 日に 4 時間＋バック 2,000（累計 20,000）。"""
        work(self.store, self.cast, self.d1, hours=4)
        work(self.store, self.cast, self.d2, hours=4)
        work(self.store, self.cast, self.d3, hours=4, back=2000)

    # --- 1. 設定 -------------------------------------------------------------------------------
    def test_setting_is_off_by_default_and_changes_nothing(self):
        self.assertFalse(self.manager.get("/api/store/settings").json()["daily_pay_custom"])
        work(self.store, self.cast, self.d3, hours=4)
        row = payout(self.manager, self.cast, self.d3)
        self.assertEqual((row["status"], row["pay_plan"], D(row["daily_due_amount"])), ("ready", "daily", D(6000)))
        self.assertNotIn("month", row)
        lst = self.manager.get(f"/api/staff/daily-payouts?date={self.d3.isoformat()}").json()
        self.assertEqual((lst["daily_pay_custom"], lst["custom_totals"]["count"], lst["totals"]["unpaid_count"]), (False, 0, 1))
        # オフの店舗では、額を決めて渡す API は使えない
        r = self.give(self.cast, 3000)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "not_custom_pay"))
        self.assertEqual(self.manager.get(CUSTOM, {"employee": self.cast.id}).status_code, 409)
        self.assertFalse(EmployeePayment.objects.exists())

    def test_setting_can_be_turned_on_from_store_settings(self):
        r = self.manager.put("/api/store/settings", {"daily_pay_custom": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["daily_pay_custom"])
        work(self.store, self.cast, self.d3, hours=4)
        self.assertEqual(payout(self.manager, self.cast, self.d3)["pay_plan"], "daily_custom")

    # --- 2. お渡し待ちにしない・数日分をまとめて渡す -----------------------------------------------
    def test_not_due_and_pay_any_amount_within_month_balance(self):
        self.custom()
        self.three_days()
        work(self.store, self.cast2, self.d3, hours=4)    # 今日は受け取らない子
        row = payout(self.manager, self.cast, self.d3)
        self.assertEqual((row["status"], row["pay_plan"], D(row["daily_due_amount"]), row["tax"]), ("custom", "daily_custom", D(0), None))
        self.assertEqual(D(row["gross_amount"]), D(8000))          # 今日の報酬
        m = row["month"]
        self.assertEqual((m["period_start"], m["period_end"]), (self.ms.isoformat(), self.d3.isoformat()))
        self.assertEqual((D(m["gross_amount"]), D(m["paid_amount"]), D(m["balance_amount"]), D(m["available_amount"])), (D(20000), D(0), D(20000), D(20000)))
        self.assertEqual(D(m["previous"]["balance_amount"]), D(0))
        lst = self.manager.get(f"/api/staff/daily-payouts?date={self.d3.isoformat()}").json()
        self.assertTrue(lst["daily_pay_custom"])
        self.assertEqual((lst["totals"]["unpaid_count"], D(lst["totals"]["remaining"])), (0, D(0)))
        self.assertEqual((lst["custom_totals"]["count"] >= 2, D(lst["custom_totals"]["available"])), (True, D(26000)))
        # レジ締めの「未渡し」に出ない（だれにも渡していなくても）
        self.assertFalse(any(w["code"] == "unpaid_payouts" for w in precheck(current_open_day(self.store))))
        # これまでの「渡した」（その日の全額）は使わない
        r = pay(self.manager, self.cast, self.d3, expected_amount=row["remaining_amount"])
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "custom_pay"))
        # 上限は月の残り。0 円・円未満・上限超えは拒否
        for bad in (0, -1, "1000.5", "abc", 20001):
            self.assertEqual(self.give(self.cast, bad).status_code, 400, bad)
        self.assertFalse(CashMovement.objects.exists())
        # 3 日目に、今日の報酬（8,000）より多い 15,000 をまとめて渡す
        before = self.theoretical()
        r = self.give(self.cast, 15000, expected_available=m["available_amount"])
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual((D(body["amount"]), D(body["gross_amount"]), D(body["withholding_amount"]), D(body["other_deduction_amount"])),
                         (D(15000), D(15000), D(0), D(0)))
        self.assertEqual(self.theoretical(), before - D(15000))    # レジの現金から出る
        mv = CashMovement.objects.get(id=body["cash_movement_id"])
        self.assertEqual((mv.kind, mv.amount, mv.employee_id, mv.business_day.date), ("daily_pay", D(15000), self.cast.id, self.d3))
        ep = EmployeePayment.objects.get(id=body["payment_id"])
        self.assertEqual((ep.kind, ep.method, ep.amount, ep.business_date, ep.work_date, ep.period_end, ep.cash_movement_id),
                         ("daily", "cash", D(15000), self.d3, self.d3, None, mv.id))
        self.assertFalse(WithholdingRecord.objects.exists())       # 源泉所得税を差し引かない店舗（既定）は明細を作らない
        self.assertTrue(AuditLog.objects.filter(action="payout.daily_custom").exists())
        self.assertEqual((D(body["month"]["paid_amount"]), D(body["month"]["available_amount"])), (D(15000), D(5000)))
        row = payout(self.manager, self.cast, self.d3)
        self.assertEqual((row["status"], D(row["paid_amount"]), len(row["payments"])), ("custom", D(15000), 1))   # 今日渡した分
        s = self.statement(self.cast, self.ms, self.d3)
        self.assertEqual((s["pay_plan"], D(s["gross_amount"]), D(s["paid_amount"]), D(s["balance_amount"])), ("daily_custom", D(20000), D(15000), D(5000)))
        self.assertIn("その日に額を決める", s["payment_method_label"])
        # 日払い精算書（PDF）は、その日に渡した分で出せる
        r = self.owner.get("/api/accounting/daily-payouts.pdf", {"date": self.d3.isoformat(), "employee": self.cast.id})
        self.assertEqual((r.status_code, r["Content-Type"]), (200, "application/pdf"), r.content[:200])
        self.assertEqual(self.owner.get("/api/accounting/daily-payouts.pdf", {"date": self.d3.isoformat()}).status_code, 200)
        # 残りより多くは渡せない。受け取らなかった子の残りはそのまま
        self.assertEqual(self.give(self.cast, 5001).status_code, 400)
        self.assertEqual(D(self.month(self.cast2)["available_amount"]), D(6000))
        self.assertFalse(any(w["code"] == "unpaid_payouts" for w in precheck(current_open_day(self.store))))

    # --- 3. 月末の残りは翌月に締め払いで渡す -------------------------------------------------------
    def test_month_end_balance_is_paid_next_month_by_settlement(self):
        self.custom()
        self.three_days()
        self.assertEqual(self.give(self.cast, 15000).status_code, 201)
        # 翌月の営業日: 日払いの上限は今月の分だけ（先月の残り 5,000 は入らない）
        self.open_on(self.next_day)
        work(self.store, self.cast, self.next_day, hours=2)        # 3,000
        row = payout(self.manager, self.cast, self.next_day)
        m = row["month"]
        self.assertEqual((m["period_start"], D(m["gross_amount"]), D(m["available_amount"])), (self.next_day.isoformat(), D(3000), D(3000)))
        self.assertEqual((m["previous"]["period_start"], m["previous"]["period_end"], D(m["previous"]["balance_amount"])),
                         (self.ms.isoformat(), self.me.isoformat(), D(5000)))
        lst = self.manager.get(f"/api/staff/daily-payouts?date={self.next_day.isoformat()}").json()
        self.assertEqual((lst["custom_totals"]["previous_count"], D(lst["custom_totals"]["previous_balance"])), (1, D(5000)))
        self.assertEqual(self.give(self.cast, 5000).status_code, 400)
        # 先月の残りは「締め払い」でレジの現金から渡す
        last = self.statement(self.cast, self.ms, self.me)
        self.assertEqual((D(last["gross_amount"]), D(last["paid_amount"]), D(last["balance_amount"])), (D(20000), D(15000), D(5000)))
        before = self.theoretical()
        r = self.owner.post("/api/staff/settlements/pay", {"employee_id": self.cast.id, "from": self.ms.isoformat(), "to": self.me.isoformat(),
                                                             "method": "cash", "expected_amount": "5000"}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((D(r.json()["amount"]), self.theoretical()), (D(5000), before - D(5000)))
        ep = EmployeePayment.objects.get(id=r.json()["payment_id"])
        self.assertEqual((ep.kind, ep.business_date, ep.period_start, ep.period_end), ("settlement", self.next_day, self.ms, self.me))
        # 先月の残りは 0。今月の集計・日払いの上限は変わらない
        self.assertEqual(D(self.statement(self.cast, self.ms, self.me)["balance_amount"]), D(0))
        m = self.month(self.cast)
        self.assertEqual((D(m["paid_amount"]), D(m["available_amount"])), (D(0), D(3000)))
        self.assertEqual(D(payout(self.manager, self.cast, self.next_day)["month"]["previous"]["balance_amount"]), D(0))
        self.assertEqual(self.give(self.cast, 3000).status_code, 201)
        self.assertEqual(D(self.statement(self.cast, self.next_day, self.next_day)["balance_amount"]), D(0))

    # --- 4. 控除（店舗の控除項目 10%・最初からチェック） --------------------------------------------
    def test_store_deduction_is_taken_once_across_partial_payments(self):
        self.custom()
        self.deductions()
        self.three_days()                                          # 累計 20,000 → 厚生費 2,000 → 残り 18,000
        m = self.month(self.cast)
        self.assertEqual((D(m["balance_amount"]), D(m["other_deduction_amount"]), D(m["available_amount"])), (D(20000), D(2000), D(18000)))
        self.assertEqual([(d["code"], D(d["amount"])) for d in m["deductions"]], [("welfare", D(2000))])
        # チェックを外したときの計算（控除なし）
        self.assertEqual(D(self.month(self.cast, deductions="")["available_amount"]), D(20000))
        self.assertEqual(self.give(self.cast, 18001).status_code, 400)
        # 5,000 だけ渡す: この時点までの厚生費 2,000 をこの支払いで引く（報酬 7,000 を精算）
        r = self.give(self.cast, 5000)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((D(r.json()["amount"]), D(r.json()["gross_amount"]), D(r.json()["other_deduction_amount"])), (D(5000), D(7000), D(2000)))
        ep = EmployeePayment.objects.get(id=r.json()["payment_id"])
        self.assertEqual((ep.amount, ep.deduction_amount, ep.deduction_items[0]["code"]), (D(5000), D(2000), "welfare"))
        m = self.month(self.cast)
        self.assertEqual((D(m["balance_amount"]), D(m["other_deduction_amount"]), D(m["available_amount"])), (D(13000), D(0), D(13000)))
        # 次の日も働くと、増えた分の厚生費だけが引かれる（6,000 の 10% = 600）
        d4 = self.d3 + timedelta(days=1)
        self.open_on(d4)
        work(self.store, self.cast, d4, hours=4)
        m = self.month(self.cast)
        self.assertEqual((D(m["gross_amount"]), D(m["balance_amount"]), D(m["other_deduction_amount"]), D(m["available_amount"])),
                         (D(26000), D(19000), D(600), D(18400)))
        # 残りを全部渡す → 残り 0。渡した額＋控除 = 報酬の累計
        r = self.give(self.cast, 18400, expected_available="18400")
        self.assertEqual(r.status_code, 201, r.content)
        s = self.statement(self.cast, self.ms, d4)
        self.assertEqual((D(s["paid_amount"]), D(s["deducted_amount"]), D(s["balance_amount"])), (D(23400), D(2600), D(0)))
        r = self.give(self.cast, 1)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "nothing_to_pay"))

    # --- 5. 源泉所得税（ホステス報酬・確認済み） -----------------------------------------------------
    def test_hostess_withholding_is_calculated_for_partial_payment(self):
        make_taxpayer(self.fx)                                     # 源泉所得税を差し引く店舗にする
        contract(self.fx, self.cast, period="monthly")             # ホステス報酬（確認済み）・支払方法は日払い
        self.custom()
        work(self.store, self.cast, self.d1, hours=4)
        work(self.store, self.cast, self.d2, hours=4)
        work(self.store, self.cast, self.d3, hours=4, back=100000)  # 累計 118,000
        m = self.month(self.cast)
        self.assertEqual((m["category"], m["withholding_status"]), ("hostess_fee", "calculated"))
        tax_all = D(m["withholding_amount"])
        self.assertGreater(tax_all, 0)                             # 控除（5,000円×15日）を超えた分にかかる
        self.assertEqual(D(m["available_amount"]), D(118000) - tax_all)
        # 一部（100,000）だけ渡す: 手渡し額はぴったり 100,000、精算する報酬 = 手渡し額＋源泉所得税
        r = self.give(self.cast, 100000)
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual(D(body["amount"]), D(100000))
        self.assertGreater(D(body["withholding_amount"]), 0)
        self.assertEqual(D(body["gross_amount"]), D(100000) + D(body["withholding_amount"]))
        rec = WithholdingRecord.objects.get(payment_id=body["payment_id"])
        self.assertEqual((rec.status, rec.period_start, rec.period_end, rec.withholding_amount, rec.net_amount),
                         ("calculated", self.ms, self.d3, D(body["withholding_amount"]), D(100000)))
        ep = EmployeePayment.objects.get(id=body["payment_id"])
        self.assertEqual(ep.withholding_amount, rec.withholding_amount)
        # 残りを全部渡すと残り 0。源泉所得税の合計は、まとめて渡したときと 1 円以内（支払いごとに円未満を切り捨てるため）
        m = self.month(self.cast)
        r = self.give(self.cast, m["available_amount"])
        self.assertEqual(r.status_code, 201, r.content)
        s = self.statement(self.cast, self.ms, self.d3)
        self.assertEqual(D(s["balance_amount"]), D(0))
        self.assertEqual(D(s["paid_amount"]) + D(s["withheld_amount"]), D(118000))
        self.assertLessEqual(abs(D(s["withheld_amount"]) - tax_all), D(1))

    # --- 6. 対象の人・拒否する操作 ------------------------------------------------------------------
    def test_contract_monthly_and_fixed_daily_people_keep_their_plan(self):
        self.custom()
        c = contract(self.fx, self.boy, category="salary", period="monthly", contract_type="employment")
        CastContract.objects.filter(id=c.id).update(payment_method="monthly_cash")
        c2 = contract(self.fx, self.cast2, period="monthly")
        CastContract.objects.filter(id=c2.id).update(payment_method="mixed", daily_pay_amount=D(3000))
        work(self.store, self.boy, self.d3, hours=5)
        work(self.store, self.cast2, self.d3, hours=4)
        self.assertEqual(payout(self.manager, self.boy, self.d3)["pay_plan"], "monthly")
        self.assertEqual(payout(self.manager, self.cast2, self.d3)["pay_plan"], "daily_settlement")
        for emp in (self.boy, self.cast2):
            r = self.give(emp, 1000)
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "not_custom_pay"), emp.display_name)
        self.assertFalse(CashMovement.objects.exists())

    def test_cannot_pay_while_working_or_without_wage(self):
        self.custom()
        work(self.store, self.cast, self.d2, hours=4)
        ci = datetime.combine(self.d3, time(20, 0), tzinfo=TOKYO)
        sh = Shift.objects.create(employee=self.cast, store=self.store, business_date=self.d3, clock_in=ci)
        r = self.give(self.cast, 1000)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "still_working"))
        Shift.objects.filter(id=sh.id).update(clock_out=ci + timedelta(hours=2))
        self.assertEqual(self.give(self.cast, 1000).status_code, 201)
        # 時給が未設定の勤務がある人は、設定するまで渡せない
        nowage = add_employee(self.fx, "nowage", wage=None)
        work(self.store, nowage, self.d3, hours=3, back=5000)
        self.assertEqual(payout(self.manager, nowage, self.d3)["status"], "missing_wage")
        r = self.give(nowage, 1000)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "missing_wage"))

    def test_other_store_and_other_company_ids_are_rejected(self):
        self.custom()
        self.three_days()
        other = standard_fixture("x1", company_code="cx")          # 別の会社
        StoreSettings.objects.filter(store=other.store).update(daily_pay_custom=True)
        stranger = other.employees["cast1"]
        work(other.store, stranger, self.d3, hours=4)
        sibling = make_store("s2", company=self.fx.company)        # 同じ会社の別の店舗
        StoreSettings.objects.filter(store=sibling.store).update(daily_pay_custom=True)
        elsewhere = add_employee(sibling, "elsewhere")
        work(sibling.store, elsewhere, self.d3, hours=4)
        # 別の会社の従業員 ID
        self.assertEqual(self.give(stranger, 1000).status_code, 400)
        self.assertEqual(self.manager.get(CUSTOM, {"employee": stranger.id}).status_code, 404)
        days = {"from": self.ms.isoformat(), "to": self.d3.isoformat()}
        self.assertEqual(self.owner.get("/api/staff/statements/days", {"employee": stranger.id, **days}).status_code, 404)
        # 同じ会社の別の店舗だけの従業員: この店舗の報酬がないので渡せない。店長は内訳も見られない
        r = self.give(elsewhere, 1000)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "nothing_to_pay"))
        self.assertEqual(self.manager.get(CUSTOM, {"employee": elsewhere.id}).status_code, 403)
        # 所属していない店舗を X-Store-Id に指定
        outsider = client_for(self.fx.users["manager"], other.store)
        self.assertEqual(outsider.post(CUSTOM, {"employee_id": stranger.id, "amount": 1000}, format="json", **key()).status_code, 403)
        self.assertEqual(outsider.get(CUSTOM, {"employee": stranger.id}).status_code, 403)
        self.assertEqual(outsider.get("/api/staff/statements/days", {"employee": stranger.id, **days}).status_code, 403)
        # 権限のない人（キャスト）
        cast_client = client_for(self.fx.users["cast"], self.store)
        self.assertEqual(cast_client.post(CUSTOM, {"employee_id": self.cast.id, "amount": 1000}, format="json", **key()).status_code, 403)
        self.assertEqual(cast_client.get("/api/staff/statements/days", {"employee": self.cast.id, **days}).status_code, 403)
        self.assertFalse(CashMovement.objects.exists())

    def test_double_tap_stale_screen_and_void(self):
        self.custom()
        self.three_days()
        k = key()
        body = {"employee_id": self.cast.id, "amount": 10000, "expected_available": "20000"}
        r1 = self.manager.post(CUSTOM, body, format="json", **k)
        r2 = self.manager.post(CUSTOM, body, format="json", **k)   # 二重タップ・再送
        self.assertEqual((r1.status_code, r2.status_code), (201, 201))
        self.assertEqual(r1.json()["payment_id"], r2.json()["payment_id"])
        self.assertEqual(EmployeePayment.objects.count(), 1)
        # 古い画面（残り 20,000 のまま）からもう一度渡そうとすると拒否
        r = self.give(self.cast, 10000, expected_available="20000")
        self.assertEqual((r.status_code, r.json()["error"]["code"], D(r.json()["error"]["details"]["available_amount"])), (409, "amount_changed", D(10000)))
        self.assertEqual(EmployeePayment.objects.count(), 1)
        # 取り消すと残りが戻る（レジの出金も取消）
        before = self.theoretical()
        r = self.manager.post(f"/api/cash/movements/{r1.json()['cash_movement_id']}/void", {"reason": "渡していなかった"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.theoretical(), before + D(10000))
        self.assertTrue(EmployeePayment.objects.get().is_voided)
        self.assertEqual(D(self.month(self.cast)["available_amount"]), D(20000))
        self.assertEqual(D(payout(self.manager, self.cast, self.d3)["paid_amount"]), D(0))

    # --- 7. PC: 日ごとの内訳（累計・渡した額・残り） ---------------------------------------------------
    def test_statement_days_show_daily_gross_paid_and_running_balance(self):
        self.custom()
        self.three_days()
        self.open_on(self.d2)
        self.assertEqual(self.give(self.cast, 4000).status_code, 201)      # 14 日に 4,000
        self.open_on(self.d3)
        self.assertEqual(self.give(self.cast, 10000).status_code, 201)     # 15 日に 10,000
        r = self.owner.get("/api/staff/statements/days", {"employee": self.cast.id, "from": self.ms.isoformat(), "to": self.me.isoformat()})
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        rows = [(x["date"], D(x["gross_amount"]), D(x["cumulative_gross"]), D(x["paid_amount"]), D(x["balance_amount"])) for x in body["days"]]
        self.assertEqual(rows, [
            (self.d1.isoformat(), D(6000), D(6000), D(0), D(6000)),
            (self.d2.isoformat(), D(6000), D(12000), D(4000), D(8000)),
            (self.d3.isoformat(), D(8000), D(20000), D(10000), D(6000)),
        ])
        self.assertEqual((D(body["days"][2]["wage_amount"]), D(body["days"][2]["back_amount"]), body["days"][2]["worked_minutes"]), (D(6000), D(2000), 240))
        self.assertEqual([p["kind"] for p in body["days"][1]["payments"]], ["daily"])
        # 合計は支払集計と同じ
        self.assertEqual((D(body["statement"]["gross_amount"]), D(body["statement"]["paid_amount"]), D(body["statement"]["balance_amount"])),
                         (D(20000), D(14000), D(6000)))
        # 翌月に締め払いで渡すと、先月の最終日の行に入り、残りが 0 になる
        self.open_on(self.next_day)
        r = self.owner.post("/api/staff/settlements/pay", {"employee_id": self.cast.id, "from": self.ms.isoformat(), "to": self.me.isoformat(),
                                                             "method": "cash"}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        body = self.owner.get("/api/staff/statements/days", {"employee": self.cast.id, "from": self.ms.isoformat(), "to": self.me.isoformat()}).json()
        last = body["days"][-1]
        self.assertEqual((last["date"], D(last["paid_amount"]), D(last["balance_amount"])), (self.me.isoformat(), D(6000), D(0)))
        self.assertEqual((last["payments"][0]["kind"], last["payments"][0]["paid_on"]), ("settlement", self.next_day.isoformat()))
        # 期間の指定がおかしいときは拒否
        self.assertEqual(self.owner.get("/api/staff/statements/days", {"employee": self.cast.id, "from": self.me.isoformat(), "to": self.ms.isoformat()}).status_code, 400)
        self.assertEqual(self.owner.get("/api/staff/statements/days", {"employee": self.cast.id}).status_code, 400)

    # --- 8. 本人の画面 ----------------------------------------------------------------------------
    def test_own_view_shows_month_balance(self):
        self.custom()
        self.three_days()
        self.assertEqual(self.give(self.cast, 5000).status_code, 201)
        cast_client = client_for(self.fx.users["cast"], self.store)
        data = cast_client.get("/api/staff/me").json()
        if "today_payout" in data:   # 自分の支払いを見る権限があるとき
            self.assertEqual(data["today_payout"]["pay_plan"], "daily_custom")
            self.assertEqual((D(data["today_payout"]["month"]["gross_amount"]), D(data["today_payout"]["month"]["available_amount"])), (D(20000), D(15000)))
