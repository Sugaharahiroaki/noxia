"""
店舗現金の領収書は、登録した時点でいま開いているレジから出金する（承認の前でもレジ締めの理論現金・手残りから引く）。

- 承認（人・AI の自動確定）では、その出金をそのまま使う（出金は 1 つのまま）
- 金額・支払方法・日付を直したら出金も合わせる。取消・却下では出金も取り消す
- AI 読取中に登録したものは、金額がわかったときに引く
- 古いレシート（開いている営業日の日付でない）・レジが開いていないときは引かない（承認のときに決める。これまでどおり）
- レジで先に同じ金額の出金を入れてあれば、それに結び付ける（二重に引かない）
"""
import hashlib
import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings

from apps.accounting.tests.helpers import key, make_taxpayer
from django.utils import timezone

from apps.cash.models import BusinessDay, CashMovement
from apps.cash.services import current_open_day, get_or_open_business_day
from apps.core import jobs
from apps.core.business_date import business_date_now
from apps.core.models import CompanySettings
from apps.core.testing import client_for, make_store, standard_fixture
from apps.expenses.models import ExpenseReceipt
from apps.expenses.ocr import providers

from .test_receipts import close_day, pattern_png, upload

MEDIA = tempfile.mkdtemp(prefix="noxia-test-registercash-")
D = Decimal


def tearDownModule():
    shutil.rmtree(MEDIA, ignore_errors=True)


