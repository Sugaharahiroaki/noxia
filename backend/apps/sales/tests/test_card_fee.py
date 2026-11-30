"""
カード払いの手数料（店舗設定 card_fee_rate）。
TAX・サービス料込みの請求額のうち、カードで払う分に料率をかけて上乗せする。現金＋カードはカードで払う分だけ。
会計ごとに外せる（card_fee_waived）。バック・キャスト売上は手数料で変わらない。料率が 0 の店はこれまでどおり。
"""
from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase
from rest_framework.test import APITestCase

from apps.core.testing import client_for, standard_fixture
from apps.sales.models import Checkout
from apps.sales.pricing import LineInput, compute_totals, has_method_rates
from apps.staff.backs import subtotal_back_base
from apps.terminals.models import CardTerminal, TerminalConfig, TerminalPayment

D = Decimal


def key():
    return {"HTTP_IDEMPOTENCY_KEY": str(uuid.uuid4())}


def fake_st(**kw):
    base = dict(
        price_basis="per_person", prices_include_tax=True, default_tax_rate=D("10"), service_charge_enabled=True,
        service_charge_rate=D("20"), service_charge_target="all", service_charge_order="before_tax", service_charge_after_discount=True,
        tax_rounding="floor", service_charge_rounding="floor", total_rounding_unit=1, total_rounding_mode="floor",
        tax_rounding_unit=1, service_charge_rounding_unit=1,
        service_charge_rate_cash=None, service_charge_rate_card=None, service_charge_rate_receivable=None,
        card_fee_rate=D("10"),
    )
    base.update(kw)
    return SimpleNamespace(**base)


SET = [LineInput(None, "course_set", D("10000"), D("10"), True)]


class CardFeeCalcTests(SimpleTestCase):
    def test_fee_is_on_the_total_including_tax_and_service_charge(self):
        st = fake_st()
        t = compute_totals(SET, st, "card")
        # 10,000 → サービス料 20% で 12,000 → カード 10% で 13,200
        self.assertEqual((t.amount_before_card_fee, t.card_fee, t.total, t.card_amount), (D("12000"), D("1200"), D("13200"), D("13200")))
        self.assertEqual((t.card_fee_rate, t.card_fee_waived, t.card_fee_base), (D("10"), False, D("12000")))
        # 手数料は標準税率の税込金額: 13,200 × 10/110 = 1,200
        self.assertEqual(t.tax_total, D("1200"))
        self.assertEqual(t.total_excl_tax, D("12000"))
        self.assertEqual(t.tax_breakdown, [{"rate": "10.00", "taxable_excl": "12000", "tax": "1200", "total_incl": "13200"}])
        self.assertEqual(t.total_before_rounding + t.rounding_adjustment + t.card_fee, t.total)
        self.assertEqual(t.settings_snapshot["card_fee_rate"], "10")
        self.assertIs(t.settings_snapshot["card_fee_waived"], False)

    def test_no_fee_for_other_methods_or_before_choosing(self):
        st = fake_st()
        for method in (None, "cash", "receivable"):
            t = compute_totals(SET, st, method)
            self.assertEqual((t.total, t.card_fee, t.card_fee_rate), (D("12000"), D("0"), D("0")), method)
            self.assertNotIn("card_fee_waived", t.settings_snapshot)

    def test_waived(self):
        t = compute_totals(SET, fake_st(), "card", card_fee_waived=True)
        self.assertEqual((t.total, t.card_fee, t.card_amount), (D("12000"), D("0"), D("12000")))
        self.assertEqual((t.card_fee_rate, t.card_fee_waived), (D("10"), True))
        self.assertIs(t.settings_snapshot["card_fee_waived"], True)

    def test_only_the_card_part_of_a_mixed_payment(self):
        # 12,000 のうち 9,000 は現金、3,000 をカード → 手数料 300、カードで 3,300、請求 12,300
        t = compute_totals(SET, fake_st(), "card", card_base=D("3000"))
        self.assertEqual((t.card_fee_base, t.card_fee, t.card_amount, t.total), (D("3000"), D("300"), D("3300"), D("12300")))
        # 請求額より多いカードの分は請求額まで、負は 0
        self.assertEqual(compute_totals(SET, fake_st(), "card", card_base=D("50000")).card_fee, D("1200"))
        self.assertEqual(compute_totals(SET, fake_st(), "card", card_base=D("-5")).card_fee, D("0"))

    def test_fee_rounds_down_to_yen(self):
        lines = [LineInput(None, "product", D("12345"), D("10"), True)]
        t = compute_totals(lines, fake_st(service_charge_enabled=False), "card")
        self.assertEqual((t.card_fee, t.total), (D("1234"), D("13579")))

    def test_fee_is_added_after_total_rounding(self):
        lines = [LineInput(None, "product", D("10050"), D("10"), True)]
        t = compute_totals(lines, fake_st(service_charge_enabled=False, total_rounding_unit=100), "card")
        self.assertEqual((t.amount_before_card_fee, t.rounding_adjustment, t.card_fee, t.total), (D("10000"), D("-50"), D("1000"), D("11000")))

    def test_tax_exclusive_store(self):
        # 外税: 10,000 + サービス料 2,000 + 消費税 1,200 = 13,200 → 手数料 1,320（税込として 120 の税を含む）
        st = fake_st(prices_include_tax=False)
        lines = [LineInput(None, "course_set", D("10000"), D("10"), False)]
        t = compute_totals(lines, st, "card")
        self.assertEqual((t.amount_before_card_fee, t.card_fee, t.total, t.tax_total), (D("13200"), D("1320"), D("14520"), D("1320")))

    def test_reduced_rate_only_bill_gets_a_standard_rate_row(self):
        lines = [LineInput(None, "product", D("1080"), D("8"), True)]
        t = compute_totals(lines, fake_st(service_charge_enabled=False), "card")
        self.assertEqual([r["rate"] for r in t.tax_breakdown], ["10.00", "8.00"])
        self.assertEqual((t.card_fee, t.total), (D("108"), D("1188")))

    def test_zero_rate_store_is_unchanged(self):
        st = fake_st(card_fee_rate=D("0"))
        t = compute_totals(SET, st, "card")
        self.assertEqual((t.total, t.card_fee, t.card_fee_rate, t.card_amount), (D("12000"), D("0"), D("0"), D("12000")))
        self.assertNotIn("card_fee_waived", t.settings_snapshot)

    def test_has_method_rates(self):
        self.assertTrue(has_method_rates(fake_st()))
        self.assertTrue(has_method_rates(fake_st(service_charge_enabled=False)))
        self.assertFalse(has_method_rates(fake_st(card_fee_rate=D("0"))))

    def test_back_on_bill_total_excludes_the_fee(self):
        rule = SimpleNamespace(subtotal_basis="total", include_discount=True)
        co = SimpleNamespace(total=D("8580"), card_fee=D("780"), subtotal=D("6500"), discount_total=D("0"), breakdown={})
        self.assertEqual(subtotal_back_base(co, rule), D("7800"))


