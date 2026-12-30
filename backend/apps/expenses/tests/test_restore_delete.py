"""
却下・取消の領収書: 金額・日付を入れ直してもう一度登録する（restore）、一覧から削除する（delete）。

- 承認できる人が登録し直すと、AI の「領収書ではない」では止めずに帳簿に入る。AI がまだ読んでいなければ読み直してから入る
- 却下されたものをスタッフが登録し直すと、自動では入らず確認待ち
- 一度も帳簿に入れていないものは写真ごと消す。帳簿に入れてから取り消したものは一覧から消すだけ（写真と取消の記録は残す）
"""
import hashlib
import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounting.models import Evidence, Expense, Journal, JournalLine
from apps.accounting.tests.helpers import key, make_taxpayer
from apps.cash.models import CashMovement
from apps.cash.services import get_or_open_business_day
from apps.core import jobs
from apps.core.business_date import business_date_now
from apps.core.models import AuditLog, CompanySettings
from apps.core.testing import client_for, make_store, standard_fixture
from apps.expenses.models import ExpenseReceipt, ExpenseReceiptEvent
from apps.expenses.ocr import providers

from .test_receipts import pattern_png, upload

MEDIA = tempfile.mkdtemp(prefix="noxia-test-restore-")


def tearDownModule():
    shutil.rmtree(MEDIA, ignore_errors=True)


