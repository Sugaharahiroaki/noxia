"""
1 枚のレシートを品目ごとに科目で分けて帳簿に入れる（飲み物は仕入高、ストロー・ティッシュは消耗品費 など）。

- AI の行（account_lines）を、税率ごとの内訳・合計に 1 円単位で合わせる（normalize）
- 自動確定で、科目ごと・税率ごとの借方行の仕訳になる（経費・レジ現金・買掛金）
- 承認画面から行を直して承認・訂正できる。合わない行・使えない科目は断る
- スタッフ向けの応答には科目を出さない
"""
import hashlib
import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal

from django.test import SimpleTestCase, TestCase, override_settings

from apps.accounting.models import Account, Journal, JournalLine
from apps.accounting.tests.helpers import key, make_taxpayer
from apps.core import jobs
from apps.core.business_date import business_date_now
from apps.core.exceptions import ApiError
from apps.core.models import CompanySettings
from apps.core.testing import client_for, make_store, standard_fixture
from apps.expenses import account_lines
from apps.expenses.models import ExpenseReceipt
from apps.expenses.ocr import providers

from .test_receipts import pattern_png, upload

MEDIA = tempfile.mkdtemp(prefix="noxia-test-account-lines-")


def tearDownModule():
    shutil.rmtree(MEDIA, ignore_errors=True)


def bd(*pairs):
    return [{"rate": r, "taxable_incl": a, "tax": None} for r, a in pairs]


def short(lines):
    return [(x["account"], x["rate"], x["amount"]) for x in lines]


class NormalizeTests(SimpleTestCase):
    def test_fits_each_tax_rate(self):
        raw = [{"account": "purchases", "rate": "8", "amount": "1000", "items": "お茶・水"}, {"account": "supplies", "rate": "10", "amount": "600", "items": "ストロー"}]
        out = account_lines.normalize(raw, total="1728", breakdown=bd(("8", "1080"), ("10", "648")))
        self.assertEqual(short(out), [("purchases", "8", "1080"), ("supplies", "10", "648")])
        self.assertEqual(out[0]["items"], "お茶・水")

    def test_remainder_goes_to_the_biggest_line(self):
        raw = [{"account": "purchases", "rate": "", "amount": "333"}, {"account": "supplies", "rate": "", "amount": "334"}]
        out = account_lines.normalize(raw, total="1000", breakdown=[])
        self.assertEqual(short(out), [("supplies", "", "501"), ("purchases", "", "499")])

    def test_rates_are_not_used_when_the_receipt_has_none(self):
        raw = [{"account": "purchases", "rate": "8", "amount": "500"}, {"account": "supplies", "rate": "10", "amount": "500"}]
        self.assertEqual({x["rate"] for x in account_lines.normalize(raw, total="1000", breakdown=[])}, {""})

    def test_rate_without_lines_goes_to_the_main_account(self):
        raw = [{"account": "purchases", "rate": "10", "amount": "900"}, {"account": "supplies", "rate": "10", "amount": "300"}]
        out = account_lines.normalize(raw, total="2000", breakdown=bd(("8", "500"), ("10", "1500")))
        self.assertEqual(short(out), [("purchases", "10", "1125"), ("purchases", "8", "500"), ("supplies", "10", "375")])
        self.assertEqual(sum(int(x["amount"]) for x in out), 2000)

    def test_one_account_or_unusable_lines_are_not_split(self):
        self.assertEqual(account_lines.normalize([{"account": "purchases", "rate": "8", "amount": "100"}], total="100", breakdown=[]), [])
        raw = [{"account": "purchases", "rate": "", "amount": "100"}, {"account": "nonexistent", "rate": "", "amount": "100"}]
        self.assertEqual(account_lines.normalize(raw, total="200", breakdown=[], account_keys={"purchases", "supplies"}), [])
        # 内訳に無い税率で、どの税率か決められない
        raw = [{"account": "purchases", "rate": "0", "amount": "100"}, {"account": "supplies", "rate": "0", "amount": "100"}]
        self.assertEqual(account_lines.normalize(raw, total="300", breakdown=bd(("8", "100"), ("10", "200"))), [])
        self.assertEqual(account_lines.normalize(raw, total=None, breakdown=[]), [])


class _Acc:
    def __init__(self, key, active=True, category="expense"):
        self.key, self.is_active, self.category = key, active, category


