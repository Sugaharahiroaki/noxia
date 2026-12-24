"""
AI の仕分け（勘定科目・税率）のまま帳簿に入れる自動確定と、freee 取込用 CSV の「レシート分だけ」。

- 登録と同時に確定（口座・個人資金 → 経費、レジ現金 → レジ出金と 1 枚 1 仕訳）。決められないものは確認待ちに残る
- レシート分の CSV と全部の仕訳の CSV は同じ「出力済み」の印を使い、同じレシートが両方に出ない
- 帳簿に入った後の取消、CSV に出した後に取り消した仕訳のお知らせ
"""
import csv
import hashlib
import io
import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings

from apps.accounting import journals
from apps.accounting.models import Expense, Journal, JournalLine
from apps.accounting.tests.helpers import key, make_taxpayer
from apps.cash.models import CashMovement
from apps.cash.services import get_or_open_business_day
from apps.core import jobs
from apps.core.business_date import business_date_now
from apps.core.models import CompanySettings
from apps.core.testing import add_user, client_for, make_store, standard_fixture
from apps.expenses.models import ExpenseReceipt, ExpenseReceiptEvent
from apps.expenses.ocr import providers

from .test_receipts import close_day, pattern_png, upload

MEDIA = tempfile.mkdtemp(prefix="noxia-test-autoconfirm-")


def tearDownModule():
    shutil.rmtree(MEDIA, ignore_errors=True)


