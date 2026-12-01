"""商品ごとのバック（商品マスターの編集画面）の API: 1 つにつき固定額・売値の %、営業日での切り替え、ほかのルールとの優先、権限・別店舗。"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from rest_framework.test import APITestCase

from apps.core.business_date import current_business_date
from apps.core.models import AuditLog
from apps.core.testing import client_for, standard_fixture
from apps.sales import services
from apps.staff.models import BackEntry, BackRule

D = Decimal
URL = "/api/staff/product-backs"


class ProductBacksTests(APITestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.store = self.fx.store
        self.manager = self.fx.users["manager"]
        self.owner = client_for(self.fx.users["owner"], self.store)
        self.today = current_business_date(self.store)
        self.cast1 = self.fx.employees["cast1"]
        self.cast2 = self.fx.employees["cast2"]
        self.p = self.fx.products

    def rows(self, client=None):
        r = (client or self.owner).get(URL)
        self.assertEqual(r.status_code, 200, r.content)
        return {row["product_id"]: row for row in r.json()["backs"]}

    def put(self, backs, client=None):
        return (client or self.owner).put(URL, {"backs": backs}, format="json")

    def item(self, key, mode, value=None):
        return {"product_id": self.p[key].id, "mode": mode, "value": value}

    def visit(self, table=0):
        return services.open_visit(self.store, self.manager, {"table_id": self.fx.tables[table].id, "entries": [{"guest_count": 1, "course_id": self.fx.hourly.id}]})

    def order(self, v, key, qty=1, cast=None):
        targets = [{"employee_id": (cast or self.cast1).id}]
        return services.add_product_line(self.store, self.manager, v.id, {"product_id": self.p[key].id, "quantity": qty, "back_targets": targets})

    def pay(self, v):
        total = services.quote(v)[0].total
        return services.confirm_checkout(self.store, self.manager, v.id, {"payments": [{"method": "card", "amount": str(total)}]})

    def test_every_product_is_listed_and_starts_with_none(self):
        rows = self.rows()
        self.assertEqual(set(rows), {p.id for p in self.p.values()})
        self.assertTrue(all(r["mode"] == "none" and r["value"] is None and r["rule_id"] is None and r["fallback"] is None for r in rows.values()))

    def test_fixed_amount_per_item_goes_to_the_chosen_cast(self):
        r = self.put([self.item("cast_drink", "fixed", "500")])
        self.assertEqual(r.status_code, 200, r.content)
        row = {x["product_id"]: x for x in r.json()["backs"]}[self.p["cast_drink"].id]
        self.assertEqual((row["mode"], D(row["value"]), row["detailed"]), ("fixed", D(500), False))
        rule = BackRule.objects.get()
        self.assertEqual((rule.target_type, rule.product_id, rule.employee_id, rule.effective_from), ("product", self.p["cast_drink"].id, None, self.today))
        v = self.visit()
        line = self.order(v, "cast_drink", qty=3)
        e = BackEntry.objects.get(order_line=line)
        self.assertEqual((e.employee_id, e.amount, e.rule_id), (self.cast1.id, D(1500), rule.id))     # 500 円 × 3
        # 付けなかった商品・お客様に付けた注文にはバックは付かない
        self.assertFalse(BackEntry.objects.filter(order_line=self.order(v, "beer")).exists())
        plain = services.add_product_line(self.store, self.manager, v.id, {"product_id": self.p["cast_drink"].id, "quantity": 1, "back_targets": []})
        self.assertFalse(BackEntry.objects.filter(order_line=plain).exists())

    def test_percent_is_of_the_listed_price(self):
        self.assertEqual(self.put([self.item("champagne", "percent", "10")]).status_code, 200)
        self.assertEqual(BackRule.objects.get().basis, "tax_included")                                 # 税込の店舗は税込の売値そのまま
        v = self.visit()
        line = self.order(v, "champagne")
        self.pay(v)
        e = BackEntry.objects.get(order_line=line)
        self.assertEqual((e.basis_amount, e.amount, e.status), (D(30000), D(3000), "confirmed"))

    def test_percent_on_a_tax_exclusive_store_is_also_of_the_listed_price(self):
        self.fx.settings.prices_include_tax = False
        self.fx.settings.save()
        self.assertEqual(self.put([self.item("champagne", "percent", "10")]).status_code, 200)
        self.assertEqual(BackRule.objects.get().basis, "tax_excluded")
        self.assertFalse(self.rows()[self.p["champagne"].id]["detailed"])
        v = self.visit()
        line = self.order(v, "champagne")
        self.pay(v)
        e = BackEntry.objects.get(order_line=line)
        self.assertEqual((e.basis_amount, e.amount), (D(30000), D(3000)))                              # 消費税を足した額にはしない

    def test_product_setting_wins_over_category_rules_and_none_falls_back(self):
        kind = BackRule.objects.create(store=self.store, name="キャストドリンク 50%", target_type="category_kind", category_kind="cast_drink",
                                       calc_type="percent", value=D(50), effective_from=self.today - timedelta(days=30))
        row = self.rows()[self.p["cast_drink"].id]
        self.assertEqual(row["mode"], "none")
        self.assertEqual((row["fallback"]["mode"], D(row["fallback"]["value"]), row["fallback"]["label"]), ("percent", D(50), "種別「キャストドリンク」"))
        self.assertIsNone(self.rows()[self.p["beer"].id]["fallback"])
        self.put([self.item("cast_drink", "fixed", "300")])
        self.assertIsNone(self.rows()[self.p["cast_drink"].id]["fallback"])
        v = self.visit()
        self.assertEqual(BackEntry.objects.get(order_line=self.order(v, "cast_drink")).amount, D(300))   # 商品の設定が優先
        self.put([self.item("cast_drink", "none")])
        e = BackEntry.objects.get(order_line=self.order(v, "cast_drink"))
        self.assertEqual((e.amount, e.rule_id), (D(750), kind.id))                                      # 決めない = 種別のルールに戻る
        kind.refresh_from_db()
        self.assertTrue(kind.is_active)

    def test_zero_yen_means_no_back_for_this_product_only(self):
        BackRule.objects.create(store=self.store, name="全商品 10%", target_type="all_products", calc_type="percent", value=D(10),
                                effective_from=self.today - timedelta(days=30))
        self.assertEqual(self.rows()[self.p["beer"].id]["fallback"]["label"], "全商品")
        self.put([self.item("beer", "fixed", "0")])
        v = self.visit()
        self.assertEqual(BackEntry.objects.get(order_line=self.order(v, "beer")).amount, D(0))
        self.assertEqual(BackEntry.objects.get(order_line=self.order(v, "food")).amount, D(50))

    def test_personal_product_rule_still_wins_and_is_left_alone(self):
        personal = BackRule.objects.create(store=self.store, employee=self.cast2, name="個人", target_type="product", product=self.p["cast_drink"],
                                           calc_type="fixed", value=D(900), effective_from=self.today - timedelta(days=10))
        self.put([self.item("cast_drink", "fixed", "500")])
        row = self.rows()[self.p["cast_drink"].id]
        self.assertEqual((row["mode"], D(row["value"]), row["personal_rules"]), ("fixed", D(500), 1))
        v = self.visit()
        self.assertEqual(BackEntry.objects.get(order_line=self.order(v, "cast_drink", cast=self.cast2)).amount, D(900))
        self.assertEqual(BackEntry.objects.get(order_line=self.order(v, "cast_drink", cast=self.cast1)).amount, D(500))
        self.put([self.item("cast_drink", "none")])
        personal.refresh_from_db()
        self.assertTrue(personal.is_active and personal.effective_to is None)

    def test_personal_category_rule_also_wins_and_is_counted(self):
        BackRule.objects.create(store=self.store, employee=self.cast2, name="個人 60%", target_type="category_kind", category_kind="cast_drink",
                                calc_type="percent", value=D(60), effective_from=self.today - timedelta(days=10))
        self.put([self.item("cast_drink", "fixed", "500"), self.item("beer", "fixed", "100")])
        rows = self.rows()
        self.assertEqual((rows[self.p["cast_drink"].id]["personal_rules"], rows[self.p["beer"].id]["personal_rules"]), (1, 0))
        v = self.visit()
        self.assertEqual(BackEntry.objects.get(order_line=self.order(v, "cast_drink", cast=self.cast2)).amount, D(900))   # 個人別（1,500 円の 60%）
        self.assertEqual(BackEntry.objects.get(order_line=self.order(v, "cast_drink", cast=self.cast1)).amount, D(500))

    def test_change_on_a_later_day_keeps_the_old_rule_for_the_past(self):
        old = BackRule.objects.create(store=self.store, name="昔", target_type="product", product=self.p["champagne"], calc_type="percent", value=D(10),
                                      effective_from=self.today - timedelta(days=30), rounding="ceil", basis="tax_excluded", include_service_charge=True)
        row = self.rows()[self.p["champagne"].id]
        self.assertEqual((row["rule_id"], row["detailed"]), (old.id, True))
        self.assertEqual(self.put([self.item("champagne", "fixed", "2000")]).status_code, 200)
        old.refresh_from_db()
        self.assertEqual((old.effective_to, old.value, old.calc_type), (self.today - timedelta(days=1), D(10), "percent"))   # 過去の分は前のルールのまま
        new = BackRule.objects.get(product=self.p["champagne"], effective_from=self.today)
        self.assertEqual((new.calc_type, new.value, new.rounding, new.basis, new.include_service_charge, new.employee_id),
                         ("fixed", D(2000), "ceil", "tax_excluded", True, None))                                           # 細かい条件は引き継ぐ
        self.assertEqual(self.rows()[self.p["champagne"].id]["rule_id"], new.id)

    def test_same_day_change_rewrites_and_same_value_does_nothing(self):
        self.put([self.item("beer", "percent", "20")])
        self.put([self.item("beer", "fixed", "100")])
        self.assertEqual(BackRule.objects.count(), 1)
        self.assertEqual((BackRule.objects.get().calc_type, BackRule.objects.get().value), ("fixed", D(100)))
        logs = AuditLog.objects.filter(action="back_rule.product_update").count()
        self.assertEqual(logs, 2)
        self.put([self.item("beer", "fixed", "100.00")])
        self.assertEqual(AuditLog.objects.filter(action="back_rule.product_update").count(), logs)       # 変わらないなら記録しない
        self.put([self.item("beer", "none")])
        self.assertFalse(BackRule.objects.filter(is_active=True).exists())                              # その日に作ったルールは止める
        self.assertEqual(self.rows()[self.p["beer"].id]["mode"], "none")

    def test_back_already_given_is_not_changed_by_a_later_setting(self):
        self.put([self.item("cast_drink", "fixed", "500")])
        v = self.visit()
        line = self.order(v, "cast_drink")
        self.pay(v)
        self.put([self.item("cast_drink", "percent", "50")])
        e = BackEntry.objects.get(order_line=line)
        self.assertEqual((e.amount, e.rule_snapshot["calc_type"], D(e.rule_snapshot["value"])), (D(500), "fixed", D(500)))

    def test_unlisted_products_are_left_alone(self):
        self.put([self.item("beer", "fixed", "100"), self.item("food", "percent", "5")])
        self.put([self.item("food", "none")])
        rows = self.rows()
        self.assertEqual((rows[self.p["beer"].id]["mode"], rows[self.p["food"].id]["mode"]), ("fixed", "none"))

    def test_validation(self):
        for bad in (
            [self.item("beer", "percent", "120")], [self.item("beer", "percent", "-1")], [self.item("beer", "percent", "1.234")],
            [self.item("beer", "percent", "abc")], [self.item("beer", "fixed", "10.5")], [self.item("beer", "fixed", "-100")],
            [self.item("beer", "fixed", None)], [self.item("beer", "per_cast", "10")], [{"product_id": None, "mode": "none"}],
            [{"product_id": "x", "mode": "none"}], [self.item("beer", "fixed", "100"), self.item("beer", "fixed", "200")], {"product_id": 1}, None,
        ):
            self.assertEqual(self.put(bad).status_code, 400, bad)
        self.assertFalse(BackRule.objects.exists())

    def test_failed_item_saves_nothing(self):
        r = self.put([self.item("beer", "fixed", "100"), self.item("food", "percent", "120")])
        self.assertEqual(r.status_code, 400)
        self.assertFalse(BackRule.objects.exists())

    def test_permissions(self):
        manager = client_for(self.manager, self.store)
        self.assertEqual(manager.get(URL).status_code, 200)                                             # 店長は見るだけ
        self.assertEqual(self.put([self.item("beer", "fixed", "1")], client=manager).status_code, 403)
        staff = client_for(self.fx.users["staff"], self.store)
        self.assertEqual(staff.get(URL).status_code, 403)
        self.assertEqual(self.put([self.item("beer", "fixed", "1")], client=staff).status_code, 403)
        self.assertFalse(BackRule.objects.exists())

    def test_other_store_is_rejected_and_untouched(self):
        other = standard_fixture("s2", "c2")
        theirs = BackRule.objects.create(store=other.store, name="他店", target_type="product", product=other.products["beer"], calc_type="fixed",
                                         value=D(700), effective_from=self.today)
        cross = client_for(self.fx.users["owner"], other.store)                                         # 別の会社の店舗の ID を送る
        self.assertEqual(cross.get(URL).status_code, 403)
        self.assertEqual(self.put([{"product_id": other.products["beer"].id, "mode": "none"}], client=cross).status_code, 403)
        # 自分の店舗として、別の店舗の商品の ID を渡す → 拒否（一緒に送った自分の店舗の商品も保存しない）
        r = self.put([self.item("beer", "fixed", "100"), {"product_id": other.products["beer"].id, "mode": "fixed", "value": "1"}])
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.put([{"product_id": other.products["beer"].id, "mode": "none"}]).status_code, 400)
        self.assertEqual(BackRule.objects.count(), 1)
        theirs.refresh_from_db()
        self.assertEqual((theirs.value, theirs.is_active, theirs.effective_to), (D(700), True, None))
        self.assertNotIn(other.products["beer"].id, self.rows())                                        # 一覧にも別の店舗の商品は出ない
        other_rows = {row["product_id"]: row for row in client_for(other.users["owner"], other.store).get(URL).json()["backs"]}
        self.assertEqual(D(other_rows[other.products["beer"].id]["value"]), D(700))

    def test_sister_store_product_is_rejected(self):
        from apps.core.testing import make_store

        sister = make_store("s9", company=self.fx.company)                                              # 同じ会社の別の店舗
        r = self.put([{"product_id": sister.products["beer"].id, "mode": "fixed", "value": "100"}])
        self.assertEqual(r.status_code, 400)
        self.assertFalse(BackRule.objects.exists())
