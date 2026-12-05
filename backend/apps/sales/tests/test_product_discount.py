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


class _Base(APITestCase):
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
        """従業員ごとの有効なバックの合計（確定済みの打ち消し（マイナス）も足す）。打ち消して 0 になった人は出さない（0 円のバックは出す）。"""
        out: dict[int, Decimal] = {}
        for b in BackEntry.objects.filter(order_line_id=line_id, status__in=["pending", "confirmed"]):
            out[b.employee_id] = out.get(b.employee_id, Decimal(0)) + b.amount
        return {k: v for k, v in out.items() if v or not BackEntry.objects.filter(order_line_id=line_id, employee_id=k, reversal_of__isnull=False).exists()}

    def percent_rule(self, value=Decimal(50)):
        return BackRule.objects.create(store=self.store, name="キャストドリンク %", target_type="product", product=self.drink,
                                       calc_type="percent", value=value, effective_from=PAST)


class ProductDiscountTests(_Base):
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


class DiscountOrderedLineTests(_Base):
    """注文済みの明細をあとから値引きする（卓詳細の注文の「値引き」）。POST visits/{id}/lines/{line_id}/discount"""

    def order(self, *items):
        r = self.batch(list(items) or [self.item(self.to(self.cast1))])
        self.assertEqual(r.status_code, 201, r.content)
        return OrderLine.objects.get(id=r.json()["created_line_ids"][0])

    def discount(self, line, amount, reason="サービス", client=None, visit_id=None, **kw):
        body = {"discount": amount, "discount_reason": reason}
        return (client or self.c).post(f"/api/visits/{visit_id or self.v['id']}/lines/{line.id}/discount", body, format="json", **(kw or key()))

    def test_discount_after_ordering_lowers_price_and_percent_back(self):
        self.percent_rule(Decimal(10))
        line = self.order(self.item(self.to(self.cast1), qty=2))
        self.assertEqual(self.backs(line.id), {self.cast1.id: Decimal(300)})  # 3,000 × 10%
        r = self.discount(line, 500)
        self.assertEqual(r.status_code, 200, r.content)
        line.refresh_from_db()
        self.assertEqual((line.unit_price, line.unit_discount, line.amount, line.discount_reason), (Decimal(1000), Decimal(500), Decimal(2000), "サービス"))
        self.assertEqual(Decimal(r.json()["quote"]["total"]), self.base_total + Decimal(2000))
        self.assertEqual(Decimal(r.json()["quote"]["discount_total"]), Decimal(0))
        # 前のバックは取り消し状態で残し（理由「値引き」）、値引き後の金額で付け直す
        self.assertEqual(self.backs(line.id), {self.cast1.id: Decimal(200)})  # 2,000 × 10%
        old = BackEntry.objects.get(order_line=line, status="reversed")
        self.assertEqual((old.amount, old.reason), (Decimal(300), "値引き"))
        out = next(l for l in r.json()["lines"] if l["id"] == line.id)
        self.assertEqual((Decimal(out["unit_discount"]), out["discount_reason"]), (Decimal(500), "サービス"))
        log = AuditLog.objects.filter(action="line.discount").latest("id")
        self.assertEqual((log.changes["line_id"], Decimal(log.changes["before"]["amount"]), Decimal(log.changes["after"]["amount"])), (line.id, Decimal(3000), Decimal(2000)))
        # 会計しても値引き後のバックのまま
        services.confirm_checkout(self.store, self.user, self.v["id"], {"payments": [{"method": "cash", "amount": r.json()["quote"]["total"]}]})
        self.assertEqual(self.backs(line.id), {self.cast1.id: Decimal(200)})

    def test_back_confirmed_at_order_is_reversed_with_a_record(self):
        rule = self.percent_rule(Decimal(10))
        rule.confirm_timing = "order"  # 注文した時点で確定するバック
        rule.save()
        line = self.order()
        self.assertEqual(self.discount(line, 500).status_code, 200)
        # 確定済みは打ち消しの記録（マイナス）を残し、値引き後の金額で付け直す → 合計は値引き後の分だけ
        rows = sorted(int(b.amount) for b in BackEntry.objects.filter(order_line=line))
        self.assertEqual(rows, [-150, 100, 150])
        self.assertEqual(self.backs(line.id), {self.cast1.id: Decimal(100)})

    def test_change_and_remove_use_the_price_at_order_time(self):
        line = self.order()
        # マスタの売値をあとから変えても、値引きのもとは注文した時点の売値（1,500 円）
        self.drink.price = Decimal(2000)
        self.drink.save()
        self.assertEqual(self.discount(line, 500).status_code, 200)
        self.assertEqual(self.discount(line, 300, reason="常連割引").status_code, 200)
        line.refresh_from_db()
        self.assertEqual((line.unit_price, line.unit_discount, line.discount_reason), (Decimal(1200), Decimal(300), "常連割引"))
        r = self.discount(line, 1501)
        self.assertEqual(r.status_code, 400)
        self.assertIn("売値（1,500円）まで", r.json()["error"]["message"])
        # 0 で値引きを外す（理由は要らない）
        r = self.discount(line, 0, reason="")
        self.assertEqual(r.status_code, 200, r.content)
        line.refresh_from_db()
        self.assertEqual((line.unit_price, line.unit_discount, line.amount, line.discount_reason), (Decimal(1500), Decimal(0), Decimal(1500), ""))

    def test_already_discounted_order_can_be_changed(self):
        self.percent_rule()
        line = self.order(self.item(self.to(self.cast1), discount=500))  # 注文画面で値引きした明細
        self.assertEqual(self.discount(line, 1500, reason="サービス").status_code, 200)  # 無料にする
        line.refresh_from_db()
        self.assertEqual((line.unit_price, line.amount), (Decimal(0), Decimal(0)))
        self.assertEqual(self.backs(line.id), {self.cast1.id: Decimal(0)})

    def test_fixed_back_per_item_does_not_change(self):
        BackRule.objects.create(store=self.store, name="キャストドリンク 1 杯", target_type="product", product=self.drink,
                                calc_type="fixed", value=Decimal(300), effective_from=PAST)
        line = self.order(self.item(self.to(self.cast1), qty=2))
        self.assertEqual(self.discount(line, 500).status_code, 200)
        self.assertEqual(self.backs(line.id), {self.cast1.id: Decimal(600)})

    def test_bad_requests_change_nothing(self):
        self.percent_rule()
        line = self.order()
        for body, msg in [({"discount": 300, "discount_reason": ""}, "理由"), ({"discount": "abc"}, "数字"), ({"discount": -1}, "0 円以上"), ({}, "外すときは 0")]:
            r = self.c.post(f"/api/visits/{self.v['id']}/lines/{line.id}/discount", body, format="json", **key())
            self.assertEqual(r.status_code, 400, body)
            self.assertIn(msg, r.json()["error"]["message"], body)
        line.refresh_from_db()
        self.assertEqual((line.unit_price, line.unit_discount), (Decimal(1500), Decimal(0)))
        self.assertEqual(self.backs(line.id), {self.cast1.id: Decimal(750)})
        self.assertFalse(BackEntry.objects.filter(order_line=line, status="reversed").exists())

    def test_split_fixed_shares_over_the_discounted_amount_are_refused(self):
        self.percent_rule()
        fixed = lambda e, v: {"employee_id": e.id, "share_type": "fixed", "share_value": v}  # noqa: E731
        line = self.order(self.item([fixed(self.cast1, 600), fixed(self.cast2, 600)]))
        r = self.discount(line, 500)
        self.assertEqual(r.status_code, 400)
        self.assertIn("先に担当を直してください", r.json()["error"]["message"])
        self.assertEqual(self.discount(line, 300).status_code, 200)  # 1,200 円までなら通る

    def test_only_open_unpaid_product_lines(self):
        line = self.order()
        fee = OrderLine.objects.filter(visit_id=self.v["id"]).exclude(line_type="product").first()
        if fee is not None:  # セット料金などの明細は値引きできない（伝票全体の値引きを使う）
            r = self.discount(fee, 100)
            self.assertEqual(r.status_code, 400)
            self.assertIn("注文した商品だけ", r.json()["error"]["message"])
        # 取り消した明細は 404
        other = self.order()
        services.cancel_line(self.store, self.user, self.v["id"], other.id, "入力ミス")
        self.assertEqual(self.discount(other, 100).status_code, 404)
        # 分けて会計した明細は 409
        total = services.quote(line.visit, line_ids=[line.id])[0].total
        services.confirm_checkout(self.store, self.user, self.v["id"], {"line_ids": [line.id], "payments": [{"method": "cash", "amount": str(total)}], "close_visit": False})
        r = self.discount(line, 100)
        self.assertEqual(r.status_code, 409, r.content)
        self.assertIn("会計済み", r.json()["error"]["message"])

    def test_closed_visit_is_refused(self):
        line = self.order()
        total = self.c.get(f"/api/visits/{self.v['id']}").json()["quote"]["total"]
        services.confirm_checkout(self.store, self.user, self.v["id"], {"payments": [{"method": "cash", "amount": total}]})
        self.assertEqual(self.discount(line, 100).status_code, 409)

    def test_same_key_twice_is_one_change(self):
        line = self.order()
        k = key()
        self.assertEqual(self.discount(line, 500, **k).status_code, 200)
        self.assertEqual(self.discount(line, 500, **k).status_code, 200)
        self.assertEqual(AuditLog.objects.filter(action="line.discount").count(), 1)

    def test_other_store_is_refused(self):
        line = self.order()
        other = standard_fixture("s2", company_code="c2")
        oc = client_for(other.users["manager"], other.store)
        # 別の店舗の人が、この店舗の伝票・明細の ID を渡しても 404
        self.assertEqual(self.discount(line, 100, client=oc).status_code, 404)
        # 自分の店舗の伝票の ID に、別の伝票の明細の ID を付けても 404
        r = oc.post("/api/visits", {"table_id": other.tables[0].id, "entries": [{"guest_count": 1, "course_id": other.hourly.id}]}, format="json", **key())
        self.assertEqual(self.discount(line, 100, client=oc, visit_id=r.json()["id"]).status_code, 404)
        # 所属していない店舗の X-Store-Id では 403
        self.assertEqual(self.discount(line, 100, client=client_for(other.users["manager"], self.store)).status_code, 403)
        line.refresh_from_db()
        self.assertEqual(line.unit_discount, Decimal(0))

    def test_cast_login_cannot_discount(self):
        line = self.order()
        r = self.discount(line, 100, client=client_for(self.fx.users["cast"], self.store))
        self.assertEqual(r.status_code, 403)