@override_settings(MEDIA_ROOT=MEDIA, RECEIPT_AI_PROVIDER="mock")
class AutoConfirmTests(TestCase):
    def setUp(self):
        providers.MOCK_OVERRIDES.clear()
        self.fx = standard_fixture()
        self.tp = make_taxpayer(self.fx, name="個人 夜子", entity_type="sole_proprietor", withholding=False)
        self.owner = client_for(self.fx.users["owner"], self.fx.store)
        self.manager = client_for(self.fx.users["manager"], self.fx.store)
        self.staff = client_for(self.fx.users["staff"], self.fx.store)
        self.today = business_date_now(self.fx.store)
        self.yesterday = self.today - timedelta(days=1)
        cs, _ = CompanySettings.objects.get_or_create(company=self.fx.company)
        cs.ai_enabled = True
        cs.save()
        self.seed = 100

    def tearDown(self):
        providers.MOCK_OVERRIDES.clear()

    def shoot(self, client=None, *, method="bank", submit=True, run=True, data=None, **ai):
        """撮影 → AI 読取（模擬。ai で読取結果を上書き）→ 登録。登録後の応答（スタッフ向け）を返す。"""
        client = client or self.staff
        if data is None:
            self.seed += 1
            data = pattern_png(self.seed)
        result = {"date": self.yesterday.isoformat(), "total_amount": "3240", "vendor": "酒のやまや", "summary": "お酒・氷",
                  "tax_breakdown": [{"rate": "8", "taxable_incl": "1080", "tax": "80"}, {"rate": "10", "taxable_incl": "2160", "tax": "196"}],
                  "suggested_accounts": [{"key": "purchases", "reason": "お酒の仕入"}, {"key": "supplies", "reason": ""}]}
        result.update(ai)
        providers.MOCK_OVERRIDES[hashlib.sha256(data).hexdigest()[:16]] = result
        r = upload(client, data, payment_method=method)
        self.assertEqual(r.status_code, 201, r.content)
        rid = r.json()["id"]
        if run:
            jobs.run_pending()
        if submit:
            r = client.post(f"/api/expenses/receipts/{rid}/submit", {}, format="json", **key())
            self.assertEqual(r.status_code, 200, r.content)
            return r.json()
        return client.get(f"/api/expenses/receipts/{rid}").json()

    def rows(self, res):
        return list(csv.reader(io.StringIO(res.content.decode("utf-8-sig"))))

    # --- 自動確定 ---
    def test_bank_receipt_goes_to_books_split_by_tax_rate(self):
        d = self.shoot(method="bank")
        self.assertEqual(d["status"], "approved")
        self.assertTrue(d["auto_approved"])
        self.assertTrue(d["can_void"])
        for k in ("account", "account_key", "approved_tax_category", "journal"):  # スタッフ向けの応答に科目は無い
            self.assertNotIn(k, d)
        r = ExpenseReceipt.objects.get(id=d["id"])
        self.assertIsNone(r.reviewed_by)  # 人は承認していない
        self.assertEqual(r.account.key, "purchases")
        exp = Expense.objects.get(id=r.expense_id)
        self.assertEqual((exp.paid_from, exp.amount, exp.account.key, exp.date), ("bank", Decimal("3240"), "purchases", self.yesterday))
        jr = Journal.objects.get(source_type="expense", source_id=str(exp.id), is_void=False)
        debit = sorted((ln.tax_category, ln.amount) for ln in JournalLine.objects.filter(journal=jr, side="debit"))
        self.assertEqual(debit, [("purchase_10", Decimal("2160")), ("purchase_8", Decimal("1080"))])
        credit = JournalLine.objects.get(journal=jr, side="credit")
        self.assertEqual((credit.account.key, credit.amount), ("bank", Decimal("3240")))
        actions = list(ExpenseReceiptEvent.objects.filter(receipt_id=d["id"]).order_by("id").values_list("action", flat=True))
        self.assertEqual(actions[-2:], ["submit", "auto_approve"])
        self.assertIsNone(ExpenseReceiptEvent.objects.get(receipt_id=d["id"], action="auto_approve").actor)
        # オーナーには科目・税率・仕訳の番号が見える
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        self.assertEqual((full["account_key"], full["auto_approved"]), ("purchases", True))
        self.assertEqual([x["rate"] for x in full["approved_tax_breakdown"]], ["8", "10"])
        self.assertEqual(full["journal"], {"journal_id": jr.id, "exported_at": None, "changed": False})
        lst = self.owner.get("/api/expenses/receipts?status=approved").json()["items"]
        self.assertEqual(lst[0]["journal"]["journal_id"], jr.id)

    def test_submitted_before_ai_finishes_is_confirmed_by_the_job(self):
        self.seed += 1
        data = pattern_png(self.seed)
        providers.MOCK_OVERRIDES[hashlib.sha256(data).hexdigest()[:16]] = {"date": self.yesterday.isoformat(), "total_amount": "2200", "tax_breakdown": [],
                                                                         "suggested_accounts": [{"key": "supplies", "reason": ""}]}
        r = upload(self.staff, data, payment_method="owner_personal", submit="1")
        self.assertEqual(r.json()["status"], "ocr_running")
        jobs.run_pending()
        rec = ExpenseReceipt.objects.get(id=r.json()["id"])
        self.assertEqual((rec.status, rec.auto_approved), ("approved", True))
        self.assertEqual(rec.expense.paid_from, "owner_personal")
        # 税率の記載が無いレシートは 10% として 1 行
        jr = Journal.objects.get(source_type="expense", source_id=str(rec.expense_id))
        self.assertEqual([(ln.tax_category, ln.amount) for ln in JournalLine.objects.filter(journal=jr, side="debit")], [("purchase_10", Decimal("2200"))])

    def test_untaxed_account_without_printed_rate_is_out_of_scope(self):
        d = self.shoot(method="bank", total_amount="5000", tax_breakdown=[], suggested_accounts=[{"key": "taxes_dues", "reason": "印紙"}])
        self.assertEqual(d["status"], "approved")
        exp = ExpenseReceipt.objects.get(id=d["id"]).expense
        jr = Journal.objects.get(source_type="expense", source_id=str(exp.id))
        self.assertEqual(JournalLine.objects.get(journal=jr, side="debit").tax_category, "out_of_scope")

    def test_store_cash_becomes_register_payout_and_own_journal(self):
        d = self.shoot(method="store_cash", date=self.today.isoformat())
        self.assertEqual(d["status"], "approved")
        r = ExpenseReceipt.objects.get(id=d["id"])
        mv = r.cash_movement
        self.assertEqual((mv.kind, mv.amount, mv.account.key, mv.performed_by), ("expense", Decimal("3240"), "purchases", self.fx.users["staff"]))
        self.assertTrue(r.own_journal)
        self.assertFalse(Expense.objects.exists())
        # レジの理論現金から引かれる
        s = self.manager.get("/api/cash/current").json()["day"]["summary"]
        self.assertEqual(Decimal(s["cash_out_expense"]), Decimal("3240"))
        # 1 枚 1 仕訳。税率ごとに分かれる（締める前でも帳簿に出る）
        jr = Journal.objects.get(source_type="receipt_cash", source_id=str(r.id), is_void=False)
        debit = sorted((ln.account.key, ln.tax_category, ln.amount) for ln in JournalLine.objects.filter(journal=jr, side="debit"))
        self.assertEqual(debit, [("purchases", "purchase_10", Decimal("2160")), ("purchases", "purchase_8", Decimal("1080"))])
        credit = JournalLine.objects.get(journal=jr, side="credit")
        self.assertEqual((credit.account.key, credit.amount), ("cash", Decimal("3240")))
        # 締めても日次仕訳には入らない（二重にならない）
        close_day(self.manager)
        journals.build(self.tp, self.today - timedelta(days=3), self.today)
        daily = Journal.objects.get(source_type="daily")
        self.assertFalse(JournalLine.objects.filter(journal=daily, account__key__in=["purchases", "misc_expense"]).exists())
        self.assertEqual(Journal.objects.filter(source_type="receipt_cash", is_void=False).count(), 1)

    def test_store_cash_links_to_register_payout_entered_first(self):
        mv_id = self.manager.post("/api/cash/movements", {"kind": "expense", "amount": "1100", "reason": "氷"}, format="json", **key()).json()["id"]
        d = self.shoot(method="store_cash", date=self.today.isoformat(), total_amount="1100", tax_breakdown=[{"rate": "8", "taxable_incl": "1100", "tax": "81"}])
        self.assertEqual(d["status"], "approved")
        self.assertEqual(CashMovement.objects.filter(kind="expense").count(), 1)  # 出金を増やさず、先に入れた出金に結び付く
        self.assertEqual(ExpenseReceipt.objects.get(id=d["id"]).cash_movement_id, mv_id)
        jr = Journal.objects.get(source_type="receipt_cash", is_void=False)
        self.assertEqual(JournalLine.objects.get(journal=jr, side="debit").tax_category, "purchase_8")

    def test_store_cash_after_midnight_goes_to_the_open_business_day(self):
        """深夜 0 時を過ぎたレシート（日付は翌日）は、開いている営業日のレジ出金になる。"""
        from apps.cash.models import BusinessDay

        day = BusinessDay.objects.get(store=self.fx.store, status="open")
        BusinessDay.objects.filter(pk=day.pk).update(date=self.yesterday)
        d = self.shoot(method="store_cash", date=self.today.isoformat())
        self.assertEqual(d["status"], "approved")
        mv = ExpenseReceipt.objects.get(id=d["id"]).cash_movement
        self.assertEqual(mv.business_day_id, day.id)
        self.assertEqual(Journal.objects.get(source_type="receipt_cash").issue_date, self.yesterday)

    def test_undecided_account_goes_in_as_supplies(self):
        """AI が科目を決められなかったものも、お店で使う消耗品（消耗品費）として帳簿に入れる。あとから PC で直せる。"""
        d = self.shoot(suggested_accounts=[])
        self.assertEqual((d["status"], d["auto_approved"]), ("approved", True))
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        self.assertEqual(full["account_key"], "supplies")
        self.assertIn("決められなかった", full["approved_note"])
        self.assertFalse(ExpenseReceiptEvent.objects.filter(receipt_id=d["id"], action="auto_skip").exists())

    def test_old_store_cash_goes_in_as_office_cash(self):
        """店舗現金でも、レシートの日のレジがもう締め済み・開店記録なし（何日も前のレシート）なら、手許現金（レジ以外）の経費で入れる。締め済みのレジは変えない。"""
        d = self.shoot(method="store_cash", date=(self.today - timedelta(days=10)).isoformat(), total_amount="777", tax_breakdown=[])
        self.assertEqual(d["status"], "approved")
        rec = ExpenseReceipt.objects.get(id=d["id"])
        self.assertIsNone(rec.cash_movement)
        self.assertEqual((rec.expense.paid_from, rec.expense.amount, rec.approved_payment_method), ("office_cash", Decimal("777"), "store_cash"))
        self.assertIn("手許現金", rec.approved_note)
        self.assertFalse(CashMovement.objects.filter(amount=Decimal("777")).exists())
        jr = Journal.objects.get(source_type="expense", source_id=str(rec.expense_id), is_void=False)
        self.assertEqual(JournalLine.objects.get(journal=jr, side="credit").account.key, "cash")

    def test_things_ai_cannot_decide_stay_pending_with_a_reason(self):
        # 同じファイル（重複の疑い）は人が確認する
        data = pattern_png(900)
        a = self.shoot(data=data, total_amount="5500", tax_breakdown=[])
        b = self.shoot(data=data, total_amount="5500", tax_breakdown=[])
        self.assertEqual((a["status"], b["status"]), ("approved", "pending"))
        self.assertIn("同じ領収書", self.owner.get(f"/api/expenses/receipts/{b['id']}").json()["auto_note"])
        # 支払方法が「その他」・複数枚・領収書でない
        self.assertEqual(self.shoot(method="other", total_amount="801", tax_breakdown=[])["status"], "pending")
        self.assertEqual(self.shoot(receipt_count=2, total_amount="802", tax_breakdown=[])["status"], "pending")
        self.assertEqual(self.shoot(is_receipt=False, total_amount="803", tax_breakdown=[])["status"], "pending")
        # 金額を手で直して、税率の内訳と合わなくなった
        d = self.shoot(submit=False, total_amount="4400", tax_breakdown=[{"rate": "10", "taxable_incl": "4400", "tax": "400"}])
        r = self.staff.patch(f"/api/expenses/receipts/{d['id']}", {"total_amount": "4500", "version": d["version"]}, format="json")
        r = self.staff.post(f"/api/expenses/receipts/{d['id']}/submit", {"version": r.json()["version"]}, format="json", **key())
        self.assertEqual(r.json()["status"], "pending")
        self.assertIn("内訳", self.owner.get(f"/api/expenses/receipts/{d['id']}").json()["auto_note"])
        # 確認待ちに残ったものは、これまでどおり人が承認できる
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/approve", {"account": "supplies", "version": full["version"], "tax_breakdown": []}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["status"], r.json()["auto_approved"], r.json()["auto_note"]), ("approved", False, ""))

    def test_setting_off_keeps_manual_approval(self):
        self.assertTrue(self.owner.get("/api/expenses/settings/ai").json()["auto_confirm"])
        self.assertEqual(self.manager.put("/api/expenses/settings/ai", {"ai_auto_confirm": False}, format="json").status_code, 403)
        r = self.owner.put("/api/expenses/settings/ai", {"ai_auto_confirm": False}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(r.json()["auto_confirm"])
        d = self.shoot()
        self.assertEqual(d["status"], "pending")
        self.assertEqual(self.owner.get(f"/api/expenses/receipts/{d['id']}").json()["auto_note"], "")
        self.assertFalse(Expense.objects.exists())

    def test_resubmit_after_return_is_not_auto_confirmed(self):
        d = self.shoot(method="other")
        self.assertEqual(d["status"], "pending")
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/return", {"reason": "写真がぼけている", "version": full["version"]}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        ExpenseReceipt.objects.filter(id=d["id"]).update(payment_method="bank")
        r = self.staff.post(f"/api/expenses/receipts/{d['id']}/submit", {}, format="json", **key())
        self.assertEqual(r.json()["status"], "pending")  # 差し戻した人がもう一度見る

    def test_business_day_of_another_store_is_rejected(self):
        fx2 = make_store("s2", company=self.fx.company)
        other_day = get_or_open_business_day(fx2.store, self.fx.users["owner"])
        d = self.shoot(method="store_cash", date=self.today.isoformat(), receipt_count=2)
        self.assertEqual(d["status"], "pending")
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/approve", {"account": "supplies", "version": full["version"], "business_day_id": other_day.id},
                            format="json", **key())
        self.assertEqual(r.status_code, 400, r.content)
        self.assertFalse(CashMovement.objects.filter(business_day=other_day).exists())

    # --- 帳簿に入った後の取消 ---
    def test_void_after_auto_confirm_reverses_the_books(self):
        d = self.shoot(method="store_cash", date=self.today.isoformat())
        r = self.staff.post(f"/api/expenses/receipts/{d['id']}/void", {}, format="json", **key())
        self.assertEqual(r.status_code, 400)  # 理由必須
        # ほかのスタッフは取り消せない（自分が登録したものだけ）
        from apps.core.testing import add_user

        c2 = client_for(add_user(self.fx, "staff2", store_role="staff", username="staff2_auto"), self.fx.store)
        self.assertEqual(c2.post(f"/api/expenses/receipts/{d['id']}/void", {"reason": "x"}, format="json", **key()).status_code, 404)
        r = self.staff.post(f"/api/expenses/receipts/{d['id']}/void", {"reason": "登録直後の取り消し"}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["status"], "voided")
        rec = ExpenseReceipt.objects.get(id=d["id"])
        self.assertIsNone(rec.cash_movement_id)
        self.assertTrue(CashMovement.objects.get(kind="expense").is_voided)  # レジの出金も取消
        self.assertTrue(Journal.objects.get(source_type="receipt_cash", source_id=str(d["id"])).is_void)
        s = self.manager.get("/api/cash/current").json()["day"]["summary"]
        self.assertEqual(Decimal(s["cash_out_expense"]), Decimal("0"))

    def test_human_approved_receipt_can_be_voided_only_by_approver(self):
        cs = CompanySettings.objects.get(company=self.fx.company)
        cs.ai_auto_confirm = False
        cs.save()
        d = self.shoot()
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/approve", {"account": "supplies", "version": full["version"]}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(self.staff.get(f"/api/expenses/receipts/{d['id']}").json()["can_void"])
        self.assertEqual(self.staff.post(f"/api/expenses/receipts/{d['id']}/void", {"reason": "x"}, format="json", **key()).status_code, 403)
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/void", {"reason": "私物だった"}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(Expense.objects.get().is_voided)
        self.assertTrue(Journal.objects.get(source_type="expense").is_void)

    # --- freee 取込用 CSV（レシート分だけ） ---
    def test_receipt_csv_and_full_csv_never_export_the_same_receipt_twice(self):
        bank = self.shoot(method="bank")
        cash = self.shoot(method="store_cash", date=self.today.isoformat(), total_amount="1100", vendor="氷屋 山田商店", summary="氷",
                          tax_breakdown=[{"rate": "8", "taxable_incl": "1100", "tax": "81"}])
        self.assertEqual((bank["status"], cash["status"]), ("approved", "approved"))
        # 領収書ではない経費（家賃など）は「レシート分」には出ない
        r = self.owner.post("/api/accounting/expenses", {"date": self.yesterday.isoformat(), "amount": "88000", "tax_rate": "10", "account_key": "rent",
                                                         "counterparty": "大家", "description": "家賃", "paid_from": "bank"}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        journals.build(self.tp, self.yesterday, self.today)
        st = self.owner.get("/api/accounting/freee/csv-status?scope=receipts").json()
        self.assertEqual((st["total"], st["new"], st["from"], st["scope"]), (2, 2, None, "receipts"))
        res = self.owner.get("/api/accounting/freee.csv?scope=receipts&only_new=1")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res["X-Journal-Count"], "2")
        self.assertIn("freee_receipts_", res["Content-Disposition"])
        rows = self.rows(res)
        self.assertEqual(rows[0][:9], ["伝票番号", "取引日", "借方勘定科目", "借方税区分", "借方金額", "貸方勘定科目", "貸方税区分", "貸方金額", "摘要"])
        body = rows[1:]
        self.assertEqual(len(body), 3)  # 口座払い 8%・10% の 2 行 ＋ レジ現金 8% の 1 行
        by_tax = {(row[2], row[3], row[4]) for row in body}
        self.assertEqual(by_tax, {("仕入高", "課対仕入8%（軽）", "1080"), ("仕入高", "課対仕入10%", "2160"), ("仕入高", "課対仕入8%（軽）", "1100")})
        self.assertEqual({(row[5], row[7]) for row in body if row[5]}, {("普通預金", "3240"), ("現金", "1100")})
        self.assertTrue(any("酒のやまや" in row[8] for row in body))  # 摘要に支払先
        self.assertTrue(any("氷屋 山田商店" in row[8] for row in body))
        self.assertNotIn("地代家賃", {row[2] for row in body})
        # 出したレシートは「出力済み」。もう一度押しても出ない
        self.assertEqual(self.owner.get("/api/accounting/freee.csv?scope=receipts&only_new=1")["X-Journal-Count"], "0")
        full = self.owner.get(f"/api/expenses/receipts/{bank['id']}").json()
        self.assertIsNotNone(full["journal"]["exported_at"])
        # 全部の仕訳の CSV（未出力分）には、レシートはもう出ない。家賃だけ出る
        res = self.owner.get(f"/api/accounting/freee.csv?from={self.yesterday.isoformat()}&to={self.today.isoformat()}&only_new=1")
        self.assertEqual(res["X-Journal-Count"], "1")
        self.assertEqual({row[2] for row in self.rows(res)[1:]}, {"地代家賃"})

    def test_receipt_csv_can_be_exported_again_by_period(self):
        """出力済みのレシートも、期間を指定すれば何回でも出せる（未出力だけの CSV には出ないまま）。"""
        self.shoot(method="bank")
        self.shoot(method="owner_personal", date=(self.yesterday - timedelta(days=60)).isoformat(), vendor="昔の店")
        self.assertEqual(self.owner.get("/api/accounting/freee.csv?scope=receipts&only_new=1")["X-Journal-Count"], "2")
        q = f"scope=receipts&from={self.yesterday.isoformat()}&to={self.today.isoformat()}"
        st = self.owner.get(f"/api/accounting/freee/csv-status?{q}").json()
        self.assertEqual((st["total"], st["new"]), (1, 0))
        for _ in range(3):
            res = self.owner.get(f"/api/accounting/freee.csv?{q}")
            self.assertEqual(res.status_code, 200, res.content)
            self.assertEqual(res["X-Journal-Count"], "1")  # 期間の外のレシートは入らない
            body = self.rows(res)[1:]
            self.assertTrue(any("酒のやまや" in row[8] for row in body))
            self.assertFalse(any("昔の店" in row[8] for row in body))
        self.assertEqual(self.owner.get("/api/accounting/freee.csv?scope=receipts&only_new=1")["X-Journal-Count"], "0")
        self.assertEqual(self.staff.get(f"/api/accounting/freee.csv?{q}").status_code, 403)

    def test_full_csv_first_then_receipt_csv_is_empty(self):
        self.shoot(method="bank")
        res = self.owner.get(f"/api/accounting/freee.csv?from={self.yesterday.isoformat()}&to={self.today.isoformat()}&only_new=1")
        self.assertEqual(res["X-Journal-Count"], "1")
        self.assertEqual(self.owner.get("/api/accounting/freee.csv?scope=receipts&only_new=1")["X-Journal-Count"], "0")
        self.assertEqual(self.owner.get("/api/accounting/freee/csv-status?scope=receipts").json()["new"], 0)

    def test_receipt_csv_permissions_and_other_company(self):
        self.shoot(method="bank")
        self.assertEqual(self.staff.get("/api/accounting/freee.csv?scope=receipts").status_code, 403)
        self.assertEqual(self.manager.get("/api/accounting/freee.csv?scope=receipts").status_code, 403)
        self.assertEqual(self.owner.get("/api/accounting/freee.csv?scope=bogus").status_code, 400)
        # 他社のオーナーには、この会社のレシートは出ない
        fxb = standard_fixture("sb", company_code="cb")
        make_taxpayer(fxb, name="B", withholding=False)
        ob = client_for(fxb.users["owner"], fxb.store)
        res = ob.get("/api/accounting/freee.csv?scope=receipts")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res["X-Journal-Count"], "0")
        self.assertEqual(Journal.objects.filter(freee_csv_exported_at__isnull=False).count(), 0)

    def test_void_after_export_is_listed_until_acknowledged(self):
        d = self.shoot(method="bank")
        self.owner.get("/api/accounting/freee.csv?scope=receipts&only_new=1")
        # CSV に出した後は、登録したスタッフは取り消せない（freee 側の仕訳も消す必要がある）
        r = self.staff.post(f"/api/expenses/receipts/{d['id']}/void", {"reason": "間違い"}, format="json", **key())
        self.assertEqual(r.status_code, 403)
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/void", {"reason": "間違い"}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        jr = Journal.objects.get(source_type="expense")
        self.assertTrue(jr.is_void)
        st = self.owner.get("/api/accounting/freee/csv-status?scope=receipts").json()
        self.assertEqual([v["id"] for v in st["voided"]], [jr.id])
        st = self.owner.get(f"/api/accounting/freee/csv-status?from={self.yesterday.isoformat()}&to={self.today.isoformat()}").json()
        self.assertEqual([v["id"] for v in st["voided"]], [jr.id])
        # 他社のオーナーは、この仕訳の番号を渡しても外せない
        fxb = standard_fixture("sb", company_code="cb")
        make_taxpayer(fxb, name="B", withholding=False)
        ob = client_for(fxb.users["owner"], fxb.store)
        self.assertEqual(ob.post("/api/accounting/freee/csv-voided-ack", {"journal_ids": [jr.id]}, format="json", **key()).status_code, 404)
        self.assertEqual(self.manager.post("/api/accounting/freee/csv-voided-ack", {"journal_ids": [jr.id]}, format="json", **key()).status_code, 403)
        self.assertEqual(self.owner.post("/api/accounting/freee/csv-voided-ack", {"journal_ids": []}, format="json", **key()).status_code, 400)
        r = self.owner.post("/api/accounting/freee/csv-voided-ack", {"journal_ids": [jr.id]}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.owner.get("/api/accounting/freee/csv-status?scope=receipts").json()["voided"], [])

    def test_correction_after_auto_confirm_keeps_one_journal_per_receipt(self):
        d = self.shoot(method="store_cash", date=self.today.isoformat())
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/correct", {"account": "supplies", "reason": "科目の誤り", "version": full["version"],
                                                                         "tax_breakdown": [{"rate": "10", "taxable_incl": "3240", "tax": "294"}]},
                            format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["account_key"], r.json()["auto_approved"]), ("supplies", False))
        jr = Journal.objects.get(source_type="receipt_cash")  # 同じ仕訳が書き換わる（2 つにならない）
        self.assertFalse(jr.is_void)
        self.assertEqual(jr.revision, 2)
        self.assertEqual([(ln.account.key, ln.tax_category, ln.amount) for ln in JournalLine.objects.filter(journal=jr, side="debit")],
                         [("supplies", "purchase_10", Decimal("3240"))])
        self.assertEqual(CashMovement.objects.filter(kind="expense", is_voided=False).count(), 1)
        # レジ現金から口座払いに訂正したら、レジ現金の仕訳は取消になり、経費の仕訳ができる
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/correct", {"account": "supplies", "reason": "払った所の誤り", "version": full["version"],
                                                                         "payment_method": "bank"}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(Journal.objects.get(source_type="receipt_cash").is_void)
        self.assertEqual(Journal.objects.filter(source_type="expense", is_void=False).count(), 1)
        self.assertFalse(CashMovement.objects.filter(kind="expense", is_voided=False).exists())