class ValidateTests(SimpleTestCase):
    accounts = {"purchases": _Acc("purchases", category="cogs"), "supplies": _Acc("supplies"), "old": _Acc("old", active=False), "sales": _Acc("sales", category="revenue")}

    def check(self, rows, amount="1728", breakdown=None):
        return account_lines.validate(rows, accounts=self.accounts, amount=Decimal(amount), breakdown=breakdown if breakdown is not None else bd(("8", "1080"), ("10", "648")))

    def test_ok_and_single_account(self):
        rows = [{"account": "supplies", "rate": "10", "amount": "648"}, {"account": "purchases", "rate": "8", "amount": "1080"}]
        self.assertEqual(short(self.check(rows)), [("purchases", "8", "1080"), ("supplies", "10", "648")])
        rows = [{"account": "supplies", "rate": "10", "amount": "648"}, {"account": "supplies", "rate": "8", "amount": "1080"}]
        self.assertEqual(self.check(rows), [])
        self.assertEqual(self.check([]), [])

    def test_rejects_wrong_lines(self):
        bad = [
            [{"account": "purchases", "rate": "8", "amount": "1080"}, {"account": "supplies", "rate": "10", "amount": "600"}],   # 合計が合わない
            [{"account": "purchases", "rate": "8", "amount": "1000"}, {"account": "supplies", "rate": "10", "amount": "728"}],   # 税率ごとに合わない
            [{"account": "purchases", "rate": "8", "amount": "1080"}, {"account": "nonexistent", "rate": "10", "amount": "648"}],
            [{"account": "purchases", "rate": "8", "amount": "1080"}, {"account": "old", "rate": "10", "amount": "648"}],
            [{"account": "purchases", "rate": "8", "amount": "1080"}, {"account": "sales", "rate": "10", "amount": "648"}],
            [{"account": "purchases", "rate": "8", "amount": "1080"}, {"account": "supplies", "rate": "5", "amount": "648"}],
            [{"account": "purchases", "rate": "8", "amount": "1080.5"}, {"account": "supplies", "rate": "10", "amount": "647.5"}],
            "purchases",
        ]
        for rows in bad:
            with self.subTest(rows=rows), self.assertRaises(ApiError):
                self.check(rows)


