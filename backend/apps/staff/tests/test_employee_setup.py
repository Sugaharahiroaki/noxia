"""
従業員管理の 1 画面で、人・役割・時給・支払い方（契約）・個人のバックをまとめて登録・変更する API（staff/employee-setup）。

- 新しい保存先は作らない: Employee / 配属 / WageSetting / accounting.CastContract / BackRule に 1 つの取引で書く。
- 権限は部分ごと: 人・役割 = employees.edit、時給 = wages.edit、支払い方 = contracts.edit、バック = backs.rules.edit。
- 別の会社の人の ID は 404、同じ会社でもこの店舗に配属のない人は店長には 403。
金額・時給・% はこのテストの中で決めた値（テスト用データ）で、アプリの定数ではない。
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from rest_framework.test import APITestCase

from apps.accounting.models import CastContract, TaxCategory, TaxReviewStatus
from apps.core.business_date import business_date_now
from apps.core.models import AuditLog
from apps.core.testing import add_employee, client_for, make_store, standard_fixture
from apps.staff import payroll
from apps.staff.models import BackRule, Employee, EmployeeStoreAssignment, Shift, WageSetting

from .test_attendance_board import key

URL = "/api/staff/employee-setup"


class EmployeeSetupTests(APITestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.store = self.fx.store
        self.owner = client_for(self.fx.users["owner"], self.store)
        self.manager = client_for(self.fx.users["manager"], self.store)
        self.cast1 = self.fx.employees["cast1"]   # 時給 1,500（100 日前から）
        self.bd = business_date_now(self.store)

    def row(self, emp, client=None):
        r = (client or self.owner).get(URL)
        self.assertEqual(r.status_code, 200, r.content)
        return next(x for x in r.json()["rows"] if x["employee_id"] == emp.id)

    # --- 新しく登録 ---------------------------------------------------------------
    def test_register_everything_at_once(self):
        """月払いのボーイを 1 回で登録: 人・配属・時給・送り・契約（月払い）ができ、日払いの対象から外れる。"""
        body = {"employee": {"display_name": "ボーイA", "full_name": "山田 太郎", "hired_on": self.bd.isoformat()}, "role": "staff",
                "wage": {"hourly_wage": "1300", "per_send_amount": "500"},
                "pay": {"payment_method": "monthly_cash", "contract_type": "employment"}}
        r = self.owner.post(URL, body, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        emp = Employee.objects.get(id=r.json()["employee"]["id"])
        self.assertEqual((emp.display_name, emp.full_name, emp.company), ("ボーイA", "山田 太郎", self.fx.company))
        a = EmployeeStoreAssignment.objects.get(employee=emp)
        self.assertEqual((a.store, a.role, a.is_active), (self.store, "staff", True))
        ws = WageSetting.objects.get(employee=emp)
        self.assertEqual((ws.store, ws.hourly_wage, ws.per_send_amount, ws.effective_from), (self.store, Decimal(1300), Decimal(500), self.bd))
        c = CastContract.objects.get(employee=emp)
        self.assertEqual((c.company, c.payment_method, c.contract_type, c.start_date, c.end_date), (self.fx.company, "monthly_cash", "employment", self.bd, None))
        # 税務区分は決めない（経営者が「キャスト契約」の画面で確認する）
        self.assertEqual((c.tax_category, c.tax_review_status), (TaxCategory.UNDETERMINED, TaxReviewStatus.UNREVIEWED))
        self.assertEqual(payroll.pay_plan(emp, self.bd, self.store)["kind"], "monthly")
        self.assertEqual((payroll.wage_for(emp, self.store, self.bd), payroll.send_rate_for(emp, self.store, self.bd)), (Decimal(1300), Decimal(500)))
        setup = r.json()["setup"]
        self.assertEqual((setup["wage"]["hourly_wage"], setup["pay"]["payment_method"], setup["pay"]["contract_id"]), ("1300.00", "monthly_cash", c.id))
        # 操作履歴は、これまでの画面から登録したときと同じ種類で残る
        self.assertEqual(set(AuditLog.objects.filter(target_id__in=[str(emp.id), str(c.id)]).values_list("action", flat=True)),
                         {"employee.create", "wage.set", "accounting.contract.create"})

    def test_register_name_only(self):
        """名前だけでも登録できる（氏名は表示名、役割はキャスト）。時給・契約は作らない。"""
        r = self.manager.post(URL, {"employee": {"display_name": "みさき"}}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        emp = Employee.objects.get(id=r.json()["employee"]["id"])
        self.assertEqual((emp.full_name, r.json()["employee"]["this_store_role"]), ("みさき", "cast"))
        self.assertFalse(WageSetting.objects.filter(employee=emp).exists())
        self.assertFalse(CastContract.objects.filter(employee=emp).exists())
        self.assertEqual(self.owner.post(URL, {"employee": {"display_name": " "}}, format="json", **key()).status_code, 400)

    def test_same_name_is_not_registered_twice(self):
        body = {"employee": {"display_name": "れいな"}, "wage": {"hourly_wage": "2000"}}
        k = key()
        a = self.owner.post(URL, body, format="json", **k)
        b = self.owner.post(URL, body, format="json", **k)   # 二重タップ（同じキー）
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        self.assertEqual(a.json()["employee"]["id"], b.json()["employee"]["id"])
        # もう一度「保存」（別のキー）: 同じ名前の人がいるので断る
        c = self.owner.post(URL, body, format="json", **key())
        self.assertEqual((c.status_code, c.json()["error"]["code"]), (409, "duplicate_employee"))
        self.assertEqual(Employee.objects.filter(display_name="れいな").count(), 1)
        self.assertEqual(WageSetting.objects.filter(employee__display_name="れいな").count(), 1)

    def test_nothing_is_saved_when_one_part_fails(self):
        """日払い＋締め払いで 1 日の額が無い → 人も時給も作らない（1 つの取引）。"""
        body = {"employee": {"display_name": "あや"}, "wage": {"hourly_wage": "2000"}, "pay": {"payment_method": "mixed"}}
        r = self.owner.post(URL, body, format="json", **key())
        self.assertEqual(r.status_code, 400, r.content)
        self.assertFalse(Employee.objects.filter(display_name="あや").exists())
        body["pay"]["daily_pay_amount"] = "5000"
        r = self.owner.post(URL, body, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        emp = Employee.objects.get(display_name="あや")
        plan = payroll.pay_plan(emp, self.bd, self.store)
        self.assertEqual((plan["kind"], plan["daily_fixed"]), ("daily_settlement", Decimal(5000)))

    # --- 変更 ---------------------------------------------------------------------
    def test_update_basic_role_wage_and_pay(self):
        r = self.owner.put(f"{URL}/{self.cast1.id}", {
            "employee": {"display_name": "キャスト1", "note": "メモ"}, "role": "staff", "assigned": True,
            "wage": {"hourly_wage": "1800", "per_send_amount": "0"},
            "pay": {"payment_method": "monthly_bank"},
        }, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.cast1.refresh_from_db()
        self.assertEqual((self.cast1.display_name, self.cast1.note), ("キャスト1", "メモ"))
        self.assertEqual(EmployeeStoreAssignment.objects.get(employee=self.cast1, store=self.store).role, "staff")
        # 時給は履歴を 1 行足す（前の行は書き換えない）。今日から変わる
        rows = list(WageSetting.objects.filter(employee=self.cast1, store=self.store).order_by("effective_from").values_list("hourly_wage", "effective_from"))
        self.assertEqual(rows, [(Decimal(1500), rows[0][1]), (Decimal(1800), self.bd)])
        self.assertEqual(payroll.wage_for(self.cast1, self.store, self.bd - timedelta(days=1)), Decimal(1500))
        self.assertEqual(payroll.wage_for(self.cast1, self.store, self.bd), Decimal(1800))
        # 契約が無かった人: 作る。契約区分は言わなければ「業務委託」。もう働いた日が無いので入店日から
        c = CastContract.objects.get(employee=self.cast1)
        self.assertEqual((c.payment_method, c.contract_type, c.start_date), ("monthly_bank", "outsourcing", self.cast1.hired_on))
        row = self.row(self.cast1)
        self.assertEqual((row["wage"]["hourly_wage"], row["wage"]["effective_from"], row["pay"]["payment_method"]), ("1800.00", self.bd.isoformat(), "monthly_bank"))

    def test_same_values_do_not_add_history(self):
        body = {"wage": {"hourly_wage": "1500", "per_send_amount": "0"}, "pay": {"payment_method": "monthly_cash"}}
        self.assertEqual(self.owner.put(f"{URL}/{self.cast1.id}", body, format="json").status_code, 200)
        self.assertEqual(self.owner.put(f"{URL}/{self.cast1.id}", body, format="json").status_code, 200)
        self.assertEqual(WageSetting.objects.filter(employee=self.cast1).count(), 1)
        self.assertEqual(CastContract.objects.filter(employee=self.cast1).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action__in=["wage.set", "accounting.contract.update"]).count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="accounting.contract.create").count(), 1)

    def test_first_wage_covers_days_already_worked(self):
        """時給が未設定のまま働いた人: はじめて入れる時給は、最初の勤務日から使う（その日の分も計算できる）。"""
        late = add_employee(self.fx, "late", wage=None)
        first = self.bd - timedelta(days=120)
        Shift.objects.create(employee=late, store=self.store, business_date=first, clock_in=self._at(first, 20), clock_out=self._at(first, 22))
        r = self.owner.put(f"{URL}/{late.id}", {"wage": {"hourly_wage": "1400"}}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(WageSetting.objects.get(employee=late).effective_from, first)
        # もう時給のある人は、言わなければ今日から。日付を言えばその日から
        r = self.owner.put(f"{URL}/{late.id}", {"wage": {"hourly_wage": "1600", "effective_from": (self.bd + timedelta(days=3)).isoformat()}}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(payroll.wage_for(late, self.store, self.bd), Decimal(1400))
        row = self.row(late)
        self.assertEqual((row["wage"]["hourly_wage"], row["wage_next"]["hourly_wage"]), ("1400.00", "1600.00"))

    def _at(self, day, hour):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        return datetime(day.year, day.month, day.day, hour, tzinfo=ZoneInfo("Asia/Tokyo"))

    def test_pay_change_updates_the_current_contract(self):
        """契約のある人: その契約の支払方法を直す（契約は増やさない）。契約区分が変わったら税務区分の確認をやり直す。"""
        c = CastContract.objects.create(company=self.fx.company, employee=self.cast1, contract_type="outsourcing", start_date=self.bd - timedelta(days=30),
                                        payment_method="daily_cash", tax_category=TaxCategory.HOSTESS_FEE, tax_review_status=TaxReviewStatus.CONFIRMED)
        r = self.owner.put(f"{URL}/{self.cast1.id}", {"pay": {"payment_method": "mixed", "daily_pay_amount": "8000"}}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        c.refresh_from_db()
        self.assertEqual((c.payment_method, c.daily_pay_amount, c.contract_type, c.tax_review_status), ("mixed", Decimal(8000), "outsourcing", TaxReviewStatus.CONFIRMED))
        # 月払いに変えると、1 日の額は消す
        self.owner.put(f"{URL}/{self.cast1.id}", {"pay": {"payment_method": "monthly_cash"}}, format="json")
        c.refresh_from_db()
        self.assertEqual((c.payment_method, c.daily_pay_amount), ("monthly_cash", None))
        r = self.owner.put(f"{URL}/{self.cast1.id}", {"pay": {"payment_method": "monthly_cash", "contract_type": "employment"}}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        c.refresh_from_db()
        self.assertEqual((c.contract_type, c.tax_review_status), ("employment", TaxReviewStatus.UNREVIEWED))
        self.assertEqual(CastContract.objects.filter(employee=self.cast1).count(), 1)

    def test_new_contract_does_not_change_past_days(self):
        """もう働いている人をいま月払いにする: 契約は今日から。きのうまでの日は日払いのまま。"""
        y = self.bd - timedelta(days=1)
        Shift.objects.create(employee=self.cast1, store=self.store, business_date=y, clock_in=self._at(y, 20), clock_out=self._at(y, 22))
        self.assertEqual(self.owner.put(f"{URL}/{self.cast1.id}", {"pay": {"payment_method": "monthly_cash"}}, format="json").status_code, 200)
        self.assertEqual(CastContract.objects.get(employee=self.cast1).start_date, self.bd)
        self.assertEqual((payroll.pay_plan(self.cast1, y, self.store)["kind"], payroll.pay_plan(self.cast1, self.bd, self.store)["kind"]), ("daily", "monthly"))

    def test_personal_back_percent(self):
        r = self.owner.put(f"{URL}/{self.cast1.id}", {"backs": [{"target": "yobi_subtotal", "value": "10"}]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        rule = BackRule.objects.get(store=self.store, employee=self.cast1, is_active=True)
        self.assertEqual((rule.target_type, rule.calc_type, rule.value), ("yobi_subtotal", "percent", Decimal(10)))

    def test_retire_stops_assignment(self):
        r = self.owner.put(f"{URL}/{self.cast1.id}", {"employee": {"is_active": False, "left_on": self.bd.isoformat()}, "role": "cast", "assigned": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.cast1.refresh_from_db()
        self.assertEqual((self.cast1.is_active, self.cast1.left_on), (False, self.bd))
        self.assertFalse(EmployeeStoreAssignment.objects.get(employee=self.cast1, store=self.store).is_active)
        self.fx.users["cast"].refresh_from_db()
        self.assertFalse(self.fx.users["cast"].is_active)

    # --- 権限 ---------------------------------------------------------------------
    def test_manager_cannot_touch_wages_or_backs(self):
        """店長: 人・役割・支払い方は変えられるが、時給・バックは変えられない（まとめて断り、何も保存しない）。時給は見えない。"""
        r = self.manager.put(f"{URL}/{self.cast1.id}", {"employee": {"note": "x"}, "wage": {"hourly_wage": "9999"}}, format="json")
        self.assertEqual(r.status_code, 403, r.content)
        self.cast1.refresh_from_db()
        self.assertEqual(self.cast1.note, "")
        self.assertEqual(self.manager.put(f"{URL}/{self.cast1.id}", {"backs": [{"target": "yobi_subtotal", "value": "10"}]}, format="json").status_code, 403)
        self.assertEqual(WageSetting.objects.filter(employee=self.cast1).count(), 1)
        self.assertEqual(self.manager.put(f"{URL}/{self.cast1.id}", {"employee": {"note": "x"}, "pay": {"payment_method": "monthly_cash"}}, format="json").status_code, 200)
        row = self.row(self.cast1, self.manager)
        self.assertNotIn("wage", row)
        self.assertNotIn("wage_next", row)
        self.assertEqual(row["pay"]["payment_method"], "monthly_cash")

    def test_staff_and_cast_cannot_change(self):
        staff = client_for(self.fx.users["staff"], self.store)
        cast = client_for(self.fx.users["cast"], self.store)
        self.assertEqual(staff.post(URL, {"employee": {"display_name": "x"}}, format="json", **key()).status_code, 403)
        self.assertEqual(staff.put(f"{URL}/{self.cast1.id}", {"employee": {"note": "x"}}, format="json").status_code, 403)
        self.assertEqual(cast.get(URL).status_code, 403)
        # スタッフは名前の一覧は見られるが、時給・支払い方は付かない
        rows = staff.get(URL).json()["rows"]
        self.assertTrue(rows)
        self.assertTrue(all(set(x) == {"employee_id"} for x in rows))

    def test_other_company_and_other_store_ids_are_rejected(self):
        other = standard_fixture("s9", company_code="c9")
        theirs = other.employees["cast1"]
        sister = make_store("s2", company=self.fx.company)
        helper = add_employee(sister, "helper")
        body = {"employee": {"note": "x"}, "wage": {"hourly_wage": "1"}, "pay": {"payment_method": "monthly_cash"}}
        # 別の会社の人: 404（オーナーでも）
        self.assertEqual(self.owner.put(f"{URL}/{theirs.id}", body, format="json").status_code, 404)
        # 同じ会社の別の店舗だけの人: 店長は 403
        self.assertEqual(self.manager.put(f"{URL}/{helper.id}", body, format="json").status_code, 403)
        for emp in (theirs, helper):
            emp.refresh_from_db()
            self.assertEqual(emp.note, "")
            self.assertFalse(CastContract.objects.filter(employee=emp).exists())
            self.assertFalse(WageSetting.objects.filter(employee=emp, hourly_wage=1).exists())
        # 所属していない店舗としては呼べない
        self.assertEqual(client_for(self.fx.users["manager"], other.store).get(URL).status_code, 403)
        self.assertEqual(client_for(self.fx.users["manager"], other.store).post(URL, {"employee": {"display_name": "x"}}, format="json", **key()).status_code, 403)
        # 一覧に別の会社・別の店舗だけの人は出ない
        ids = {x["employee_id"] for x in self.owner.get(URL).json()["rows"]}
        self.assertFalse(ids & {theirs.id, helper.id})
        # 会社オーナーは「会社の全従業員」で別の店舗の人も見られ、この店舗に配属できる
        self.assertIn(helper.id, {x["employee_id"] for x in self.owner.get(f"{URL}?company=1").json()["rows"]})
        self.assertNotIn(helper.id, {x["employee_id"] for x in self.manager.get(f"{URL}?company=1").json()["rows"]})
        self.assertEqual(self.owner.put(f"{URL}/{helper.id}", {"role": "cast", "assigned": True, "wage": {"hourly_wage": "1700"}}, format="json").status_code, 200)
        self.assertEqual(payroll.wage_for(helper, self.store, self.bd), Decimal(1700))
        # 時給は店舗ごと: もとの店舗の時給は変わらない
        self.assertEqual(payroll.wage_for(helper, sister.store, self.bd), Decimal(1500))
