"""
セット構成の「サービス料をかけない」（例: ガールズバーの店のバー料金のセット「BAR」）。
- そのセットが入った伝票は、商品・指名も含めて伝票全体のサービス料（TAX）を 0 にする。消費税はかける
- 入店時にセットの記録へ写す（あとでセット構成を変えても営業中・過去の伝票は変わらない）
- 入力ミスで外したセットは数えない。会計の済んだセット（分割会計）は数える
店舗はサービス料 標準 20%・現金 15%・カード 20%（内税・合計の丸めなし）。
"""
from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

from rest_framework.test import APITestCase

from apps.catalog.models import Course
from apps.core.testing import client_for, standard_fixture
from apps.sales import services
from apps.sales.models import Checkout, CourseEntry, OrderLine, Visit
from apps.sales.pricing import LineInput, compute_totals, has_method_rates
from apps.staff.models import BackEntry, BackRule
from apps.terminals.models import CardTerminal, TerminalConfig

D = Decimal


def key():
    return {"HTTP_IDEMPOTENCY_KEY": str(uuid.uuid4())}


class NoServiceChargePricingTests(APITestCase):
    def setUp(self):
        self.fx = standard_fixture(service_charge_enabled=True, service_charge_rate=D("20"),
                                   service_charge_rate_cash=D("15"), service_charge_rate_card=D("20"))
        self.st = self.fx.settings
        self.lines = [LineInput(None, "course_set", D("500"), D("10"), True), LineInput(None, "product", D("1500"), D("10"), True)]

    def test_no_service_charge_keeps_tax(self):
        for method in (None, "cash", "card", "receivable"):
            t = compute_totals(self.lines, self.st, method, no_service_charge=True)
            self.assertEqual((t.service_charge, t.service_charge_tax, t.service_charge_rate), (D("0"), D("0"), D("0")), method)
            self.assertEqual(t.total, D("2000"), method)
            self.assertEqual(t.tax_total, D("181"), method)  # 内税 2,000 × 10/110（切り捨て）: 消費税は取る
            self.assertTrue(t.settings_snapshot["no_service_charge"])
            self.assertEqual(t.settings_snapshot["service_charge_rate"], "0")
        # いつもの伝票は今までどおり
        self.assertEqual(compute_totals(self.lines, self.st, "cash").total, D("2300"))
        self.assertNotIn("no_service_charge", compute_totals(self.lines, self.st, "cash").settings_snapshot)

    def test_has_method_rates(self):
        self.assertTrue(has_method_rates(self.st))
        self.assertFalse(has_method_rates(self.st, True))  # 料率の違いでは金額が変わらない
        self.st.card_fee_rate = D("10")
        self.assertTrue(has_method_rates(self.st, True))  # カード払いの手数料は残る
        t = compute_totals(self.lines, self.st, "card", no_service_charge=True)
        self.assertEqual((t.service_charge, t.card_fee, t.total), (D("0"), D("200"), D("2200")))