@override_settings(MEDIA_ROOT=MEDIA, RECEIPT_AI_PROVIDER="mock")
class SplitBooksTests(TestCase):
    LINES = [{"key": "purchases", "rate": "8", "amount": "1000", "items": "お茶・水"}, {"key": "supplies", "rate": "10", "amount": "600", "items": "ストロー・洗剤"}]

    def setUp(self):
        providers.MOCK_OVERRIDES.clear()
        self.fx = standard_fixture()
        self.tp = make_taxpayer(self.fx, name="個人 夜子", entity_type="sole_proprietor", withholding=False)
        self.owner = client_for(self.fx.users["owner"], self.fx.store)
        self.staff = client_for(self.fx.users["staff"], self.fx.store)
        self.today = business_date_now(self.fx.store)
        cs, _ = CompanySettings.objects.get_or_create(company=self.fx.company)
        cs.ai_enabled = True
        cs.save()
        self.seed = 500

    def tearDown(self):
        providers.MOCK_OVERRIDES.clear()

    def shoot(self, *, method="bank", **ai):
        self.seed += 1
        data = pattern_png(self.seed)
        result = {"date": (self.today - timedelta(days=1)).isoformat(), "total_amount": "1728", "vendor": "ライフ", "summary": "飲み物・ストロー",
                  "tax_breakdown": [{"rate": "8", "taxable_incl": "1080", "tax": "80"}, {"rate": "10", "taxable_incl": "648", "tax": "58"}],
                  "suggested_accounts": [{"key": "purchases", "reason": "飲み物"}], "account_lines": self.LINES, "payment_method": "unknown"}
        result.update(ai)
        providers.MOCK_OVERRIDES[hashlib.sha256(data).hexdigest()[:16]] = result
        r = upload(self.staff, data, payment_method=method, auto_submit="1")
        self.assertEqual(r.status_code, 201, r.content)
        jobs.run_pending()
        return ExpenseReceipt.objects.get(id=r.json()["id"])

    def debits(self, source_type, source_id):
        jr = Journal.objects.get(source_type=source_type, source_id=str(source_id), is_void=False)
        return sorted((ln.account.key, ln.tax_category, ln.amount) for ln in JournalLine.objects.filter(journal=jr, side="debit").select_related("account"))

    def test_mixed_receipt_goes_in_split_by_account(self):
        rec = self.shoot(method="bank")
        self.assertEqual((rec.status, rec.auto_approved), ("approved", True))
        self.assertEqual(short(rec.approved_account_lines), [("purchases", "8", "1080"), ("supplies", "10", "648")])
        self.assertEqual(rec.account.key, "purchases")  # 代表の科目は金額の大きいほう
        self.assertEqual(self.debits("expense", rec.expense_id), [("purchases", "purchase_8", Decimal("1080")), ("supplies", "purchase_10", Decimal("648"))])
        # 承認者には科目名つきで見える。スタッフには科目を出さない
        full = self.owner.get(f"/api/expenses/receipts/{rec.id}").json()
        self.assertEqual([(x["account_name"], x["amount"]) for x in full["account_lines"]], [("仕入高", "1080"), ("消耗品費", "648")])
        self.assertEqual([x["account"] for x in full["ocr"]["account_lines"]], ["purchases", "supplies"])
        staff = self.staff.get(f"/api/expenses/receipts/{rec.id}").json()
        self.assertNotIn("account_lines", staff)
        self.assertNotIn("account_lines", staff["ocr"])

    def test_store_cash_split_journal(self):
        rec = self.shoot(method="store_cash", date=self.today.isoformat())
        self.assertEqual((rec.status, rec.cash_movement.amount, rec.own_journal), ("approved", Decimal("1728"), True))
        self.assertEqual(self.debits("receipt_cash", rec.id), [("purchases", "purchase_8", Decimal("1080")), ("supplies", "purchase_10", Decimal("648"))])

    def test_old_store_cash_split_as_office_cash(self):
        rec = self.shoot(method="store_cash", date=(self.today - timedelta(days=12)).isoformat())
        self.assertEqual((rec.status, rec.expense.paid_from), ("approved", "office_cash"))
        self.assertEqual(self.debits("expense", rec.expense_id), [("purchases", "purchase_8", Decimal("1080")), ("supplies", "purchase_10", Decimal("648"))])

    def test_single_account_receipt_is_not_split(self):
        rec = self.shoot(account_lines=[], suggested_accounts=[{"key": "supplies", "reason": ""}])
        self.assertEqual((rec.status, rec.approved_account_lines, rec.account.key), ("approved", [], "supplies"))

    def pending(self):
        rec = self.shoot(method="other")
        self.assertEqual(rec.status, "pending")
        return self.owner.get(f"/api/expenses/receipts/{rec.id}").json()

    def test_approver_edits_lines_and_corrects_back_to_one_account(self):
        full = self.pending()
        lines = [{"account": "purchases", "rate": "8", "amount": "1080", "items": "お茶"}, {"account": "supplies", "rate": "10", "amount": "300"},
                 {"account": "misc_expense", "rate": "10", "amount": "348", "items": "電池"}]
        r = self.owner.post(f"/api/expenses/receipts/{full['id']}/approve", {"account": "purchases", "payment_method": "card", "account_lines": lines,
                                                                           "version": full["version"]}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        rec = ExpenseReceipt.objects.get(id=full["id"])
        self.assertEqual(self.debits("expense", rec.expense_id), [("misc_expense", "purchase_10", Decimal("348")), ("purchases", "purchase_8", Decimal("1080")),
                                                                  ("supplies", "purchase_10", Decimal("300"))])
        # 訂正で 1 つの科目にまとめる（行を空で送る）→ 前の仕訳は取消、新しい仕訳は 1 科目
        old_expense = rec.expense_id
        r = self.owner.post(f"/api/expenses/receipts/{rec.id}/correct", {"account": "supplies", "account_lines": [], "payment_method": "card", "reason": "全部消耗品", "version": r.json()["version"]},
                            format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        rec.refresh_from_db()
        self.assertEqual((rec.approved_account_lines, rec.account.key), ([], "supplies"))
        self.assertFalse(Journal.objects.filter(source_type="expense", source_id=str(old_expense), is_void=False).exists())
        self.assertEqual(self.debits("expense", rec.expense_id), [("supplies", "purchase_10", Decimal("648")), ("supplies", "purchase_8", Decimal("1080"))])

    def test_wrong_lines_are_rejected_and_nothing_is_booked(self):
        full = self.pending()
        for lines in ([{"account": "purchases", "rate": "8", "amount": "1080"}, {"account": "supplies", "rate": "10", "amount": "600"}],
                      [{"account": "purchases", "rate": "8", "amount": "1080"}, {"account": "no_such", "rate": "10", "amount": "648"}]):
            r = self.owner.post(f"/api/expenses/receipts/{full['id']}/approve", {"account": "purchases", "payment_method": "card", "account_lines": lines,
                                                                               "version": full["version"]}, format="json", **key())
            self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(ExpenseReceipt.objects.get(id=full["id"]).status, "pending")

    def test_account_of_another_company_cannot_be_used(self):
        """別の会社の事業者だけにある科目（任意の科目）は、この事業者の行には使えない。"""
        fx2 = make_store("other", company_code="c2")
        tp2 = make_taxpayer(fx2, name="別の会社", entity_type="corporation", withholding=False)
        Account.objects.create(taxpayer=tp2, key="only_other", code="999", name="よその科目", category="expense", is_active=True)
        full = self.pending()
        lines = [{"account": "purchases", "rate": "8", "amount": "1080"}, {"account": "only_other", "rate": "10", "amount": "648"}]
        r = self.owner.post(f"/api/expenses/receipts/{full['id']}/approve", {"account": "purchases", "payment_method": "card", "account_lines": lines,
                                                                           "version": full["version"]}, format="json", **key())
        self.assertEqual(r.status_code, 400, r.content)

    def test_payable_split_journal(self):
        full = self.pending()
        lines = [{"account": "purchases", "rate": "8", "amount": "1080"}, {"account": "supplies", "rate": "10", "amount": "648"}]
        r = self.owner.post(f"/api/expenses/receipts/{full['id']}/approve", {"account": "purchases", "payment_method": "bank", "as_payable": True,
                                                                           "account_lines": lines, "version": full["version"]}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        rec = ExpenseReceipt.objects.get(id=full["id"])
        self.assertEqual(self.debits("payable", rec.payable_id), [("purchases", "purchase_8", Decimal("1080")), ("supplies", "purchase_10", Decimal("648"))])