@override_settings(MEDIA_ROOT=MEDIA, RECEIPT_AI_PROVIDER="mock")
class RegisterCashTests(TestCase):
    def setUp(self):
        providers.MOCK_OVERRIDES.clear()
        self.fx = standard_fixture()
        self.tp = make_taxpayer(self.fx, name="個人 夜子", entity_type="sole_proprietor", withholding=False)
        self.owner = client_for(self.fx.users["owner"], self.fx.store)
        self.manager = client_for(self.fx.users["manager"], self.fx.store)
        self.staff = client_for(self.fx.users["staff"], self.fx.store)
        self.today = business_date_now(self.fx.store)
        cs, _ = CompanySettings.objects.get_or_create(company=self.fx.company)
        cs.ai_enabled = True
        cs.ai_auto_confirm = False  # 人が承認する（承認の前でもレジから引くことを確かめる）
        cs.save()
        self.seed = 500

    def tearDown(self):
        providers.MOCK_OVERRIDES.clear()

    def shoot(self, *, method="store_cash", submit=True, run=True, **ai):
        self.seed += 1
        data = pattern_png(self.seed)
        result = {"date": self.today.isoformat(), "total_amount": "3240", "vendor": "酒のやまや", "summary": "お酒・氷",
                  "tax_breakdown": [{"rate": "8", "taxable_incl": "1080", "tax": "80"}, {"rate": "10", "taxable_incl": "2160", "tax": "196"}],
                  "suggested_accounts": [{"key": "purchases", "reason": "お酒の仕入"}]}
        result.update(ai)
        providers.MOCK_OVERRIDES[hashlib.sha256(data).hexdigest()[:16]] = result
        r = upload(self.staff, data, payment_method=method)
        self.assertEqual(r.status_code, 201, r.content)
        rid = r.json()["id"]
        if run:
            jobs.run_pending()
        if submit:
            r = self.staff.post(f"/api/expenses/receipts/{rid}/submit", {}, format="json", **key())
            self.assertEqual(r.status_code, 200, r.content)
            return r.json()
        return self.staff.get(f"/api/expenses/receipts/{rid}").json()

    def summary(self):
        return self.manager.get("/api/cash/current").json()["day"]["summary"]

    def live(self):
        return list(CashMovement.objects.filter(store=self.fx.store, kind="expense", is_voided=False).values_list("amount", flat=True))

    def patch(self, rid, **fields):
        v = self.staff.get(f"/api/expenses/receipts/{rid}").json()["version"]
        r = self.staff.patch(f"/api/expenses/receipts/{rid}", {**fields, "version": v}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    # --- 登録した時点で引く -----------------------------------------------------------------
    def test_registered_store_cash_is_taken_from_register_before_approval(self):
        before = self.summary()
        d = self.shoot()
        self.assertEqual(d["status"], "pending")                                  # まだ承認されていない
        self.assertEqual(self.live(), [D(3240)])
        mv = CashMovement.objects.get(kind="expense")
        self.assertEqual((mv.business_day, mv.performed_by), (current_open_day(self.fx.store), self.fx.users["staff"]))
        self.assertIn("酒のやまや", mv.reason)
        self.assertEqual(d["register_cash"], {"amount": "3240.00", "business_date": mv.business_day.date.isoformat(), "day_open": True, "reserved": True})
        s = self.summary()
        self.assertEqual(D(s["cash_out_expense"]), D(3240))
        self.assertEqual(D(s["theoretical_cash"]), D(before["theoretical_cash"]) - D(3240))   # レジ締めの理論現金から引く
        self.assertEqual(D(s["net_estimate"]), D(before["net_estimate"]) - D(3240))           # 手残り（売上 − …）からも引く
        # 締めるとき、そのまま数えれば過不足なし
        closed = close_day(self.manager)
        self.assertEqual((closed["status"], D(closed["summary"]["cash_out_expense"])), ("closed", D(3240)))
        self.assertTrue(any(m["kind"] == "expense" and D(m["amount"]) == D(3240) for m in closed["movements"]))   # 締めの出金の一覧にも出る

    def test_approval_uses_the_same_payout(self):
        d = self.shoot()
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/approve", {"account": "purchases", "version": full["version"]}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.live(), [D(3240)])                                   # 出金は 1 つのまま
        rec = ExpenseReceipt.objects.get(id=d["id"])
        self.assertTrue(rec.own_journal)
        self.assertEqual(rec.cash_movement.account.key, "purchases")

    def test_approval_with_corrected_amount_updates_the_payout(self):
        d = self.shoot()
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/approve",
                            {"account": "purchases", "version": full["version"], "amount": "3000", "tax_breakdown": []}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.live(), [D(3000)])

    def test_auto_confirm_uses_the_payout_made_at_registration(self):
        cs = CompanySettings.objects.get(company=self.fx.company)
        cs.ai_auto_confirm = True
        cs.save()
        d = self.shoot()
        self.assertEqual(d["status"], "approved")
        self.assertEqual(self.live(), [D(3240)])
        self.assertTrue(ExpenseReceipt.objects.get(id=d["id"]).own_journal)

    def test_submitted_while_ai_is_reading_is_taken_when_amount_is_known(self):
        d = self.shoot(run=False)
        self.assertEqual(d["status"], "ocr_running")
        self.assertEqual(self.live(), [])                                          # 金額がまだわからない
        jobs.run_pending()
        self.assertEqual(self.live(), [D(3240)])
        self.assertEqual(ExpenseReceipt.objects.get(id=d["id"]).status, "pending")

    # --- 直す・取り消す ---------------------------------------------------------------------
    def test_edits_follow_on_the_payout(self):
        d = self.shoot()
        self.patch(d["id"], total_amount="3000")
        self.assertEqual(self.live(), [D(3000)])
        self.patch(d["id"], payment_method="owner_personal")                        # 店舗現金でなくなった
        self.assertEqual(self.live(), [])
        self.assertEqual(D(self.summary()["cash_out_expense"]), D(0))
        self.patch(d["id"], payment_method="store_cash")                            # 戻した
        self.assertEqual(self.live(), [D(3000)])
        self.patch(d["id"], receipt_date=(self.today - timedelta(days=5)).isoformat())   # 古いレシートだった
        self.assertEqual(self.live(), [])

    def test_void_and_reject_give_the_cash_back(self):
        d = self.shoot()
        r = self.staff.post(f"/api/expenses/receipts/{d['id']}/void", {"reason": "撮り直す"}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.live(), [])
        self.assertEqual(CashMovement.objects.get(kind="expense").void_reason, "領収書の取消: 撮り直す")
        d = self.shoot()
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/reject", {"reason": "私物", "version": full["version"]}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.live(), [])

    def test_return_keeps_the_payout(self):
        d = self.shoot()
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/return", {"reason": "写真がぼけている", "version": full["version"]}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.live(), [D(3240)])                                   # お金はレジから出ている

    # --- 引かないとき・二重に引かないとき ----------------------------------------------------
    def test_other_payment_methods_and_old_receipts_are_not_taken(self):
        self.shoot(method="bank")
        self.shoot(method="owner_personal")
        self.shoot(date=(self.today - timedelta(days=10)).isoformat(), total_amount="777", tax_breakdown=[])
        self.shoot(submit=False)                                                    # 下書き（登録していない）
        self.assertEqual(self.live(), [])

    def test_closed_register_is_not_touched(self):
        close_day(self.manager)
        self.shoot()
        self.assertFalse(CashMovement.objects.filter(kind="expense").exists())

    # --- 開店前の買い物: 開店したときに引く ---------------------------------------------------------
    def reopen_fresh(self, *, last_closed=None):
        """レジが開いていない状態にする（last_closed を渡すと、その日が前の締め済み営業日）。"""
        BusinessDay.objects.filter(store=self.fx.store).delete()
        if last_closed:
            BusinessDay.objects.create(store=self.fx.store, date=last_closed, status="closed", opened_at=timezone.now(), opening_float=0)

    def test_bought_before_opening_is_taken_when_the_register_opens(self):
        self.reopen_fresh(last_closed=self.today - timedelta(days=2))
        d = self.shoot()                                                             # 今日の開店前
        h = self.shoot(date=(self.today - timedelta(days=1)).isoformat(), total_amount="500", tax_breakdown=[])   # 休みだった昨日
        old = self.shoot(date=(self.today - timedelta(days=2)).isoformat(), total_amount="900", tax_breakdown=[])  # 前の営業日（締め済み）
        self.assertEqual((d["status"], d["register_cash"], d["register_wait"], old["register_wait"]), ("pending", None, True, False))
        self.assertEqual(self.live(), [])
        day = get_or_open_business_day(self.fx.store, self.fx.users["manager"])
        self.assertEqual(sorted(self.live()), [D(500), D(3240)])
        rec = ExpenseReceipt.objects.get(id=d["id"])
        self.assertEqual((rec.status, rec.cash_movement.business_day, rec.cash_reserved, rec.cash_movement.performed_by), ("pending", day, True, self.fx.users["staff"]))
        self.assertEqual(D(self.summary()["cash_out_expense"]), D(3740))
        self.assertFalse(self.staff.get(f"/api/expenses/receipts/{h['id']}").json()["register_wait"])
        get_or_open_business_day(self.fx.store, self.fx.users["manager"])            # 開いているレジをもう一度開いても増えない
        self.assertEqual(len(self.live()), 2)

    def test_bought_before_opening_goes_to_books_on_open_with_auto_confirm(self):
        cs = CompanySettings.objects.get(company=self.fx.company)
        cs.ai_auto_confirm = True
        cs.save()
        self.reopen_fresh()
        d = self.shoot()
        self.assertEqual(d["status"], "pending")
        self.assertIn("開店したとき", self.owner.get(f"/api/expenses/receipts/{d['id']}").json()["auto_note"])
        undecided = self.shoot(total_amount="800", tax_breakdown=[], suggested_accounts=[])
        get_or_open_business_day(self.fx.store, self.fx.users["manager"])
        rec = ExpenseReceipt.objects.get(id=d["id"])
        self.assertEqual((rec.status, rec.auto_approved, rec.own_journal, rec.cash_movement.amount), ("approved", True, True, D(3240)))
        # 科目が決まらないものも、開店したレジから引いて消耗品費で帳簿に入れる
        rec = ExpenseReceipt.objects.get(id=undecided["id"])
        self.assertEqual((rec.status, rec.cash_movement.amount, rec.account.key), ("approved", D(800), "supplies"))

    def test_opening_another_store_does_not_take_this_stores_receipts(self):
        self.reopen_fresh()
        self.shoot()
        fx2 = make_store("s2", company=self.fx.company, open_register=False)
        get_or_open_business_day(fx2.store, self.fx.users["owner"])
        self.assertFalse(CashMovement.objects.filter(kind="expense").exists())

    def test_links_to_payout_entered_first_and_void_leaves_it(self):
        mv_id = self.manager.post("/api/cash/movements", {"kind": "expense", "amount": "3240", "reason": "酒屋"}, format="json", **key()).json()["id"]
        d = self.shoot()
        self.assertEqual(self.live(), [D(3240)])                                   # 新しく引かない
        self.assertEqual(ExpenseReceipt.objects.get(id=d["id"]).cash_movement_id, mv_id)
        self.assertFalse(d["register_cash"]["reserved"])
        self.staff.post(f"/api/expenses/receipts/{d['id']}/void", {"reason": "撮り直す"}, format="json", **key())
        self.assertEqual(self.live(), [D(3240)])                                   # レジで入れた出金は残す（結び付きだけ外す）
        self.assertIsNone(ExpenseReceipt.objects.get(id=d["id"]).cash_movement_id)

    def test_business_day_of_another_store_is_rejected_and_payout_stays(self):
        d = self.shoot()
        fx2 = make_store("s2", company=self.fx.company)

        other_day = get_or_open_business_day(fx2.store, self.fx.users["owner"])
        full = self.owner.get(f"/api/expenses/receipts/{d['id']}").json()
        r = self.owner.post(f"/api/expenses/receipts/{d['id']}/approve", {"account": "purchases", "version": full["version"], "business_day_id": other_day.id},
                            format="json", **key())
        self.assertEqual(r.status_code, 400, r.content)
        self.assertFalse(CashMovement.objects.filter(business_day=other_day).exists())
        self.assertEqual(self.live(), [D(3240)])
        self.assertEqual(ExpenseReceipt.objects.get(id=d["id"]).status, "pending")