class NoServiceChargeApiTests(APITestCase):
    def setUp(self):
        self.fx = standard_fixture(service_charge_enabled=True, service_charge_rate=D("20"),
                                   service_charge_rate_cash=D("15"), service_charge_rate_card=D("20"))
        self.store = self.fx.store
        self.c = client_for(self.fx.users["manager"], self.store)
        self.cast = self.fx.employees["cast1"]
        self.bar = Course.objects.create(store=self.store, name="BAR", price=D(500), duration_minutes=None, extension_price=D(0),
                                         no_service_charge=True)

    def open_visit(self, entries, table=0, drink=True):
        r = self.c.post("/api/visits", {"table_id": self.fx.tables[table].id, "entries": entries}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        vid = r.json()["id"]
        if drink:
            r = self.c.post(f"/api/visits/{vid}/lines", {"kind": "product", "product_id": self.fx.products["cast_drink"].id, "quantity": 1,
                                                         "back_targets": [{"employee_id": self.cast.id, "share_value": 100}]}, format="json", **key())
            self.assertEqual(r.status_code, 201, r.content)
        return vid

    def bar_visit(self, table=0):
        return self.open_visit([{"guest_count": 1, "course_id": self.bar.id}], table=table)

    def visit(self, vid):
        return self.c.get(f"/api/visits/{vid}").json()

    def checkout(self, vid, payments, expect=201, **extra):
        r = self.c.post(f"/api/visits/{vid}/checkouts", {"payments": payments, **extra}, format="json", **key())
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()

    def test_bar_visit_quote_has_no_service_charge(self):
        vid = self.bar_visit()
        v = self.visit(vid)
        self.assertTrue(v["no_service_charge"])
        self.assertTrue(v["course_entries"][0]["no_service_charge"])
        q = v["quote"]
        self.assertEqual((D(q["service_charge"]), D(q["total"]), D(q["tax_total"])), (D("0"), D("2000"), D("181")))
        self.assertEqual(q["by_method"], {})  # 現金でもカードでも同じ金額なので、支払方法ごとの金額は出さない
        for method in ("cash", "card"):
            r = self.c.post(f"/api/visits/{vid}/quote", {"method": method}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual((D(r.json()["total"]), D(r.json()["service_charge_rate"])), (D("2000"), D("0")), method)

    def test_regular_visit_is_unchanged(self):
        vid = self.open_visit([{"guest_count": 2, "course_id": self.fx.hourly.id}])
        v = self.visit(vid)
        self.assertFalse(v["no_service_charge"])
        q = v["quote"]
        self.assertEqual({m: D(x["total"]) for m, x in q["by_method"].items()}, {"cash": D("7475"), "card": D("7800"), "receivable": D("7800")})

    def test_checkout_cash_and_card_without_service_charge(self):
        vid = self.bar_visit()
        c = self.checkout(vid, [{"method": "cash", "amount": "2000", "tendered": "3000"}])
        self.assertEqual((D(c["total"]), D(c["service_charge"]), D(c["tax_total"])), (D("2000"), D("0"), D("181")))
        self.assertTrue(c["settings_snapshot"]["no_service_charge"])
        self.assertEqual(c["settings_snapshot"]["service_charge_rate"], "0")
        vid2 = self.bar_visit(table=1)
        self.checkout(vid2, [{"method": "card", "amount": "2400"}], expect=400)  # カード 20% の金額では受け付けない
        self.assertEqual(D(self.checkout(vid2, [{"method": "card", "amount": "2000"}])["total"]), D("2000"))

    def test_entry_keeps_flag_at_entry_time(self):
        bar_vid = self.bar_visit()
        reg_vid = self.open_visit([{"guest_count": 1, "course_id": self.fx.hourly.id}], table=1)
        # 入店したあとでセット構成を変えても、営業中の伝票は入店時のまま
        self.bar.no_service_charge = False
        self.bar.save()
        self.fx.hourly.no_service_charge = True
        self.fx.hourly.save()
        self.assertEqual(D(self.visit(bar_vid)["quote"]["service_charge"]), D("0"))
        self.assertEqual(D(self.visit(reg_vid)["quote"]["total"]), D("4800"))  # (2,500 + 1,500) × 1.2

    def test_mixed_sets_and_removing_the_bar_set(self):
        vid = self.open_visit([{"guest_count": 1, "course_id": self.fx.hourly.id}, {"guest_count": 1, "course_id": self.bar.id}])
        q = self.visit(vid)["quote"]
        self.assertEqual((D(q["service_charge"]), D(q["total"])), (D("0"), D("4500")))  # BAR が入っていれば伝票全体がサービス料なし
        bar_entry = CourseEntry.objects.get(visit_id=vid, course=self.bar)
        r = self.c.post(f"/api/visits/{vid}/course-entries/{bar_entry.id}/remove", {"reason": "入力ミス"}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        v = self.visit(vid)
        self.assertFalse(v["no_service_charge"])  # 外した BAR は数えない
        self.assertEqual(D(v["quote"]["total"]), D("4800"))

    def test_split_checkout_keeps_no_service_charge_for_the_rest(self):
        vid = self.bar_visit()
        set_line = OrderLine.objects.get(visit_id=vid, line_type="course_set")
        self.checkout(vid, [{"method": "cash", "amount": "500", "tendered": "500"}], line_ids=[set_line.id], close_visit=False)
        self.assertFalse(CourseEntry.objects.get(visit_id=vid).is_active)  # セットの会計が済んだ
        q = self.visit(vid)["quote"]
        self.assertEqual((D(q["service_charge"]), D(q["total"])), (D("0"), D("1500")))  # 残りの注文にもサービス料は付かない

    def test_preview_floor_and_estimate(self):
        entries = [{"guest_count": 1, "course_id": self.bar.id}]
        p = self.c.post("/api/visits/preview", {"table_id": self.fx.tables[0].id, "entries": entries}, format="json")
        self.assertEqual(p.status_code, 200, p.content)
        self.assertTrue(p.json()["no_service_charge"])
        self.assertEqual((D(p.json()["quote"]["service_charge"]), D(p.json()["quote"]["total"])), (D("0"), D("500")))
        vid = self.bar_visit()
        floor = self.c.get("/api/floor/state").json()
        card = next(v for t in floor["tables"] for v in t["visits"] if v["id"] == vid)
        self.assertEqual(D(card["running_total"]), D("2000"))
        tiers = services.estimate_tiers(Visit.objects.get(id=vid))
        self.assertEqual((tiers[0]["total"], tiers[0]["by_method"]), ("2000", {}))

    def test_terminal_and_backs(self):
        BackRule.objects.create(store=self.store, name="cast drink 50% (sc)", target_type="category_kind", category_kind="cast_drink",
                                calc_type="percent", value=D(50), include_service_charge=True, effective_from=date(2020, 1, 1))
        TerminalConfig.objects.create(store=self.store, provider="mock")
        terminal = CardTerminal.objects.create(store=self.store, provider="mock", name="レジ横", device_id="mock_device_1", status="paired")
        vid = self.bar_visit()
        r = self.c.post(f"/api/visits/{vid}/terminal-payments", {"terminal_id": terminal.id, "card_amount": "2400"}, format="json", **key())
        self.assertEqual(r.status_code, 409, r.content)
        r = self.c.post(f"/api/visits/{vid}/terminal-payments", {"terminal_id": terminal.id, "card_amount": "2000"}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        r = self.c.post(f"/api/terminal-payments/{r.json()['id']}/simulate", {"result": "approve"}, format="json")
        self.assertEqual(r.json()["status"], "completed", r.content)
        self.assertEqual(Checkout.objects.get(visit_id=vid).total, D("2000"))
        # サービス料込みが基準のバックも、サービス料の無い伝票では 1,500 の 50%
        e = BackEntry.objects.get(visit_id=vid, order_line__isnull=False)
        self.assertEqual((e.basis_amount, e.amount), (D("1500"), D("750")))

    def test_course_setting_api(self):
        r = self.c.patch(f"/api/store/courses/{self.fx.hourly.id}", {"no_service_charge": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["no_service_charge"])
        self.assertTrue(Course.objects.get(id=self.fx.hourly.id).no_service_charge)
        # 別の店舗のセット構成は変えられない・使えない
        other = standard_fixture(code="s2", company_code="c2")
        r = self.c.patch(f"/api/store/courses/{other.hourly.id}", {"no_service_charge": True}, format="json")
        self.assertEqual(r.status_code, 404, r.content)
        self.assertFalse(Course.objects.get(id=other.hourly.id).no_service_charge)
        r = self.c.post("/api/visits/preview", {"table_id": self.fx.tables[0].id, "entries": [{"guest_count": 1, "course_id": other.hourly.id}]},
                        format="json")
        self.assertEqual(r.status_code, 400, r.content)