@override_settings(MEDIA_ROOT=MEDIA, RECEIPT_AI_PROVIDER="mock")
class RestoreDeleteTests(TestCase):
    def setUp(self):
        providers.MOCK_OVERRIDES.clear()
        self.fx = standard_fixture()
        self.tp = make_taxpayer(self.fx, name="個人 夜子", entity_type="sole_proprietor", withholding=False)
        self.owner = client_for(self.fx.users["owner"], self.fx.store)
        self.manager = client_for(self.fx.users["manager"], self.fx.store)
        self.staff = client_for(self.fx.users["staff"], self.fx.store)
        self.today = business_date_now(self.fx.store)
        self.yesterday = self.today - timedelta(days=1)
        self.ai(True)
        self.seed = 7000

    def tearDown(self):
        providers.MOCK_OVERRIDES.clear()

    def ai(self, on):
        cs, _ = CompanySettings.objects.get_or_create(company=self.fx.company)
        cs.ai_enabled = on
        cs.save()

    # --- 部品 ---
    def shoot(self, client=None, *, method="bank", read=True, **ai):
        """撮って読み取る（登録はしない = 下書き）。read=False は AI がまだ読んでいない（オフのころに撮った）もの。"""
        self.seed += 1
        data = pattern_png(self.seed)
        result = {"date": self.yesterday.isoformat(), "total_amount": "3240", "vendor": "お茶の山田園", "summary": "ウーロン茶",
                  "tax_breakdown": [{"rate": "8", "taxable_incl": "3240", "tax": "240"}], "suggested_accounts": [{"key": "purchases", "reason": "飲み物"}]}
        result.update(ai)
        providers.MOCK_OVERRIDES[hashlib.sha256(data).hexdigest()[:16]] = result
        if not read:
            self.ai(False)
        r = upload(client or self.staff, data, payment_method=method)
        self.assertEqual(r.status_code, 201, r.content)
        if read:
            jobs.run_pending()
        else:
            self.ai(True)
        return ExpenseReceipt.objects.get(id=r.json()["id"])

    def act(self, client, r, action, body=None, **kw):
        return client.post(f"/api/expenses/receipts/{r.id}/{action}", body or {}, format="json", **(kw or key()))

    def rejected(self, **kw):
        r = self.shoot(**kw)
        res = self.act(self.owner, r, "reject", {"reason": "領収書ではない"})
        self.assertEqual(res.status_code, 200, res.content)
        r.refresh_from_db()
        self.assertEqual(r.status, "rejected")
        return r

    def booked_then_voided(self, **kw):
        r = self.shoot(**kw)
        res = self.act(self.staff, r, "submit")
        self.assertEqual(res.json()["status"], "approved", res.content)
        res = self.act(self.owner, r, "void", {"reason": "間違い"})
        self.assertEqual(res.status_code, 200, res.content)
        r.refresh_from_db()
        return r

    def actions(self, r):
        return list(ExpenseReceiptEvent.objects.filter(receipt_id=r.id).order_by("id").values_list("action", flat=True))

    # --- もう一度登録する（承認できる人） ---
    def test_owner_books_a_rejected_receipt_with_account_from_owner_money(self):
        """PC の経費・領収書管理: 却下した領収書を、オーナー個人資金の支出として帳簿に入れる。"""
        r = self.rejected(method="store_cash", vendor="NTT西日本", total_amount="5500", tax_breakdown=[{"rate": "10", "taxable_incl": "5500", "tax": "500"}],
                          suggested_accounts=[{"key": "communication", "reason": ""}])
        d = self.owner.get(f"/api/expenses/receipts/{r.id}").json()
        self.assertTrue(d["can_restore"])
        res = self.act(self.owner, r, "restore", {"account": "communication", "payment_method": "owner_personal", "date": self.yesterday.isoformat(), "amount": "5500",
                                                  "vendor": "NTT西日本", "version": d["version"]})
        self.assertEqual(res.status_code, 200, res.content)
        d = res.json()
        self.assertEqual((d["status"], d["auto_approved"], d["reject_reason"], d["can_restore"]), ("approved", False, "", False))
        r.refresh_from_db()
        self.assertEqual((r.expense.paid_from, r.expense.amount, r.expense.account.key, r.expense.date), ("owner_personal", Decimal("5500"), "communication", self.yesterday))
        self.assertEqual(r.reviewed_by, self.fx.users["owner"])
        jr = Journal.objects.get(source_type="expense", source_id=str(r.expense_id), is_void=False)
        self.assertEqual({(ln.side, ln.account.key, ln.amount) for ln in JournalLine.objects.filter(journal=jr)},
                         {("debit", "communication", Decimal("5500")), ("credit", "owner_in", Decimal("5500"))})
        self.assertFalse(CashMovement.objects.filter(is_voided=False).exists())
        self.assertEqual([a for a in self.actions(r) if a in ("reject", "restore", "approve")], ["reject", "restore", "approve"])
        self.assertTrue(AuditLog.objects.filter(action="expenses.receipt.restore", target_id=str(r.id)).exists())

    def test_not_a_receipt_by_ai_is_booked_after_owner_enters_values(self):
        """AI が領収書ではないと見た・金額を読めなかったものも、オーナーが金額・日付を入れれば AI の科目で帳簿に入る。"""
        r = self.rejected(is_receipt=False, total_amount=None, date=None, vendor="", tax_breakdown=[])
        self.assertIsNone(r.total_amount)
        res = self.act(self.owner, r, "restore", {"receipt_date": self.yesterday.isoformat(), "total_amount": "2160", "vendor": "お茶屋さん", "payment_method": "owner_personal"})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["status"], "approved", res.content)
        r.refresh_from_db()
        self.assertEqual((r.expense.amount, r.expense.counterparty, r.expense.account.key), (Decimal("2160"), "お茶屋さん", "purchases"))

    def test_unread_receipt_is_read_again_and_keeps_entered_values(self):
        r = self.rejected(read=False, total_amount="9999", vendor="AI の店名", tax_breakdown=[{"rate": "8", "taxable_incl": "9999", "tax": None}])
        self.assertEqual(r.ocr_status, "skipped")
        res = self.act(self.owner, r, "restore", {"receipt_date": self.yesterday.isoformat(), "total_amount": "2160", "vendor": "お茶屋さん"})
        self.assertEqual(res.json()["status"], "ocr_running", res.content)
        jobs.run_pending()
        r.refresh_from_db()
        self.assertEqual((r.status, r.approved_amount, r.approved_vendor, r.account.key), ("approved", Decimal("2160"), "お茶屋さん", "purchases"))
        # 税率は 1 つだけなので、税率はそのまま・額は入れた金額に合わせる
        self.assertEqual([(x["rate"], x["taxable_incl"]) for x in r.approved_tax_breakdown], [("8", "2160")])
        jr = Journal.objects.get(source_type="expense", source_id=str(r.expense_id), is_void=False)
        self.assertEqual([(ln.tax_category, ln.amount) for ln in JournalLine.objects.filter(journal=jr, side="debit")], [("purchase_8", Decimal("2160"))])

    def test_without_ai_it_waits_for_approval(self):
        r = self.rejected(read=False)
        self.ai(False)
        res = self.act(self.owner, r, "restore", {"receipt_date": self.yesterday.isoformat(), "total_amount": "2160"})
        self.assertEqual((res.status_code, res.json()["status"]), (200, "pending"), res.content)

    def test_voided_after_booking_comes_back_with_the_same_account(self):
        r = self.booked_then_voided()
        res = self.act(self.owner, r, "restore", {})
        self.assertEqual(res.json()["status"], "approved", res.content)
        # 訂正で人が決めた科目は、取り消してから登録し直してもそのまま（金額だけ直す）
        v = res.json()["version"]
        res = self.act(self.owner, r, "correct", {"account": "supplies", "amount": "3240", "reason": "科目違い", "version": v})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(self.act(self.owner, r, "void", {"reason": "間違い"}).status_code, 200)
        res = self.act(self.owner, r, "restore", {"total_amount": "4320"})
        self.assertEqual(res.json()["status"], "approved", res.content)
        r.refresh_from_db()
        self.assertEqual((r.account.key, r.approved_amount, r.approved_tax_breakdown[0]["taxable_incl"]), ("supplies", Decimal("4320"), "4320"))
        self.assertEqual(Expense.objects.filter(evidence=r.evidence, is_voided=False).count(), 1)
        self.assertEqual(Journal.objects.filter(source_type="expense", is_void=False).count(), 1)

    def test_store_cash_is_taken_from_the_open_register(self):
        day = get_or_open_business_day(self.fx.store, self.fx.users["manager"])
        r = self.rejected(method="store_cash", date=self.today.isoformat())
        self.assertFalse(CashMovement.objects.filter(is_voided=False).exists())
        res = self.act(self.owner, r, "restore", {"account": "purchases", "payment_method": "store_cash", "receipt_date": self.today.isoformat(), "total_amount": "3240"})
        self.assertEqual(res.status_code, 200, res.content)
        mv = CashMovement.objects.get(is_voided=False)
        self.assertEqual((mv.business_day, mv.amount, mv.kind), (day, Decimal("3240"), "expense"))

    def test_closed_register_day_can_be_booked_as_cash_outside_the_register(self):
        r = self.rejected(method="store_cash")
        body = {"account": "purchases", "payment_method": "store_cash", "date": self.yesterday.isoformat(), "amount": "3240"}
        res = self.act(self.owner, r, "restore", body)
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "business_day_missing"))
        r.refresh_from_db()
        self.assertEqual(r.status, "rejected")
        res = self.act(self.owner, r, "restore", {**body, "closed_day_mode": "office_cash"})
        self.assertEqual(res.status_code, 200, res.content)
        r.refresh_from_db()
        self.assertEqual(r.expense.paid_from, "office_cash")

    # --- 断るとき・確認待ちに残すとき ---
    def test_failed_restore_changes_nothing(self):
        r = self.rejected(total_amount=None, date=None, tax_breakdown=[])
        n = ExpenseReceiptEvent.objects.filter(receipt=r).count()
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        for body in ({"receipt_date": self.yesterday.isoformat()}, {"total_amount": "100"}, {"total_amount": "0", "receipt_date": self.yesterday.isoformat()},
                     {"total_amount": "100", "receipt_date": tomorrow}, {"total_amount": "100", "receipt_date": self.yesterday.isoformat(), "payment_method": "x"}):
            res = self.act(self.owner, r, "restore", body)
            self.assertEqual(res.status_code, 400, (body, res.content))
        res = self.act(self.owner, r, "restore", {"total_amount": "100", "receipt_date": self.yesterday.isoformat(), "version": 999})
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "version_conflict"))
        r.refresh_from_db()
        self.assertEqual((r.status, r.reject_reason, r.total_amount), ("rejected", "領収書ではない", None))
        self.assertEqual(ExpenseReceiptEvent.objects.filter(receipt=r).count(), n)

    def test_same_receipt_already_booked_is_not_booked_twice(self):
        r = self.rejected()
        other = self.shoot()  # 撮り直して登録済み（同じ日・同じ金額・同じ店）
        self.assertEqual(self.act(self.staff, other, "submit").json()["status"], "approved")
        d = self.owner.get(f"/api/expenses/receipts/{r.id}").json()
        self.assertEqual([c["receipt_id"] for c in d["duplicate_candidates"]], [other.id])
        res = self.act(self.owner, r, "restore", {"account": "purchases"})
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "duplicate_suspected"))
        self.assertEqual(ExpenseReceipt.objects.get(id=r.id).status, "rejected")
        # 科目を決めずに登録し直したときは、確認待ちに残って理由が出る
        res = self.act(self.owner, r, "restore", {})
        self.assertEqual(res.json()["status"], "pending")
        self.assertIn("同じ領収書", res.json()["auto_note"])
        self.assertEqual(Expense.objects.filter(is_voided=False).count(), 1)

    def test_only_closed_receipts_can_be_restored_or_deleted(self):
        r = self.shoot()
        for action in ("restore", "delete"):
            self.assertEqual(self.act(self.owner, r, action).status_code, 409)  # 下書き
        self.assertEqual(self.act(self.staff, r, "submit").json()["status"], "approved")
        for action in ("restore", "delete"):
            res = self.act(self.owner, r, action)
            self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "invalid_status"))
        self.assertTrue(Expense.objects.filter(is_voided=False).exists())

    def test_double_tap_books_once(self):
        r = self.rejected()
        k = key()
        a, b = self.act(self.owner, r, "restore", {}, **k), self.act(self.owner, r, "restore", {}, **k)
        self.assertEqual((a.status_code, b.status_code, b.json()["status"]), (200, 200, "approved"))
        self.assertEqual(Expense.objects.count(), 1)

    # --- スタッフ・店長 ---
    def test_staff_restoring_a_rejected_receipt_waits_for_approval(self):
        r = self.rejected()
        res = self.act(self.staff, r, "restore", {"total_amount": "2160", "receipt_date": self.yesterday.isoformat()})
        self.assertEqual((res.status_code, res.json()["status"], res.json()["total_amount"]), (200, "pending", "2160.00"), res.content)
        self.assertNotIn("account", res.json())
        self.assertFalse(Expense.objects.exists())
        # 科目を送っての登録（承認と同じ）はできない
        r2 = self.rejected()
        self.assertEqual(self.act(self.staff, r2, "restore", {"account": "purchases"}).status_code, 403)

    def test_staff_can_bring_back_what_they_voided_but_ai_doubts_still_hold_it(self):
        r = self.shoot()
        self.assertEqual(self.act(self.staff, r, "void").status_code, 200)
        self.assertEqual(self.act(self.staff, r, "restore", {}).json()["status"], "approved")
        r2 = self.shoot(is_receipt=False, total_amount="777")
        self.assertEqual(self.act(self.staff, r2, "void").status_code, 200)
        self.assertEqual(self.act(self.staff, r2, "restore", {}).json()["status"], "pending")

    def test_manager_over_the_limit_waits_for_approval(self):
        st = self.fx.store.settings
        st.manager_can_approve_expenses, st.manager_approve_limit = True, Decimal("3000")
        st.save()
        r = self.rejected()
        self.assertEqual(self.act(self.manager, r, "restore", {"account": "purchases", "amount": "3240"}).status_code, 403)
        self.assertEqual(self.act(self.manager, r, "delete").status_code, 403)
        # 上限の判定に使う金額と、帳簿に入れる金額を別々に送っても、上限を超えては入らない
        res = self.act(self.manager, r, "restore", {"account": "purchases", "total_amount": "100", "amount": "50000"})
        self.assertEqual((res.status_code, res.json()["approved_amount"]), (200, "100.00"), res.content)
        r = self.rejected()
        self.assertEqual(self.act(self.manager, r, "restore", {}).json()["status"], "pending")

    def test_other_store_and_other_company_are_refused(self):
        r = self.rejected()
        store2 = make_store("s2", company=self.fx.company).store
        other = standard_fixture("z1", company_code="z")
        for client in (client_for(other.users["owner"], other.store), client_for(other.users["staff"], other.store)):
            for action in ("restore", "delete"):
                self.assertEqual(self.act(client, r, action, {"total_amount": "1", "receipt_date": self.yesterday.isoformat()}).status_code, 404)
        # 別の店舗として承認しようとしても、事業者の店舗でなければ断る
        res = self.act(self.owner, r, "restore", {"account": "purchases", "store": other.store.id})
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(self.act(client_for(self.fx.users["owner"], store2), r, "restore", {"account": "purchases", "store": other.store.id}).status_code, 400)
        r.refresh_from_db()
        self.assertEqual(r.status, "rejected")

    # --- 削除 ---
    def test_delete_removes_receipt_and_photo_when_never_booked(self):
        r, keep = self.rejected(), self.rejected(total_amount="999", tax_breakdown=[])
        storage, name = r.evidence.file.storage, r.evidence.file.name
        self.assertTrue(storage.exists(name))
        self.assertEqual(self.act(self.staff, r, "delete").status_code, 403)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.act(self.owner, r, "delete")
        self.assertEqual((res.status_code, res.json()), (200, {"id": r.id, "deleted": True, "photo_deleted": True}))
        self.assertFalse(ExpenseReceipt.objects.filter(id=r.id).exists())
        self.assertFalse(Evidence.objects.filter(id=r.evidence_id).exists())
        self.assertFalse(storage.exists(name))
        self.assertTrue(storage.exists(keep.evidence.file.name))
        self.assertEqual([x["id"] for x in self.owner.get("/api/expenses/receipts?status=rejected,voided").json()["items"]], [keep.id])
        log = AuditLog.objects.get(action="expenses.receipt.delete")
        self.assertEqual((log.target_id, log.changes["amount"], log.changes["vendor"]), (str(r.id), "3240.00", "お茶の山田園"))
        self.assertEqual(self.owner.get(f"/api/expenses/receipts/{r.id}").status_code, 404)

    def test_delete_keeps_photo_and_void_record_when_once_booked(self):
        r = self.shoot()
        self.assertEqual(self.act(self.staff, r, "submit").json()["status"], "approved")
        self.assertEqual(self.owner.get("/api/accounting/freee.csv?scope=receipts&only_new=1").status_code, 200)
        self.assertEqual(self.act(self.owner, r, "void", {"reason": "間違い"}).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.act(self.owner, r, "delete")
        self.assertEqual(res.json(), {"id": r.id, "deleted": True, "photo_deleted": False})
        self.assertEqual(self.owner.get("/api/expenses/receipts?status=rejected,voided").json()["items"], [])
        self.assertEqual(self.owner.get("/api/expenses/receipts/pending-count").json()["voided"], 0)
        for path in ("", "/file", "/events"):
            self.assertEqual(self.owner.get(f"/api/expenses/receipts/{r.id}{path}").status_code, 404)
        self.assertEqual(self.act(self.owner, r, "restore").status_code, 404)
        r.refresh_from_db()
        ev = r.evidence
        self.assertTrue(ev.is_deleted and ev.file.storage.exists(ev.file.name))
        self.assertEqual((r.deleted_by, self.actions(r)[-1]), (self.fx.users["owner"], "delete"))
        # freee に出した後に取り消した仕訳のお知らせは残る
        st = self.owner.get("/api/accounting/freee/csv-status?scope=receipts").json()
        self.assertEqual(len(st["voided"]), 1)
