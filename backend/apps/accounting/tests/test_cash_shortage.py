"""レジ締めで現金が足りなかった分: 原因不明は事業主貸（個人事業主）、お釣りの渡し間違いなどは雑損失、法人は雑損失のまま。"""
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.accounting import journals, ledgers
from apps.accounting.models import Journal
from apps.cash.models import BusinessDay, ClosingRevision
from apps.cash.services import infer_difference_kind
from apps.core.testing import client_for, make_store, standard_fixture

from .helpers import key, make_taxpayer, prev_month_first
from .test_books import checkout_cash


class CashShortageTests(TestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.owner = client_for(self.fx.users["owner"], self.fx.store)
        self.manager = client_for(self.fx.users["manager"], self.fx.store)
        self.d = prev_month_first()
        self.today = timezone.localdate()

    def taxpayer(self, entity_type="sole_proprietor"):
        return make_taxpayer(self.fx, name="個人 夜子" if entity_type == "sole_proprietor" else "株式会社テスト", entity_type=entity_type)

    def close(self, short=500, **body):
        """会計を 1 件してから、理論現金より short 円少なく数えて締める（short が負なら多い）。"""
        checkout_cash(self.manager, self.fx)
        s = self.manager.get("/api/cash/current").json()["day"]["summary"]
        counted = Decimal(s["theoretical_cash"]) - short
        return self.manager.post("/api/cash/close", {"counted_cash": str(counted), "next_day_float": "0", **body}, format="json", **key())

    def daily_lines(self, tp):
        r = self.owner.post("/api/accounting/journals/build", {"from": str(self.d), "to": str(self.today)}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        j = Journal.objects.get(taxpayer=tp, source_type="daily", is_void=False)
        return j.lines

    def shortage_line(self, lines):
        found = [ln for ln in lines if ln["side"] == "debit" and ln["key"] in ("owner_out", "cash_shortage")]
        self.assertEqual(len(found), 1, lines)
        return found[0]

    def test_unknown_shortage_is_owner_drawing_and_not_an_expense(self):
        tp = self.taxpayer()
        r = self.close(difference_reason="原因不明", difference_kind="unknown")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["difference_kind"], "unknown")
        self.assertEqual(r.json()["shortage_accounts"], {"unknown": "事業主貸", "loss": "雑損失（現金不足）"})
        ln = self.shortage_line(self.daily_lines(tp))
        self.assertEqual((ln["key"], Decimal(ln["amount"])), ("owner_out", Decimal("500")))
        self.assertIn("事業主貸", ln["memo"])
        # 損益（確定申告の経費）には入らない
        pl = ledgers.pl_summary(tp, self.d, self.today)
        self.assertFalse(any(row["key"] in ("cash_shortage", "owner_out") for row in pl["expense"]), pl["expense"])

    def test_change_mistake_stays_misc_loss(self):
        tp = self.taxpayer()
        r = self.close(difference_reason="お釣りの渡し間違い", difference_kind="loss")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["difference_kind"], "loss")
        ln = self.shortage_line(self.daily_lines(tp))
        self.assertEqual((ln["key"], Decimal(ln["amount"])), ("cash_shortage", Decimal("500")))
        pl = ledgers.pl_summary(tp, self.d, self.today)
        self.assertTrue(any(row["key"] == "cash_shortage" and Decimal(row["amount"]) == Decimal("500") for row in pl["expense"]), pl["expense"])

    def test_kind_is_inferred_from_reason_when_not_sent(self):
        """扱いを送らない古い画面・API: 「原因不明」などの理由は unknown、ほかの理由は loss。"""
        self.taxpayer()
        r = self.close(difference_reason="原因不明")
        self.assertEqual(r.json()["difference_kind"], "unknown")
        for text, kind in [("わからない", "unknown"), ("不明", "unknown"), ("？", "unknown"), ("", "unknown"),
                           ("お釣りの渡し間違い", "loss"), ("千円札を落とした", "loss")]:
            self.assertEqual(infer_difference_kind(text), kind, text)

    def test_corporation_keeps_misc_loss_even_when_unknown(self):
        tp = self.taxpayer("corporation")
        r = self.close(difference_reason="原因不明", difference_kind="unknown")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["shortage_accounts"], {"unknown": "雑損失（現金不足）", "loss": "雑損失（現金不足）"})
        ln = self.shortage_line(self.daily_lines(tp))
        self.assertEqual(ln["key"], "cash_shortage")

    def test_overage_has_no_kind_and_stays_misc_income(self):
        tp = self.taxpayer()
        r = self.close(short=-300, difference_reason="原因不明", difference_kind="unknown")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["difference_kind"], "")
        lines = self.daily_lines(tp)
        self.assertTrue(any(ln["key"] == "cash_overage" and ln["side"] == "credit" and Decimal(ln["amount"]) == Decimal("300") for ln in lines))
        self.assertFalse(any(ln["key"] in ("owner_out", "cash_shortage") for ln in lines))

    def test_invalid_kind_is_rejected_and_day_stays_open(self):
        self.taxpayer()
        r = self.close(difference_reason="原因不明", difference_kind="owner")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(BusinessDay.objects.get(store=self.fx.store).status, "open")

    def test_revise_switches_kind_and_rebuild_follows(self):
        tp = self.taxpayer()
        day = self.close(difference_reason="原因不明", difference_kind="unknown").json()
        self.assertEqual(self.shortage_line(self.daily_lines(tp))["key"], "owner_out")
        # 締めの履歴の一覧にも扱いと科目名が出る（締め後の修正はここから開く）
        row = next(x for x in self.manager.get("/api/cash/days").json() if x["id"] == day["id"])
        self.assertEqual((row["difference_kind"], row["shortage_accounts"]["unknown"]), ("unknown", "事業主貸"))
        r = self.manager.post(f"/api/cash/days/{day['id']}/revise",
                              {"changes": {"difference_kind": "loss", "difference_reason": "お釣りの渡し間違い"}, "reason": "あとで分かった"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["difference_kind"], "loss")
        rev = ClosingRevision.objects.get(business_day_id=day["id"])
        self.assertEqual((rev.before["difference_kind"], rev.after["difference_kind"]), ("unknown", "loss"))
        self.assertEqual(self.shortage_line(self.daily_lines(tp))["key"], "cash_shortage")
        # 扱いを送らない修正（理由だけ）は今の扱いのまま
        r = self.manager.post(f"/api/cash/days/{day['id']}/revise", {"changes": {"difference_reason": "渡し間違い（2 回目の確認）"}, "reason": "メモ"}, format="json")
        self.assertEqual(r.json()["difference_kind"], "loss")
        # 数え直してぴったりになったら扱いは空
        counted = Decimal(day["counted_cash"]) + 500
        r = self.manager.post(f"/api/cash/days/{day['id']}/revise", {"changes": {"counted_cash": str(counted)}, "reason": "数え直し"}, format="json")
        self.assertEqual((Decimal(r.json()["difference"]), r.json()["difference_kind"]), (Decimal("0"), ""))
        # 不正な扱いは 400 で何も変えない
        r = self.manager.post(f"/api/cash/days/{day['id']}/revise", {"changes": {"difference_kind": "x"}, "reason": "x"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_other_store_day_cannot_be_revised(self):
        self.taxpayer()
        fx2 = make_store("s2", company=self.fx.company)
        day2 = BusinessDay.objects.get(store=fx2.store)
        day2.status, day2.counted_cash, day2.difference, day2.difference_kind = "closed", Decimal("0"), Decimal("-500"), "unknown"
        day2.save()
        r = self.manager.post(f"/api/cash/days/{day2.id}/revise", {"changes": {"difference_kind": "loss"}, "reason": "x"}, format="json")
        self.assertEqual(r.status_code, 404)
        day2.refresh_from_db()
        self.assertEqual(day2.difference_kind, "unknown")

    def test_shortage_key_helper(self):
        tp = self.taxpayer()
        self.assertEqual(journals.cash_shortage_key(tp, "unknown"), "owner_out")
        self.assertEqual(journals.cash_shortage_key(tp, ""), "owner_out")
        self.assertEqual(journals.cash_shortage_key(tp, "loss"), "cash_shortage")
        self.assertEqual(journals.cash_shortage_key(None, "unknown"), "cash_shortage")