@override_settings(MEDIA_ROOT=MEDIA, RECEIPT_AI_PROVIDER="mock", RECEIPT_AI_ALLOW_MOCK=False)
class NoMockInProductionTests(TestCase):
    """本番（RECEIPT_AI_ALLOW_MOCK が無効）では模擬の読取を使わない: 会社の AI 読取がオンでも手入力になり、作り物の金額で帳簿・レジ出金を作らない。"""

    def setUp(self):
        providers.MOCK_OVERRIDES.clear()
        self.fx = standard_fixture()
        make_taxpayer(self.fx, name="個人 夜子", entity_type="sole_proprietor", withholding=False)
        self.staff = client_for(self.fx.users["staff"], self.fx.store)
        self.owner = client_for(self.fx.users["owner"], self.fx.store)
        cs, _ = CompanySettings.objects.get_or_create(company=self.fx.company)
        cs.ai_enabled = True
        cs.ai_provider = "mock"
        cs.save()

    def test_mock_is_not_used(self):
        self.assertFalse(self.owner.get("/api/expenses/settings/ai").json()["available"])
        self.assertIsNone(providers.get_provider(self.fx.company))
        r = upload(self.staff, pattern_png(777))
        self.assertEqual(r.status_code, 201, r.content)
        jobs.run_pending()
        d = self.staff.get(f"/api/expenses/receipts/{r.json()['id']}").json()
        self.assertEqual((d["ocr"]["status"], d["total_amount"]), ("skipped", None))
        self.assertIn("AI の接続設定がありません", d["ocr"]["error"])
        self.assertFalse(CashMovement.objects.filter(kind="expense").exists())