class CardFeeApiTests(APITestCase):
    """セット 2,500円 × 2名 ＋ キャストドリンク 1,500円 = 6,500円（税込）。サービス料 20% → 7,800円、カードなら 10% 上乗せで 8,580円。"""

    def setUp(self):
        self.fx = standard_fixture(service_charge_enabled=True, service_charge_rate=D("20"), card_fee_rate=D("10"))
        self.store = self.fx.store
        self.c = client_for(self.fx.users["manager"], self.store)
        self.cast = self.fx.employees["cast1"]

    def open_visit(self, table=0):
        r = self.c.post("/api/visits", {"table_id": self.fx.tables[table].id, "entries": [{"guest_count": 2, "course_id": self.fx.hourly.id}]}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        vid = r.json()["id"]
        r = self.c.post(f"/api/visits/{vid}/lines", {"kind": "product", "product_id": self.fx.products["cast_drink"].id, "quantity": 1,
                                                     "back_targets": [{"employee_id": self.cast.id, "share_value": 100}]}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        return vid

    def checkout(self, vid, body, expect=201):
        r = self.c.post(f"/api/visits/{vid}/checkouts", body, format="json", **key())
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()

    def quote(self, vid, **body):
        r = self.c.post(f"/api/visits/{vid}/quote", body, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_quote(self):
        vid = self.open_visit()
        q = self.c.get(f"/api/visits/{vid}").json()["quote"]
        self.assertEqual(D(q["total"]), D("7800"))  # 支払方法が決まる前は手数料なし
        self.assertEqual({m: D(v["total"]) for m, v in q["by_method"].items()}, {"cash": D("7800"), "card": D("8580"), "receivable": D("7800")})
        self.assertEqual((D(q["by_method"]["card"]["card_fee"]), D(q["by_method"]["card"]["card_fee_rate"])), (D("780"), D("10")))
        q = self.quote(vid, method="card")
        self.assertEqual((D(q["total"]), D(q["card_fee"]), D(q["card_amount"]), D(q["amount_before_card_fee"])), (D("8580"), D("780"), D("8580"), D("7800")))
        self.assertIs(q["card_fee_waived"], False)
        q = self.quote(vid, method="card", card_fee_waived=True)
        self.assertEqual((D(q["total"]), D(q["card_fee"]), q["card_fee_waived"]), (D("7800"), D("0"), True))
        self.assertEqual(D(q["by_method"]["card"]["total"]), D("7800"))
        # 現金＋カード: カードで払う分（手数料の前）3,000 → 手数料 300
        q = self.quote(vid, method="card", card_base="3000")
        self.assertEqual((D(q["total"]), D(q["card_fee"]), D(q["card_amount"])), (D("8100"), D("300"), D("3300")))
        self.assertEqual(D(q["by_method"]["card"]["total"]), D("8580"))  # ボタンの金額は全額カードのとき
        r = self.c.post(f"/api/visits/{vid}/quote", {"method": "card", "card_base": "abc"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_card_checkout_adds_fee(self):
        vid = self.open_visit()
        c = self.checkout(vid, {"payments": [{"method": "card", "amount": "8580"}]})
        self.assertEqual((D(c["total"]), D(c["card_fee"])), (D("8580"), D("780")))
        self.assertEqual((c["settings_snapshot"]["card_fee_rate"], c["settings_snapshot"]["card_fee_waived"]), ("10.00", False))
        co = Checkout.objects.get(pk=c["id"])
        self.assertEqual(sum(D(r["total_incl"]) for r in co.tax_breakdown), co.total)
        self.assertEqual(co.total_before_rounding + co.rounding_adjustment + co.card_fee, co.total)

    def test_card_without_fee_amount_is_rejected(self):
        vid = self.open_visit()
        r = self.c.post(f"/api/visits/{vid}/checkouts", {"payments": [{"method": "card", "amount": "7800"}]}, format="json", **key())
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(r.json()["error"]["code"], "payment_mismatch")
        self.assertFalse(Checkout.objects.filter(visit_id=vid).exists())

    def test_waived_checkout(self):
        vid = self.open_visit()
        c = self.checkout(vid, {"payments": [{"method": "card", "amount": "7800"}], "card_fee_waived": True})
        self.assertEqual((D(c["total"]), D(c["card_fee"]), c["settings_snapshot"]["card_fee_waived"]), (D("7800"), D("0"), True))

    def test_mixed_only_card_part(self):
        vid = self.open_visit()
        c = self.checkout(vid, {"payments": [{"method": "card", "amount": "3300"}, {"method": "cash", "amount": "4800", "tendered": "5000"}]})
        self.assertEqual((D(c["total"]), D(c["card_fee"])), (D("8100"), D("300")))
        self.assertEqual(c["settings_snapshot"]["card_fee_base"], "3000")
        vid2 = self.open_visit(table=1)
        r = self.c.post(f"/api/visits/{vid2}/checkouts", {"payments": [{"method": "card", "amount": "3000"}, {"method": "cash", "amount": "4800", "tendered": "5000"}]},
                        format="json", **key())
        self.assertEqual(r.status_code, 400, r.content)
        # 現金で全額払うのにカードを混ぜた会計は受け付けない
        r = self.c.post(f"/api/visits/{vid2}/checkouts", {"payments": [{"method": "card", "amount": "1"}, {"method": "cash", "amount": "7800", "tendered": "8000"}]},
                        format="json", **key())
        self.assertEqual(r.status_code, 400, r.content)

    def test_cash_has_no_fee(self):
        vid = self.open_visit()
        c = self.checkout(vid, {"payments": [{"method": "cash", "amount": "7800", "tendered": "10000"}]})
        self.assertEqual((D(c["total"]), D(c["card_fee"])), (D("7800"), D("0")))

    def test_backs_do_not_change_with_the_fee(self):
        from apps.staff.models import BackEntry, BackRule

        BackRule.objects.create(store=self.store, name="cast drink 50% (sc)", target_type="category_kind", category_kind="cast_drink",
                                calc_type="percent", value=D(50), include_service_charge=True, effective_from=date(2020, 1, 1))
        amounts = {}
        for i, body in enumerate(({"payments": [{"method": "cash", "amount": "7800", "tendered": "7800"}]},
                                  {"payments": [{"method": "card", "amount": "8580"}]})):
            vid = self.open_visit(table=i)
            self.checkout(vid, body)
            amounts[body["payments"][0]["method"]] = BackEntry.objects.get(visit_id=vid, order_line__isnull=False).amount
        self.assertEqual(amounts, {"cash": D("900"), "card": D("900")})

    def test_terminal(self):
        TerminalConfig.objects.create(store=self.store, provider="mock")
        terminal = CardTerminal.objects.create(store=self.store, provider="mock", name="レジ横", device_id="mock_device_1", status="paired")
        vid = self.open_visit()
        r = self.c.post(f"/api/visits/{vid}/terminal-payments", {"terminal_id": terminal.id, "card_amount": "7800"}, format="json", **key())
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(D(r.json()["error"]["details"]["card_amount"]), D("8580"))
        r = self.c.post(f"/api/visits/{vid}/terminal-payments", {"terminal_id": terminal.id, "card_amount": "8580"}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((D(r.json()["card_fee"]), r.json()["card_fee_waived"]), (D("780"), False))
        r = self.c.post(f"/api/terminal-payments/{r.json()['id']}/simulate", {"result": "approve"}, format="json")
        self.assertEqual(r.json()["status"], "completed", r.content)
        co = Checkout.objects.get(visit_id=vid)
        self.assertEqual((co.total, co.card_fee), (D("8580"), D("780")))

    def test_terminal_waived_and_mixed(self):
        TerminalConfig.objects.create(store=self.store, provider="mock")
        terminal = CardTerminal.objects.create(store=self.store, provider="mock", name="レジ横", device_id="mock_device_1", status="paired")
        vid = self.open_visit()
        r = self.c.post(f"/api/visits/{vid}/terminal-payments", {"terminal_id": terminal.id, "card_amount": "7800", "card_fee_waived": True},
                        format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        self.c.post(f"/api/terminal-payments/{r.json()['id']}/simulate", {"result": "approve"}, format="json")
        self.assertEqual(Checkout.objects.get(visit_id=vid).total, D("7800"))
        # 現金 4,800 ＋ 残り 3,000 をカード → カードで 3,300
        vid2 = self.open_visit(table=1)
        r = self.c.post(f"/api/visits/{vid2}/terminal-payments", {"terminal_id": terminal.id, "card_amount": "3300", "cash_amount": "4800", "cash_tendered": "5000"},
                        format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        tp = TerminalPayment.objects.get(pk=r.json()["id"])
        self.assertEqual((tp.amount, tp.card_fee), (D("3300"), D("300")))
        self.c.post(f"/api/terminal-payments/{tp.id}/simulate", {"result": "approve"}, format="json")
        co = Checkout.objects.get(visit_id=vid2)
        self.assertEqual((co.total, co.card_fee), (D("8100"), D("300")))

    def test_receipt_and_estimate_slips(self):
        vid = self.open_visit()
        c = self.checkout(vid, {"payments": [{"method": "card", "amount": "8580"}]})
        slip = self.c.get(f"/api/checkouts/{c['id']}/print/receipt").json()["slip"]
        rows = {r["left"]: r["right"] for r in slip["rows"]}
        self.assertIn("カード手数料（10%）", rows)
        vid2 = self.open_visit(table=1)
        est = self.c.get(f"/api/visits/{vid2}/print/estimate").json()
        text = "\n".join(f"{r['left']} {r['right']}" for r in est["slip"]["rows"])
        self.assertIn("カード手数料 10%", text)

    def test_slip_report(self):
        vid = self.open_visit()
        self.checkout(vid, {"payments": [{"method": "card", "amount": "8580"}]})
        bd = Checkout.objects.get(visit_id=vid).business_date.isoformat()
        r = self.c.get(f"/api/reports/slips?from={bd}&to={bd}")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((D(r.json()["totals"]["card_fee"]), D(r.json()["totals"]["total"])), (D("780"), D("8580")))

    def test_settings_api(self):
        r = self.c.put("/api/store/settings", {"card_fee_rate": "8"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(D(r.json()["card_fee_rate"]), D("8"))
        for bad in ("120", "-1"):
            r = self.c.put("/api/store/settings", {"card_fee_rate": bad}, format="json")
            self.assertEqual(r.status_code, 400, r.content)
