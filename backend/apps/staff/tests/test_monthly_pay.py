"""
月払い（月末締め）の人・ドライバーの送り・締め払い（レジの現金から）・月末の未払金。

- 契約の支払方法が月払いの人は、日払いの画面で「お渡し待ち」にならず、レジ締めの「未渡し」にも出ない。「渡した」も拒否する。
- ドライバーは 時給 × 勤務時間 ＋ 送り件数 × 送り 1 件の額（時給と同じく適用開始日で切り替える）。
- 締め払いは期間の残額から店舗の控除（例: 10%）を引いてレジの現金から渡せる。支払集計ではその期間に数え、翌月には入らない。
- 仕訳: 月末に 報酬 ／ 未払金、翌月の締め払いで 未払金 ／ 現金・雑収入（控除）。
金額・率はこのテストの中で決めた値（店舗設定・時給設定）で、アプリの定数ではない。
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal

from django.test import TestCase

from apps.accounting.models import CastContract, Journal
from apps.accounting.tests.helpers import contract, key, make_taxpayer, pay, payout, work
from apps.analytics.reports import pay_rows
from apps.cash.models import CashMovement
from apps.cash.services import current_open_day, precheck
from apps.core.business_date import TOKYO, current_business_date
from apps.core.models import StoreSettings
from apps.core.testing import add_employee, client_for, standard_fixture
from apps.staff.models import EmployeePayment, Shift, WageSetting

D = Decimal
WELFARE = [{"code": "welfare", "label": "厚生費", "percent": "10", "default_on": True}]


def close_day(client):
    s = client.get("/api/cash/current").json()["day"]["summary"]
    r = client.post("/api/cash/close", {"counted_cash": s["theoretical_cash"], "next_day_float": "0"}, format="json", **key())
    assert r.status_code == 200, r.content
    return r.json()


class MonthlyPayTests(TestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.owner = client_for(self.fx.users["owner"], self.fx.store)
        self.manager = client_for(self.fx.users["manager"], self.fx.store)
        self.cast = self.fx.employees["cast1"]     # 時給 1,500・契約なし（全額日払い）
        self.boy = self.fx.employees["staff1"]     # 時給 1,200
        self.driver = add_employee(self.fx, "driver1", role="staff", wage=D(1300))
        WageSetting.objects.filter(employee=self.driver).update(per_send_amount=D(1000))
        self.today = current_open_day(self.fx.store).date
        # 先月（営業日で数える。月初の 0 時〜切替時刻のあいだでも「先月」がずれないように）
        bd = current_business_date(self.fx.store)
        self.me = bd.replace(day=1) - timedelta(days=1)
        self.ms = self.me.replace(day=1)

    def monthly(self, emp, method="monthly_cash", category="salary", confirmed=True):
        c = contract(self.fx, emp, category=category, confirmed=confirmed, period="monthly", contract_type="employment")
        CastContract.objects.filter(id=c.id).update(payment_method=method)
        return c

    def deductions(self, items=WELFARE):
        StoreSettings.objects.filter(store=self.fx.store).update(payout_deductions=items)

    def statement(self, emp, f, t):
        r = self.owner.get("/api/staff/statements", {"from": f.isoformat(), "to": t.isoformat(), "employee": emp.id})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()[0]

    def theoretical(self):
        return D(self.manager.get("/api/cash/current").json()["day"]["summary"]["theoretical_cash"])

    def settle(self, emp, f, t, **extra):
        return self.owner.post("/api/staff/settlements/pay", {"employee_id": emp.id, "from": f.isoformat(), "to": t.isoformat(), **extra},
                               format="json", **key())

    # --- 1. 月払いの人は日払いの対象にしない -------------------------------------------------
    def test_monthly_person_is_not_due_on_daily_payout_or_closing(self):
        self.monthly(self.boy)
        work(self.fx.store, self.boy, self.today, hours=5)    # 6,000（締めで渡す）
        work(self.fx.store, self.cast, self.today, hours=4)   # 6,000（日払い）
        row = payout(self.manager, self.boy, self.today)
        self.assertEqual((row["status"], row["pay_plan"], D(row["daily_due_amount"]), D(row["gross_amount"])), ("monthly", "monthly", D(0), D(6000)))
        self.assertEqual(row["payment_method_label"], "月払い（月末締め・レジ現金）")
        lst = self.manager.get(f"/api/staff/daily-payouts?date={self.today.isoformat()}").json()
        # お渡し待ち・お渡し合計は日払いのキャストだけ
        self.assertEqual((lst["totals"]["unpaid_count"], D(lst["totals"]["remaining"]), D(lst["totals"]["gross"])), (1, D(6000), D(6000)))
        r = pay(self.manager, self.boy, self.today, expected_amount=row["remaining_amount"])
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "monthly_pay"))
        self.assertFalse(CashMovement.objects.filter(employee=self.boy).exists())
        # レジ締めの「未渡し」はキャストだけ
        warn = next(w for w in precheck(current_open_day(self.fx.store)) if w["code"] == "unpaid_payouts")
        self.assertIn("1名", warn["message"])
        self.assertNotIn(self.boy.display_name, warn["message"])
        # キャストを渡せば「未渡し」は消える（月払いのボーイは残っていても出ない）
        cast_row = payout(self.manager, self.cast, self.today)
        self.assertEqual(pay(self.manager, self.cast, self.today, expected_amount=cast_row["remaining_amount"]).status_code, 201)
        self.assertFalse(any(w["code"] == "unpaid_payouts" for w in precheck(current_open_day(self.fx.store))))

    def test_contract_payment_method_is_validated(self):
        body = {"employee": self.boy.id, "contract_type": "employment", "start_date": "2026-01-01", "calc_period": "monthly", "payment_method": "monthly_cash"}
        r = self.owner.post("/api/accounting/contracts", body, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        r = self.owner.post("/api/accounting/contracts", {**body, "employee": self.driver.id, "payment_method": "weekly"}, format="json", **key())
        self.assertEqual(r.status_code, 400, r.content)

    # --- 2. ドライバーの送り -----------------------------------------------------------------
    def test_driver_send_count_at_clock_out_and_correction(self):
        r = self.manager.post("/api/staff/shifts/clock-in", {"employee_id": self.driver.id}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(D(r.json()["send_rate"]), D(1000))   # 退勤のときに送り件数を聞く人
        sid = r.json()["id"]
        r = self.manager.post(f"/api/staff/shifts/{sid}/clock-out", {"send_count": 3}, format="json", **key())
        self.assertEqual((r.status_code, r.json()["send_count"]), (200, 3))
        bd = Shift.objects.get(id=sid).business_date
        s = self.statement(self.driver, bd, bd)
        self.assertEqual((s["send_count"], D(s["send_amount"])), (3, D(3000)))
        self.assertEqual(D(s["gross_amount"]), D(s["wage_amount"]) + D(3000))
        # 勤怠の修正で直せる（履歴に残る）。マイナスは不可
        r = self.manager.post(f"/api/staff/shifts/{sid}/correct", {"send_count": 5, "reason": "送り件数の入れ間違い"}, format="json")
        self.assertEqual((r.status_code, r.json()["send_count"]), (200, 5))
        self.assertEqual((r.json()["corrections"][0]["before"]["send_count"], r.json()["corrections"][0]["after"]["send_count"]), (3, 5))
        r = self.manager.post(f"/api/staff/shifts/{sid}/correct", {"send_count": -1, "reason": "x"}, format="json")
        self.assertEqual(r.status_code, 400)
        # 送り 1 件の額がない人（キャスト）は件数を入れても 0 円・退勤で聞かない
        ci = datetime.combine(self.today, time(20, 0), tzinfo=TOKYO)
        sh = Shift.objects.create(employee=self.cast, store=self.fx.store, business_date=self.today, clock_in=ci, clock_out=ci + timedelta(hours=2), send_count=2)
        s = self.statement(self.cast, self.today, self.today)
        self.assertEqual((s["send_count"], D(s["send_amount"]), D(s["gross_amount"])), (2, D(0), D(3000)))
        self.assertIsNone(self.manager.get(f"/api/staff/shifts?from={sh.business_date}&employee={self.cast.id}").json()["shifts"][0]["send_rate"])

    def test_send_rate_follows_effective_date_and_reports(self):
        work(self.fx.store, self.driver, self.ms, hours=10)   # 先月: 13,000 ＋ 送り 2 件
        Shift.objects.filter(employee=self.driver, business_date=self.ms).update(send_count=2)
        # 今月から送り 1 件 1,500 円（先月の分は変わらない）
        r = self.owner.post(f"/api/staff/employees/{self.driver.id}/wages",
                            {"hourly_wage": "1300", "per_send_amount": "1500", "effective_from": self.today.isoformat()}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(D(self.owner.get(f"/api/staff/employees/{self.driver.id}/wages").json()["current_send"]), D(1500))
        work(self.fx.store, self.driver, self.today, hours=1)
        Shift.objects.filter(employee=self.driver, business_date=self.today).update(send_count=1)
        last = self.statement(self.driver, self.ms, self.me)
        self.assertEqual((D(last["wage_amount"]), D(last["send_amount"]), D(last["gross_amount"])), (D(13000), D(2000), D(15000)))
        now = self.statement(self.driver, self.today, self.today)
        self.assertEqual(D(now["send_amount"]), D(1500))
        # キャスト・スタッフ集計にも送りが入る（総支給額 = 時間報酬 ＋ 送り ＋ バック）
        rows = pay_rows(self.fx.store, self.ms, self.me, employee_ids={self.driver.id})
        r0 = rows[(self.driver.id, self.ms)]
        self.assertEqual((r0["send"], r0["send_count"], r0["gross"]), (D(2000), D(2), D(15000)))
        r = self.owner.post(f"/api/staff/employees/{self.driver.id}/wages",
                            {"hourly_wage": "1300", "per_send_amount": "-1", "effective_from": self.today.isoformat()}, format="json")
        self.assertEqual(r.status_code, 400)

    # --- 3. 締め払い（レジの現金から・控除 10%） ------------------------------------------------
    def test_settlement_from_register_with_store_deduction(self):
        self.deductions()
        self.monthly(self.boy)
        work(self.fx.store, self.boy, self.ms, hours=10)   # 先月 12,000
        self.assertEqual(D(self.statement(self.boy, self.ms, self.me)["balance_amount"]), D(12000))
        q = {"employee": self.boy.id, "from": self.ms.isoformat(), "to": self.me.isoformat()}
        pv = self.owner.get("/api/staff/settlements", q).json()
        self.assertEqual((D(pv["remaining_gross"]), D(pv["other_deduction_amount"]), D(pv["net_amount"])), (D(12000), D(1200), D(10800)))
        self.assertEqual([(o["code"], o["checked"]) for o in pv["deduction_options"]], [("welfare", True)])
        # チェックを外せば引かない（プレビュー）
        pv0 = self.owner.get("/api/staff/settlements", {**q, "deductions": ""}).json()
        self.assertEqual(D(pv0["net_amount"]), D(12000))
        # 画面の額と違えば拒否（古い画面での二重払い防止）
        r = self.settle(self.boy, self.ms, self.me, method="cash", expected_amount="12000")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "amount_changed"))
        before = self.theoretical()
        r = self.settle(self.boy, self.ms, self.me, method="cash", expected_amount="10800")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((D(r.json()["amount"]), D(r.json()["other_deduction_amount"])), (D(10800), D(1200)))
        # レジから 10,800 円出る（今日の営業日の出金）
        mv = CashMovement.objects.get(id=r.json()["cash_movement_id"])
        self.assertEqual((mv.kind, mv.amount, mv.business_day.date, mv.employee_id), ("daily_pay", D(10800), self.today, self.boy.id))
        self.assertEqual(self.theoretical(), before - D(10800))
        ep = EmployeePayment.objects.get(id=r.json()["payment_id"])
        self.assertEqual((ep.kind, ep.method, ep.business_date, ep.period_start, ep.period_end), ("settlement", "cash", self.today, self.ms, self.me))
        # 先月の残額は 0、今月の集計には入らない
        s = self.statement(self.boy, self.ms, self.me)
        self.assertEqual((D(s["paid_amount"]), D(s["deducted_amount"]), D(s["balance_amount"])), (D(10800), D(1200), D(0)))
        self.assertEqual(D(self.statement(self.boy, self.today, self.today)["paid_amount"]), D(0))
        # もう一度は渡せない
        r = self.settle(self.boy, self.ms, self.me, method="cash")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "nothing_to_pay"))

    def test_daily_cast_also_gets_store_deduction(self):
        """キャストの日払いにも同じ控除（最初からチェック）がかかる。"""
        self.deductions()
        work(self.fx.store, self.cast, self.today, hours=4)   # 6,000
        row = payout(self.manager, self.cast, self.today)
        self.assertEqual(D(row["remaining_amount"]), D(5400))
        r = pay(self.manager, self.cast, self.today, expected_amount=row["remaining_amount"])
        self.assertEqual((r.status_code, D(r.json()["amount"]), D(r.json()["other_deduction_amount"])), (201, D(5400), D(600)))

    def test_bank_settlement_keeps_register_and_other_store_ids_are_rejected(self):
        self.monthly(self.boy, method="monthly_bank")
        work(self.fx.store, self.boy, self.ms, hours=10)
        before = self.theoretical()
        r = self.settle(self.boy, self.ms, self.me, method="bank")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIsNone(r.json()["cash_movement_id"])
        self.assertEqual(self.theoretical(), before)
        self.assertEqual(D(self.statement(self.boy, self.ms, self.me)["balance_amount"]), D(0))
        # 別の会社（店舗）の従業員の ID は拒否
        other = standard_fixture("s2", "c2")
        stranger = other.employees["staff1"]
        r = self.settle(stranger, self.ms, self.me, method="cash")
        self.assertEqual(r.status_code, 404, r.content)
        r = self.owner.get("/api/staff/settlements", {"employee": stranger.id, "from": self.ms.isoformat(), "to": self.me.isoformat()})
        self.assertEqual(r.status_code, 404, r.content)
        # スタッフ（支払い権限なし）は締め払いできない
        staff = client_for(self.fx.users["staff"], self.fx.store)
        r = staff.post("/api/staff/settlements/pay", {"employee_id": self.boy.id, "from": self.ms.isoformat(), "to": self.me.isoformat()}, format="json", **key())
        self.assertEqual(r.status_code, 403)

    # --- 4. 仕訳: 月末に未払金、翌月の締め払いで消す --------------------------------------------
    def test_month_end_accrual_and_settlement_clears_it(self):
        tp = make_taxpayer(self.fx, name="個人 夜子", entity_type="sole_proprietor", withholding=False)
        self.deductions()
        self.monthly(self.boy, category="salary")
        work(self.fx.store, self.boy, self.ms, hours=10)   # 先月 12,000
        r = self.owner.post("/api/accounting/journals/build", {"from": str(self.ms), "to": str(self.today)}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        j = Journal.objects.get(taxpayer=tp, source_type="payroll_accrual", is_void=False)
        self.assertEqual((j.issue_date, j.source_id), (self.me, f"{self.fx.store.id}:{self.boy.id}:{self.me:%Y-%m}"))
        lines = {(ln["side"], ln["key"]): D(ln["amount"]) for ln in j.lines}
        self.assertEqual(lines, {("debit", "salary"): D(12000), ("credit", "accrued_card"): D(12000)})
        # 翌月（今日）にレジから締め払い → 締めた営業日の日次仕訳で 未払金 12,000 ／ 現金 10,800・雑収入 1,200
        r = self.settle(self.boy, self.ms, self.me, method="cash")
        self.assertEqual(r.status_code, 201, r.content)
        close_day(self.manager)
        r = self.owner.post("/api/accounting/journals/build", {"from": str(self.ms), "to": str(self.today)}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        daily = Journal.objects.get(taxpayer=tp, source_type="daily", is_void=False)
        dl = [(ln["side"], ln["key"], D(ln["amount"])) for ln in daily.lines]
        self.assertIn(("debit", "accrued_card", D(12000)), dl)
        self.assertIn(("credit", "cash", D(10800)), dl)
        self.assertIn(("credit", "other_deduction_income", D(1200)), dl)
        self.assertFalse(any(k == "salary" for _, k, _ in dl))   # 費用は先月の未払金の仕訳で計上済み
        gl = self.owner.get(f"/api/accounting/ledgers/general?account=accrued_card&from={self.ms}&to={self.today}").json()
        self.assertEqual(D(gl["closing"]), D(0))
        # 未払金の仕訳は作り直しても同じ（締め払いのあとも先月分は 12,000 のまま）
        self.assertEqual(Journal.objects.filter(taxpayer=tp, source_type="payroll_accrual", is_void=False).count(), 1)
        self.assertEqual(D(Journal.objects.get(taxpayer=tp, source_type="payroll_accrual").lines[0]["amount"]), D(12000))

    def test_no_accrual_for_daily_people_or_current_month(self):
        tp = make_taxpayer(self.fx, name="個人 夜子", entity_type="sole_proprietor", withholding=False)
        work(self.fx.store, self.cast, self.ms, hours=4)    # 日払いのキャスト（契約なし）
        self.monthly(self.boy)
        work(self.fx.store, self.boy, self.today, hours=4)  # 月払いだが今月はまだ終わっていない
        r = self.owner.post("/api/accounting/journals/build", {"from": str(self.ms), "to": str(self.today)}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(Journal.objects.filter(taxpayer=tp, source_type="payroll_accrual").exists())

    def test_accrual_is_voided_when_contract_is_no_longer_monthly(self):
        tp = make_taxpayer(self.fx, name="個人 夜子", entity_type="sole_proprietor", withholding=False)
        c = self.monthly(self.boy)
        work(self.fx.store, self.boy, self.ms, hours=10)
        self.owner.post("/api/accounting/journals/build", {"from": str(self.ms), "to": str(self.today)}, format="json", **key())
        self.assertTrue(Journal.objects.filter(taxpayer=tp, source_type="payroll_accrual", is_void=False).exists())
        CastContract.objects.filter(id=c.id).update(payment_method="daily_cash")
        self.owner.post("/api/accounting/journals/build", {"from": str(self.ms), "to": str(self.today)}, format="json", **key())
        self.assertTrue(Journal.objects.get(taxpayer=tp, source_type="payroll_accrual").is_void)