@override_settings(MEDIA_ROOT=MEDIA, RECEIPT_AI_PROVIDER="mock")
class AutoSubmitTests(TestCase):
    """撮ったらそのまま登録（auto_submit）: 読み取れたものは登録まで進み、読み取れないもの・疑わしいものだけ下書きに残る。"""

    setUp = AutoConfirmTests.setUp
    tearDown = AutoConfirmTests.tearDown

    def snap(self, *, method="bank", data=None, run=True, **ai):
        if data is None:
            self.seed += 1
            data = pattern_png(self.seed)
        result = {"date": self.yesterday.isoformat(), "total_amount": "3240", "vendor": f"商店{self.seed}", "tax_breakdown": [],
                  "suggested_accounts": [{"key": "supplies", "reason": ""}], "payment_method": "unknown"}
        result.update(ai)
        error = result.pop("error", None)
        providers.MOCK_OVERRIDES[hashlib.sha256(data).hexdigest()[:16]] = error or result
        r = upload(self.staff, data, payment_method=method, auto_submit="1")
        self.assertEqual(r.status_code, 201, r.content)
        if run:
            jobs.run_pending()
        return self.staff.get(f"/api/expenses/receipts/{r.json()['id']}").json()

    def test_readable_receipt_is_registered_without_confirmation(self):
        d = self.snap()
        self.assertEqual((d["status"], d["auto_approved"], d["check_note"]), ("approved", True, ""))
        d = self.snap(method="store_cash", date=self.today.isoformat(), total_amount="1200", payment_method="cash")
        self.assertEqual((d["status"], d["register_cash"]["amount"]), ("approved", "1200.00"))
        self.assertEqual(CashMovement.objects.filter(kind="expense", is_voided=False).count(), 1)

    def test_unreadable_or_doubtful_receipt_waits_for_a_person(self):
        self.snap(total_amount="9000", vendor="酒のやまや")
        cases = [
            ({"total_amount": None}, "金額"), ({"date": None}, "日付"),
            ({"is_receipt": False}, "ではない"), ({"receipt_count": 2}, "複数"),
            ({"date": (self.today + timedelta(days=5)).isoformat()}, "先の日"),
            ({"tax_breakdown": [{"rate": "10", "taxable_incl": "1000", "tax": None}]}, "内訳"),
            ({"total_amount": "9000", "vendor": "酒のやまや"}, "同じ領収書"),
            ({"method": "store_cash", "date": self.today.isoformat(), "payment_method": "card"}, "現金ではない"),
            ({"method": "card", "payment_method": "cash"}, "現金で払った"),
        ]
        for i, (over, word) in enumerate(cases):
            with self.subTest(word=word):
                d = self.snap(**{"total_amount": str(2000 + i), **over})
                self.assertEqual(d["status"], "draft")
                self.assertIn(word, d["check_note"])
                self.assertIsNone(d["submitted_at"])
        self.assertFalse(CashMovement.objects.filter(kind="expense").exists())  # 確認の前にレジから引かない

    def test_person_fixes_the_missing_value_and_registers(self):
        d = self.snap(total_amount=None)
        r = self.staff.patch(f"/api/expenses/receipts/{d['id']}", {"total_amount": "1500", "version": d["version"]}, format="json")
        r = self.staff.post(f"/api/expenses/receipts/{d['id']}/submit", {"version": r.json()["version"]}, format="json", **key())
        self.assertEqual((r.json()["status"], r.json()["check_note"]), ("approved", ""))

    def test_read_failure_stays_as_draft(self):
        d = self.snap(error=providers.OcrError("AI のエラー (400)"))
        self.assertEqual((d["status"], d["ocr"]["status"]), ("draft", "failed"))

    def test_undecided_account_or_missing_vendor_is_registered_as_is(self):
        """科目が決まらない・お店の名前が読めないものも、確認なしで帳簿に入れる（金額・日付があれば入れられる）。"""
        d = self.snap(suggested_accounts=[])
        self.assertEqual((d["status"], d["check_note"]), ("approved", ""))
        self.assertNotIn("auto_note", d)  # 科目の話はスタッフに出さない
        self.assertEqual(ExpenseReceipt.objects.get(id=d["id"]).account.key, "supplies")
        d = self.snap(vendor=None, total_amount="4321")
        self.assertEqual((d["status"], d["vendor"]), ("approved", ""))

    def test_payment_method_can_be_changed_while_reading(self):
        d = self.snap(method="store_cash", run=False)
        url = f"/api/expenses/receipts/{d['id']}"
        self.assertEqual(self.staff.patch(url, {"total_amount": "1"}, format="json").status_code, 409)
        self.assertEqual(self.staff.patch(url, {"payment_method": "owner_personal"}, format="json").status_code, 200)
        fx2 = make_store("s2", company=self.fx.company)
        other = client_for(add_user(fx2, "other", store_role="staff"), fx2.store)
        self.assertIn(other.patch(url, {"payment_method": "bank"}, format="json").status_code, (403, 404))
        jobs.run_pending()
        rec = ExpenseReceipt.objects.get(id=d["id"])
        self.assertEqual((rec.status, rec.payment_method, rec.expense.paid_from), ("approved", "owner_personal", "owner_personal"))

    def test_changes_made_while_the_ai_is_answering_are_kept(self):
        """AI の応答を待つあいだの取消・支払方法の変更を、読み取りの結果で上書きしない。"""
        original = providers.MockProvider.read

        def during(action):
            def read(provider, *a, **k):
                action()
                return original(provider, *a, **k)
            return patch.object(providers.MockProvider, "read", read)

        d = self.snap(run=False)
        with during(lambda: self.staff.post(f"/api/expenses/receipts/{d['id']}/void", {"reason": "撮り直し"}, format="json", **key())):
            jobs.run_pending()
        self.assertEqual(ExpenseReceipt.objects.get(id=d["id"]).status, "voided")
        self.assertFalse(Expense.objects.exists())
        d = self.snap(run=False)
        with during(lambda: self.staff.patch(f"/api/expenses/receipts/{d['id']}", {"payment_method": "owner_personal"}, format="json")):
            jobs.run_pending()
        self.assertEqual(ExpenseReceipt.objects.get(id=d["id"]).expense.paid_from, "owner_personal")
