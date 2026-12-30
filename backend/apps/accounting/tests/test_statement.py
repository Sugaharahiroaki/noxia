"""月次の損益計算書（前日までの概算）と、店舗設定の家賃。"""
import calendar
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from apps.accounting import books, journals, ledgers
from apps.accounting.models import Evidence, Expense, Journal, OwnerFundTransfer, StoreRent, StoreTaxProfile
from apps.cash.models import BusinessDay, CashMovement
from apps.core.models import AuditLog
from apps.core.testing import client_for, make_store, standard_fixture
from apps.expenses.models import ExpenseReceipt
from apps.expenses.services import add_payment, create_payable
from apps.sales.models import Checkout, Payment
from apps.staff.models import EmployeePayment

from .helpers import contract, key, make_taxpayer, pay, prev_month_first, work
from .test_books import checkout_cash


class StatementTests(TestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.tp = make_taxpayer(self.fx, name="個人 夜子", entity_type="sole_proprietor", withholding=False)
        self.owner = client_for(self.fx.users["owner"], self.fx.store)
        self.manager = client_for(self.fx.users["manager"], self.fx.store)
        self.m = prev_month_first()  # 先月 1 日。時給設定が効いている月
        self.month_days = calendar.monthrange(self.m.year, self.m.month)[1]

    def day(self, n):
        return self.m.replace(day=n)

    def get(self, today=None, client=None, **params):
        """today = いまの営業日。渡さなければ本当のいま（先月は月末まで出る）。"""
        params.setdefault("month", f"{self.m:%Y-%m}")
        client = client or self.owner
        if today is None:
            r = client.get("/api/accounting/pl-statement", params)
        else:
            with mock.patch("apps.accounting.statement.business_date_now", return_value=today):
                r = client.get("/api/accounting/pl-statement", params)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def rows(self, data):
        return {r["key"]: r for r in data["rows"]}

    def amt(self, data, k):
        return Decimal(self.rows(data)[k]["amount"])

    def expense(self, account, amount, day, store="own", **kw):
        return Expense.objects.create(company=self.fx.company, taxpayer=self.tp, store=self.fx.store if store == "own" else store, date=day,
                                      amount=Decimal(amount), account_key=account, account=books.account_for(self.tp, account), paid_from="bank", **kw)

    def sale(self, day):
        cid, total, _ = checkout_cash(self.manager, self.fx)
        Checkout.objects.filter(id=cid).update(business_date=day)
        Payment.objects.filter(checkout_id=cid).update(business_date=day)
        return total

    def closed_day(self, n, status="closed", **kw):
        return BusinessDay.objects.create(store=self.fx.store, date=self.day(n), status=status, opened_at=timezone.now(), opening_float=0, **kw)

    def movement(self, day, kind, amount, **kw):
        return CashMovement.objects.create(store=self.fx.store, business_day=day, kind=kind, amount=Decimal(amount), reason=kw.pop("reason", "テスト"),
                                           occurred_at=timezone.now(), **kw)

    # --- 並びと前日まで -------------------------------------------------------------------
    def test_statement_from_sales_to_profit_through_yesterday(self):
        """仕訳を作っていなくても、1 日〜前日の分が 売上 → 仕入れ → 粗利 → 人件費・家賃・外注費… → 利益 の順に出る。"""
        total = self.sale(self.day(3))
        self.sale(self.day(11))  # 当日の分は入らない
        self.expense("purchases", 800, self.day(2), counterparty="業務スーパー", description="お茶・氷")
        self.expense("purchases", 5000, self.day(11))  # 当日
        self.expense("advertising", 300, self.day(5))
        self.expense("supplies", 200, self.day(10))  # 前日は入る
        self.expense("repair", 100, self.day(6))
        cast, staff = self.fx.employees["cast1"], self.fx.employees["staff1"]
        work(self.fx.store, cast, self.day(4), hours=2, back=500)  # 1500×2＋500。まだ 1 円も渡していない
        work(self.fx.store, staff, self.day(4), hours=1)  # 1200
        work(self.fx.store, cast, self.day(11), hours=2)  # 当日
        StoreRent.objects.create(store=self.fx.store, from_month=self.m, amount=Decimal(300000))

        d = self.get(today=self.day(11))
        self.assertEqual((d["through"], d["days"], d["month_days"]), (str(self.day(10)), 10, self.month_days))
        self.assertEqual([r["key"] for r in d["rows"]], [
            "sales", "cogs", "gross_profit", "labor", "rent", "outsourcing", "advertising", "supplies", "utilities", "communication", "repair",
            "expense_total", "profit"])
        rent = Decimal(300000 * 10 // self.month_days)
        self.assertEqual(self.amt(d, "sales"), total)
        self.assertEqual(self.amt(d, "cogs"), Decimal(800))
        self.assertEqual(self.amt(d, "gross_profit"), total - 800)
        self.assertEqual(self.amt(d, "labor"), Decimal(4700))
        self.assertEqual({s["label"]: Decimal(s["amount"]) for s in self.rows(d)["labor"]["subs"]}, {"キャスト": Decimal(3500), "スタッフ": Decimal(1200)})
        self.assertEqual(self.amt(d, "rent"), rent)
        self.assertEqual((self.amt(d, "outsourcing"), self.amt(d, "utilities")), (0, 0))  # 記録が無くても行は出す
        self.assertEqual(self.amt(d, "expense_total"), 4700 + rent + 300 + 200 + 100)
        self.assertEqual(self.amt(d, "profit"), total - 800 - 4700 - rent - 600)
        # 仕入れは、いつ・どこで・何に使ったかが見える
        self.assertEqual(self.rows(d)["cogs"]["entries"], [
            {"date": str(self.day(2)), "vendor": "業務スーパー", "memo": "お茶・氷", "amount": "800.00", "store": ""}])
        self.assertEqual(Decimal(self.rows(d)["cogs"]["ratio"]), (Decimal(80000) / total).quantize(Decimal("0.1")))
        # 人の名前と 1 人ずつの額は出さない
        self.assertEqual(self.rows(d)["labor"]["entries"], [])
        self.assertNotIn("cast1", str(d))
        self.assertEqual(Journal.objects.count(), 0)  # 見るだけで仕訳は作らない

    def test_finished_month_is_whole_month_and_first_day_has_nothing_yet(self):
        StoreRent.objects.create(store=self.fx.store, from_month=self.m, amount=Decimal(300000))
        d = self.get()
        self.assertEqual((d["through"], d["days"]), (str(self.day(self.month_days)), self.month_days))
        self.assertEqual(self.amt(d, "rent"), Decimal(300000))
        d = self.get(today=self.m)
        self.assertEqual((d["through"], d["days"], d["rows"]), (None, 0, []))

    def test_same_profit_as_books_when_closed_and_paid(self):
        """締めて・渡して・仕訳を作ったあとは、帳簿の損益と同じ利益になる（家賃の設定が無いとき）。"""
        checkout_cash(self.manager, self.fx)
        today = BusinessDay.objects.get(store=self.fx.store).date
        cast = self.fx.employees["cast1"]
        contract(self.fx, cast)
        self.fx.settings.payout_deductions = [{"code": "welfare", "label": "厚生費", "percent": "10", "default_on": True}]
        self.fx.settings.save()
        work(self.fx.store, cast, today, hours=1, back=500)
        r = pay(self.owner, cast, today, deductions=["welfare"])
        self.assertIn(r.status_code, (200, 201), r.content)
        self.expense("purchases", 700, today)
        day = BusinessDay.objects.get(store=self.fx.store)
        self.movement(day, "expense", 120, reason="氷")
        s = self.manager.get("/api/cash/current").json()["day"]["summary"]
        r = self.manager.post("/api/cash/close", {"counted_cash": str(Decimal(s["theoretical_cash"]) - 50), "next_day_float": "0", "difference_reason": "お釣りの渡し間違い",
                                                  "difference_kind": "loss"}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        journals.build(self.tp, today, today)
        pl = ledgers.pl_summary(self.tp, today.replace(day=1), today)
        d = self.get(today=today + timedelta(days=1), month=f"{today:%Y-%m}")
        self.assertGreater(EmployeePayment.objects.get().deduction_amount, 0)
        self.assertEqual(self.amt(d, "sales"), Decimal(next(x["amount"] for x in pl["income"] if x["key"] == "sales")))
        self.assertEqual(self.amt(d, "labor"), Decimal(2000))
        self.assertEqual(self.amt(d, "other_income"), EmployeePayment.objects.get().deduction_amount)
        self.assertEqual((self.amt(d, "cash_shortage"), self.amt(d, "unassigned")), (50, 120))
        self.assertEqual(self.amt(d, "profit"), Decimal(pl["profit"]))

    # --- 経費の入り方 ---------------------------------------------------------------------
    def test_register_cash_and_payables_are_counted_once(self):
        day = self.closed_day(5, status="open")  # まだ締めていない日の出金も入る
        self.movement(day, "expense", 1000, account=books.account_for(self.tp, "purchases"), reason="酒屋")
        self.movement(day, "expense", 300, reason="領収書なし")
        self.movement(day, "daily_pay", 9000)  # 人件費は働いた分で数える
        self.movement(day, "other_out", 700)
        self.movement(day, "other_out", 40000, affects_profit=False, item_name="両替")
        owner_mv = self.movement(day, "other_out", 50000)
        OwnerFundTransfer.objects.create(company=self.fx.company, taxpayer=self.tp, store=self.fx.store, date=day.date, direction="out", amount=50000,
                                         method="cash_register", cash_movement=owner_mv)
        BusinessDay.objects.filter(store=self.fx.store).exclude(id=day.id).update(status="closed")
        p = create_payable(self.tp, self.fx.users["owner"], {"store": self.fx.store.id, "counterparty": "酒のやまだ", "invoice_date": str(self.day(6)), "due_date": None,
                                                             "amount": "2000", "tax_breakdown": [], "account": books.account_for(self.tp, "purchases").id,
                                                             "description": "ボトル", "source": "manual"})
        add_payment(p, self.fx.users["owner"], {"amount": "2000", "date": str(self.day(7)), "method": "cash_register"})
        d = self.get()
        self.assertEqual(self.amt(d, "cogs"), Decimal(3000))  # 酒屋 1,000 ＋ 請求 2,000（支払いは足さない）
        self.assertEqual(self.amt(d, "unassigned"), Decimal(300))
        self.assertEqual(self.amt(d, "expense_total"), Decimal(300))
        notes = {n["code"]: n["text"] for n in d["notes"]}
        self.assertIn("700円", notes["suspense"])
        self.assertIn(f"{self.m.month}/5", notes["open_days"])

    def test_pending_receipt_is_told_but_not_added(self):
        ev = Evidence.objects.create(company=self.fx.company, taxpayer=self.tp, kind="receipt", transaction_date=self.day(3), amount=1500)
        ExpenseReceipt.objects.create(company=self.fx.company, store=self.fx.store, taxpayer=self.tp, evidence=ev, status="pending", receipt_date=self.day(3),
                                      total_amount=1500, payment_method="bank")
        d = self.get()
        self.assertEqual(self.amt(d, "expense_total"), 0)
        note = next(n for n in d["notes"] if n["code"] == "pending_receipts")
        self.assertIn("1枚", note["text"])
        self.assertIn("1,500円", note["text"])

    def test_outsourced_staff_go_to_outsourcing_but_cast_stay_in_labor(self):
        cast, driver = self.fx.employees["cast1"], self.fx.employees["staff1"]
        contract(self.fx, cast, category="outsourcing_fee")
        contract(self.fx, driver, category="outsourcing_fee")
        work(self.fx.store, cast, self.day(4), hours=1)
        work(self.fx.store, driver, self.day(4), hours=1)
        self.expense("outsourcing", 5000, self.day(8), counterparty="清掃")
        d = self.get()
        self.assertEqual((self.amt(d, "labor"), self.amt(d, "outsourcing")), (1500, 6200))

    def test_manual_journal_is_included(self):
        books.create_manual_journal(self.tp, self.fx.users["owner"], issue_date=self.day(9), description="保険", store=self.fx.store, lines=[
            {"side": "debit", "key": "insurance", "amount": "4000"}, {"side": "credit", "key": "bank", "amount": "4000"}])
        self.assertEqual(self.amt(self.get(), "insurance"), 4000)

    # --- 家賃 ----------------------------------------------------------------------------
    def set_rent(self, month, amount, client=None):
        return (client or self.owner).post("/api/accounting/rents", {"from_month": f"{month:%Y-%m}", "amount": str(amount)}, format="json", **key())

    def test_rent_changes_from_that_month_only(self):
        before = (self.m - timedelta(days=1)).replace(day=1)
        self.assertEqual(self.set_rent(before, 200000).status_code, 200)
        r = self.set_rent(self.m, 250000)
        self.assertEqual([(x["from_month"], x["amount"]) for x in r.json()["rows"]], [(f"{self.m:%Y-%m}", "250000"), (f"{before:%Y-%m}", "200000")])
        self.assertEqual(r.json()["current_amount"], "250000")
        self.assertEqual(self.amt(self.get(), "rent"), 250000)
        self.assertEqual(self.amt(self.get(month=f"{before:%Y-%m}"), "rent"), 200000)
        # 同じ月は直す。消すと前の家賃に戻る
        r = self.set_rent(self.m, 260000)
        self.assertEqual(len(r.json()["rows"]), 2)
        self.assertEqual(self.amt(self.get(), "rent"), 260000)
        self.assertEqual(self.owner.delete(f"/api/accounting/rents/{r.json()['rows'][0]['id']}").status_code, 200)
        self.assertEqual(self.amt(self.get(), "rent"), 200000)
        self.assertEqual(AuditLog.objects.filter(action="settings.update").count(), 4)

    def test_recorded_rent_is_not_added_twice(self):
        self.expense("rent", 280000, self.day(1), counterparty="大家さん")
        self.expense("rent", 20000, self.day(1), store=None)
        d = self.get()
        self.assertEqual(self.amt(d, "rent"), 300000)  # 設定が無ければ登録した地代家賃
        self.set_rent(self.m, 310000)
        d = self.get()
        self.assertEqual(self.amt(d, "rent"), 310000)
        self.assertIn("300,000円", self.rows(d)["rent"]["note"])
        self.assertEqual(self.rows(d)["rent"]["entries"], [])

    def test_bad_rent_is_rejected(self):
        for bad in ("", "-1", "1000.5", "abc", "NaN", "Infinity"):
            self.assertEqual(self.set_rent(self.m, bad).status_code, 400, bad)
        self.assertEqual(self.owner.post("/api/accounting/rents", {"from_month": "x", "amount": "1"}, format="json", **key()).status_code, 400)
        self.assertEqual(StoreRent.objects.count(), 0)

    def test_same_request_twice_is_one_change(self):
        k = key()
        for _ in range(2):
            r = self.owner.post("/api/accounting/rents", {"from_month": f"{self.m:%Y-%m}", "amount": "1000"}, format="json", **k)
            self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(AuditLog.objects.filter(action="settings.update").count(), 1)

    # --- 店舗・権限 ------------------------------------------------------------------------
    def test_store_filter_and_all_stores(self):
        other = make_store("s2", company=self.fx.company)
        StoreTaxProfile.objects.create(store=other.store, taxpayer=self.tp)
        self.expense("supplies", 100, self.day(2))
        self.expense("supplies", 30, self.day(2), store=other.store)
        self.expense("supplies", 5, self.day(2), store=None)
        self.set_rent(self.m, 310000)
        d = self.get()
        self.assertEqual((self.amt(d, "supplies"), self.amt(d, "rent"), len(d["stores"])), (135, 310000, 2))
        self.assertIn(other.store.name, self.rows(d)["rent"]["note"])  # 家賃が未設定の店舗
        d = self.get(store=other.store.id)
        self.assertEqual((self.amt(d, "supplies"), self.amt(d, "rent")), (30, 0))
        self.assertIn("5円", next(n["text"] for n in d["notes"] if n["code"] == "no_store"))

    def test_other_company_store_and_rent_are_refused(self):
        other = standard_fixture("x1", company_code="cx")
        make_taxpayer(other, name="別会社")
        rent = StoreRent.objects.create(store=other.store, from_month=self.m, amount=1)
        self.assertEqual(self.owner.get("/api/accounting/pl-statement", {"store": other.store.id}).status_code, 404)
        self.assertEqual(self.owner.get("/api/accounting/pl-statement", {"store": "abc"}).status_code, 404)
        self.assertEqual(self.owner.delete(f"/api/accounting/rents/{rent.id}").status_code, 404)
        self.assertTrue(StoreRent.objects.filter(id=rent.id).exists())
        self.assertEqual(self.owner.get("/api/accounting/rents").json()["rows"], [])
        self.assertEqual(client_for(self.fx.users["owner"], other.store).get("/api/accounting/pl-statement").status_code, 403)

    def test_manager_and_staff_cannot_see_profit_or_rent(self):
        for who in ("manager", "staff", "cast"):
            c = client_for(self.fx.users[who], self.fx.store)
            self.assertEqual(c.get("/api/accounting/pl-statement").status_code, 403, who)
            self.assertEqual(c.get("/api/accounting/rents").status_code, 403, who)
            self.assertEqual(self.set_rent(self.m, 1, client=c).status_code, 403, who)
