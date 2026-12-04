"""
商品の値引き（注文画面で商品を選んで「料金調整（値引き）」）: 1 つあたりの値引き額で、商品の単価そのものを下げる。
バック（売値の %）・サービス料・消費税は値引き後の金額で計算される。1 つにつき○円のバックは変わらない。
伝票全体の値引き（kind=discount の明細）はこれまでどおり。
"""
from __future__ import annotations

import uuid
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase

from apps.core.models import AuditLog
from apps.core.testing import client_for, standard_fixture
from apps.sales import services
from apps.sales.models import OrderLine
from apps.staff.models import BackEntry, BackRule

PAST = timezone.localdate().replace(year=2020)


def key():
    return {"HTTP_IDEMPOTENCY_KEY": str(uuid.uuid4())}


class ProductDiscountTests(APITestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.store = self.fx.store
        self.user = self.fx.users["manager"]
        self.c = client_for(self.user, self.store)
        self.cast1 = self.fx.employees["cast1"]
        self.cast2 = self.fx.employees["cast2"]
        self.drink = self.fx.products["cast_drink"]  # 1,500 円（テスト用）
        r = self.c.post("/api/visits", {"table_id": self.fx.tables[0].id, "entries": [{"guest_count": 2, "course_id": self.fx.hourly.id}]},
                        format="json", **key())
        self.v = r.json()
        self.base_total = Decimal(self.v["quote"]["total"])

    def batch(self, items, **kw):
        return self.c.post(f"/api/visits/{self.v['id']}/lines/batch", {"items": items}, format="json", **(kw or key()))

    def item(self, targets=None, qty=1, discount=None, reason="サービス", product=None):
        d = {"kind": "product", "product_id": (product or self.drink).id, "quantity": qty, "back_targets": targets or []}
        if discount is not None:
            d.update({"discount": discount, "discount_reason": reason})
        return d

    def to(self, emp):
        return [{"employee_id": emp.id, "share_type": "percent", "share_value": 100}]

    def backs(self, line_id):
        return {b.employee_id: b.amount for b in BackEntry.objects.filter(order_line_id=line_id, status__in=["pending", "confirmed"], reversal_of__isnull=True)}

    def percent_rule(self, value=Decimal(50)):
        return BackRule.objects.create(store=self.store, name="キャストドリンク %", target_type="product", product=self.drink,
                                       calc_type="percent", value=value, effective_from=PAST)

    def test_discount_lowers_the_unit_price_and_the_bill(self):
        r = self.batch([self.item(self.to(self.cast1), qty=2, discount=500)])
        self.assertEqual(r.status_code, 201, r.content)
        line = OrderLine.objects.get(id=r.json()["created_line_ids"][0])
        self.assertEqual((line.unit_price, line.unit_discount, line.amount, line.discount_reason), (Decimal(1000), Decimal(500), Decimal(2000), "サービス"))
        self.assertEqual(line.name, "キャストドリンク")
        # 伝票の金額は値引き後の金額だけ増える。伝票全体の値引き（値引きの明細）にはしない
        q = r.json()["quote"]
        self.assertEqual(Decimal(q["total"]), self.base_total + Decimal(2000))
        self.assertEqual(Decimal(q["discount_total"]), Decimal(0))
        self.assertFalse(OrderLine.objects.filter(visit_id=self.v["id"], line_type="discount").exists())
        out = next(l for l in r.json()["lines"] if l["id"] == line.id)
        self.assertEqual((Decimal(out["unit_discount"]), out["discount_reason"], Decimal(out["unit_price"])), (Decimal(500), "サービス", Decimal(1000)))
        # 操作履歴に値引きした明細が残る
        log = AuditLog.objects.filter(action="line.add.batch").latest("id")
        self.assertEqual(log.changes["product_discounts"][0]["reason"], "サービス")

    def test_percent_back_uses_the_discounted_price(self):
        self.percent_rule(Decimal(50))
        r = self.batch([self.item(self.to(self.cast1), discount=500), self.item(self.to(self.cast2))])
        self.assertEqual(r.status_code, 201, r.content)
        discounted, normal = r.json()["created_line_ids"]
        self.assertEqual(self.backs(discounted), {self.cast1.id: Decimal(500)})  # (1,500 − 500) × 50%
        self.assertEqual(self.backs(normal), {self.cast2.id: Decimal(750)})  # 値引きしていない注文はそのまま
        # 会計で計算し直しても値引き後の金額のまま（伝票全体の値引きが無いので割合はかからない）
        total = Decimal(r.json()["quote"]["total"])
        services.confirm_checkout(self.store, self.user, self.v["id"], {"payments": [{"method": "cash", "amount": str(total)}]})
        self.assertEqual(self.backs(discounted), {self.cast1.id: Decimal(500)})
        self.assertEqual(BackEntry.objects.get(order_line_id=discounted).status, "confirmed")

    def test_fixed_back_per_item_does_not_change(self):
        BackRule.objects.create(store=self.store, name="キャストドリンク 1 杯", target_type="product", product=self.drink,
                                calc_type="fixed", value=Decimal(300), effective_from=PAST)
        r = self.batch([self.item(self.to(self.cast1), qty=2, discount=500)])
        self.assertEqual(self.backs(r.json()["created_line_ids"][0]), {self.cast1.id: Decimal(600)})

    def test_free_item_makes_zero_percent_back(self):
        self.percent_rule()
        r = self.batch([self.item(self.to(self.cast1), discount=1500)])
        self.assertEqual(r.status_code, 201, r.content)
        line = OrderLine.objects.get(id=r.json()["created_line_ids"][0])
        self.assertEqual((line.unit_price, line.amount), (Decimal(0), Decimal(0)))
        self.assertEqual(self.backs(line.id), {self.cast1.id: Decimal(0)})
        self.assertEqual(Decimal(r.json()["quote"]["total"]), self.base_total)

    def test_service_charge_is_on_the_discounted_price(self):
        st = self.fx.settings
        st.service_charge_enabled = True
        st.service_charge_rate = Decimal("20")
        st.service_charge_after_discount = False  # 伝票全体の値引きの設定に関係なく、商品の値引きは売値そのものを下げる
        st.save()
        before = Decimal(self.c.get(f"/api/visits/{self.v['id']}").json()["quote"]["total"])
        r = self.batch([self.item(discount=500)])
        self.assertEqual(Decimal(r.json()["quote"]["total"]), before + Decimal(1200))  # 1,000 + サービス料 200

    def test_split_fixed_shares_are_capped_by_the_discounted_amount(self):
        self.percent_rule()  # 手配分（円）でも、バックのルールがある商品にだけバックが付く（これまでどおり）
        fixed =lambda e, v: {"employee_id": e.id, "share_type": "fixed", "share_value": v}  # noqa: E731
        r = self.batch([self.item([fixed(self.cast1, 600), fixed(self.cast2, 500)], discount=500)])
        self.assertEqual(r.status_code, 400)
        self.assertIn("超えています", r.json()["error"]["message"])
        r = self.batch([self.item([fixed(self.cast1, 500), fixed(self.cast2, 500)], discount=500)])
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.backs(r.json()["created_line_ids"][0]), {self.cast1.id: Decimal(500), self.cast2.id: Decimal(500)})

    def test_bad_discounts_are_rejected_and_nothing_is_saved(self):
        bad = [
            (self.item(discount=1501), "売値（1,500円）まで"),
            (self.item(discount=-100), "0 円以上"),
            (self.item(discount="100.5"), "円単位"),
            (self.item(discount="abc"), "数字"),
            (self.item(discount=True), "数字"),
            (self.item(discount=300, reason=""), "理由"),
            (self.item(discount=300, reason="   "), "理由"),
        ]
        for it, msg in bad:
            # 正しい注文と一緒に送っても、1 件でも通らなければ何も登録しない
            r = self.batch([self.item(self.to(self.cast1)), it])
            self.assertEqual(r.status_code, 400, it)
            self.assertIn(msg, r.json()["error"]["message"], it)
        self.assertFalse(OrderLine.objects.filter(visit_id=self.v["id"], line_type="product").exists())
        self.assertFalse(BackEntry.objects.exists())

    def test_zero_or_missing_discount_is_a_normal_order(self):
        r = self.batch([self.item(discount=0, reason=""), self.item(discount="", reason=""), self.item()])
        self.assertEqual(r.status_code, 201, r.content)
        for line in OrderLine.objects.filter(id__in=r.json()["created_line_ids"]):
            self.assertEqual((line.unit_price, line.unit_discount, line.discount_reason), (Decimal(1500), Decimal(0), ""))

    def test_single_line_endpoint_and_cancel(self):
        self.percent_rule()
        r = self.c.post(f"/api/visits/{self.v['id']}/lines", self.item(self.to(self.cast1), discount=500), format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        line = OrderLine.objects.filter(visit_id=self.v["id"], line_type="product").get()
        self.assertEqual((line.amount, line.unit_discount), (Decimal(1000), Decimal(500)))
        self.assertEqual(AuditLog.objects.filter(action="line.add.product").latest("id").changes["product_discounts"][0]["line_id"], line.id)
        # 取り消すと値引きごと消え、バックも打ち消す（これまでの取消のまま）
        services.cancel_line(self.store, self.user, self.v["id"], line.id, "入力ミス")
        self.assertEqual(self.backs(line.id), {})
        self.assertEqual(Decimal(self.c.get(f"/api/visits/{self.v['id']}").json()["quote"]["total"]), self.base_total)

    def test_other_store_product_is_rejected_even_with_discount(self):
        other = standard_fixture("s2", company_code="c2")
        r = self.batch([self.item(discount=100, product=other.products["cast_drink"])])
        self.assertEqual(r.status_code, 400)
        self.assertFalse(OrderLine.objects.filter(visit_id=self.v["id"]).filter(line_type="product").exists())

    def test_slip_discount_is_unchanged(self):
        r = self.batch([{"kind": "discount", "amount": 500, "reason": "常連割引"}])
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Decimal(r.json()["quote"]["discount_total"]), Decimal(500))
