"""会計のあとに、付け忘れた呼び・同伴などを付ける（お客様の会計は変えず、キャストのバックと集計にだけ入れる）。"""
from __future__ import annotations

import uuid
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.analytics.reports import report_settings, slip_summary, visits_for_reports
from apps.cash.models import BusinessDay
from apps.cash.services import day_summary
from apps.core.models import AuditLog
from apps.core.testing import client_for, make_store, standard_fixture
from apps.sales import services
from apps.sales.models import Checkout, OrderLine, Receivable
from apps.staff.models import BackEntry, BackRule, EmployeePayment

PAST = timezone.localdate().replace(year=2020)
D = Decimal


def key():
    return {"HTTP_IDEMPOTENCY_KEY": str(uuid.uuid4())}


class Base(APITestCase):
    def setUp(self):
        # テスト用の料金（1 時間 2,500 円・1 人単位、呼び 500・同伴 2,000）。本番の値ではない
        self.fx = standard_fixture(yobi_fee=D(500))
        self.store = self.fx.store
        self.user = self.fx.users["manager"]
        self.c = client_for(self.user, self.store)
        self.cast1 = self.fx.employees["cast1"]
        self.cast2 = self.fx.employees["cast2"]

    def rule(self, target, value, calc="percent", **kw):
        return BackRule.objects.create(store=self.store, name=target, target_type=target, calc_type=calc, value=D(value), effective_from=PAST, **kw)

    def pay(self, guests=2, fees=(), method="cash", store=None):
        """入店 → 指名など → 全額会計。会計を返す。"""
        store = store or self.store
        v = services.open_visit(store, self.user, {"table_id": self.fx.tables[0].id, "entries": [{"guest_count": guests, "course_id": self.fx.hourly.id}]})
        for kind, emp in fees:
            services.add_fee_line(store, self.user, v.id, kind, {"employee_id": emp.id})
        total = str(services.quote(v)[0].total)
        p = {"method": method, "amount": total}
        if method == "cash":
            p["tendered"] = total
        if method == "receivable":
            p["debtor_name"] = "山田"
        return services.confirm_checkout(store, self.user, v.id, {"payments": [p]})

    def add(self, co, kind, emp, client=None, **kw):
        return (client or self.c).post(f"/api/checkouts/{co.id}/fee-lines", {"kind": kind, "employee_id": emp.id}, format="json", **(kw or key()))

    def remove(self, co, line_id):
        return self.c.post(f"/api/checkouts/{co.id}/fee-lines/{line_id}/cancel", {}, format="json", **key())

    def backs(self, **kw):
        """{(種類, 従業員 ID): その合計}。打ち消し合って 0 になったものは出さない"""
        rows = BackEntry.objects.filter(store=self.store, status="confirmed", **kw).values("kind", "employee_id").annotate(s=Sum("amount"))
        return {(r["kind"], r["employee_id"]): r["s"] for r in rows if r["s"]}


class AddAfterCheckoutTests(Base):
    def test_yobi_adds_back_but_never_changes_the_bill(self):
        self.rule("yobi", 300, calc="fixed")
        self.rule("yobi_subtotal", 10)
        co = self.pay()
        day = BusinessDay.objects.get(store=self.store, status="open")
        before = {f.name: getattr(co, f.name) for f in Checkout._meta.concrete_fields if f.name != "updated_at"}
        cash_before = day_summary(day)
        r = self.add(co, "yobi", self.cast1)
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual([(l["kind"], l["casts"], l["after_checkout"]) for l in body["lines"]], [("yobi", ["cast1"], True)])
        self.assertEqual((body["editable"], body["already_paid"]), (True, []))
        # 会計・支払い・レジの集計はそのまま
        co = Checkout.objects.get(pk=co.pk)
        self.assertEqual({f.name: getattr(co, f.name) for f in Checkout._meta.concrete_fields if f.name != "updated_at"}, before)
        self.assertEqual(co.payments.get().amount, D(5000))
        self.assertEqual(day_summary(day), cash_before)
        self.assertEqual(co.visit.status, "closed")
        line = OrderLine.objects.get(id=body["line_id"])
        self.assertEqual((line.name, line.unit_price, line.amount, line.uncharged_fee, line.checkout_id), ("呼び（cast1）", D(0), D(0), D(500), co.id))
        # バックは会計の前に付けたときと同じ（1 回 300 円 ＋ 会計の小計 5,000 円の 10%）
        self.assertEqual(self.backs(), {("yobi", self.cast1.id): D(300), ("yobi_subtotal", self.cast1.id): D(500)})
        self.assertEqual(set(BackEntry.objects.values_list("business_date", "checkout_id")), {(co.business_date, co.id)})
        log = AuditLog.objects.get(action="checkout.fee.add", target_id=str(co.id))
        self.assertEqual((log.changes["name"], log.changes["back_changed"]), ("呼び（cast1）", ["cast1"]))

    def test_douhan_too_and_counts_in_reports(self):
        self.rule("douhan_subtotal", 5)
        co = self.pay(fees=[("yobi", self.cast1)])
        self.assertEqual(self.add(co, "douhan", self.cast2).status_code, 201)
        self.assertEqual(self.backs(), {("douhan_subtotal", self.cast2.id): D(275)})  # 小計 5,500 × 5%
        v = visits_for_reports(self.store, co.business_date, co.business_date).get(id=co.visit_id)
        s = slip_summary(v, report_settings(self.store))
        self.assertEqual((s["names_by_kind"]["yobi"], s["names_by_kind"]["douhan"], s["total"]), (["cast1"], ["cast2"], D(5500)))
        # 売上・会計履歴の詳細にも「会計のあとに付けた」印つきで出る
        row = next(c for c in self.c.get("/api/sales/history").json()["checkouts"] if c["id"] == co.id)
        self.assertEqual([(l["line_type"], l["uncharged_fee"]) for l in row["lines"] if l["line_type"] in ("yobi", "douhan")], [("yobi", None), ("douhan", "2000.00")])

    def test_same_backs_as_when_added_before_checkout(self):
        """付け忘れて会計のあとに付けても、会計の前に付けたときと同じバックになる（料金 0 円の店）。"""
        self.fx.settings.yobi_fee = self.fx.settings.douhan_fee = D(0)
        self.fx.settings.save()
        for t, v in (("yobi", 300), ("douhan", 200)):
            self.rule(t, v, calc="fixed")
        self.rule("yobi_subtotal", 10)
        self.rule("douhan_subtotal", 5)
        a = self.pay(fees=[("yobi", self.cast1), ("yobi", self.cast2), ("douhan", self.cast1)])
        b = self.pay(fees=[("yobi", self.cast1)])
        self.add(b, "yobi", self.cast2)
        self.add(b, "douhan", self.cast1)
        self.assertEqual(self.backs(checkout=b), self.backs(checkout=a))
        self.assertEqual(self.backs(checkout=b)[("yobi_subtotal", self.cast1.id)], D(250))  # 5,000 を 2 人で割って 10%

    def test_second_cast_shares_with_saved_rate_even_if_rule_changed(self):
        """先に付いていた人の分は、付けたときの率のまま人数で割り直す（あとで変えた率を使わない）。打ち消しも会計の営業日に入る。"""
        rule = self.rule("yobi_subtotal", 10)
        co = self.pay(fees=[("yobi", self.cast1)])  # 小計 5,500 → 550
        self.assertEqual(self.backs(), {("yobi_subtotal", self.cast1.id): D(550)})
        rule.value = D(20)
        rule.save()
        self.assertEqual(self.add(co, "yobi", self.cast2).status_code, 201)
        self.assertEqual(self.backs(), {("yobi_subtotal", self.cast1.id): D(275), ("yobi_subtotal", self.cast2.id): D(550)})
        self.assertEqual(set(BackEntry.objects.values_list("business_date", flat=True)), {co.business_date})

    def test_percent_of_fee_back_uses_the_usual_fee(self):
        self.rule("yobi", 50)
        co = self.pay()
        self.add(co, "yobi", self.cast1)
        entry = BackEntry.objects.get()
        # 呼び 500 円（税込）の 50%。会計の前に付けたときと同じ基準額
        v = services.open_visit(self.store, self.user, {"table_id": self.fx.tables[1].id, "entries": [{"guest_count": 1, "course_id": self.fx.hourly.id}]})
        services.add_fee_line(self.store, self.user, v.id, "yobi", {"employee_id": self.cast2.id})
        usual = BackEntry.objects.get(visit=v)
        self.assertEqual((entry.basis_amount, entry.amount), (usual.basis_amount, usual.amount))
        self.assertGreater(entry.amount, 0)

    def test_receivable_keeps_back_pending_until_collected(self):
        self.rule("yobi", 300, calc="fixed", confirm_timing="payment")
        co = self.pay(method="receivable")
        self.add(co, "yobi", self.cast1)
        self.assertEqual(BackEntry.objects.get().status, "pending")
        rec = Receivable.objects.get(checkout=co)
        services.collect_receivable(self.store, self.user, rec.id, {"amount": str(rec.amount), "method": "cash"})
        self.assertEqual(BackEntry.objects.get().status, "confirmed")

    def test_tells_who_was_already_paid_today(self):
        self.rule("yobi_subtotal", 10)
        co = self.pay()
        EmployeePayment.objects.create(employee=self.cast1, store=self.store, amount=D(1000), paid_at=timezone.now(), business_date=co.business_date, work_date=co.business_date)
        r = self.add(co, "yobi", self.cast1)
        self.assertEqual(r.json()["already_paid"], ["cast1"])
        self.assertNotIn("amount", str(r.json()["lines"]))  # バックの金額は出さない

    def test_receipt_for_customer_stays_as_paid(self):
        co = self.pay()
        self.add(co, "yobi", self.cast1)
        body = str(self.c.get(f"/api/checkouts/{co.id}/print/receipt").json()["slip"]["rows"])
        self.assertNotIn("呼び", body)
        self.assertIn("¥5,000", body)
        # 手書き領収書用の画面の明細にも数えない。集計の伝票の詳細には印つきで出る
        hand = self.c.get(f"/api/checkouts/{co.id}/handwrite").json()
        self.assertEqual({l["line_type"] for l in hand["lines"]}, {"course_set"})
        slip = self.c.get(f"/api/reports/slips/{co.visit_id}").json()
        self.assertEqual([(l["line_type"], l["after_checkout"]) for l in slip["lines"] if l["after_checkout"]], [("yobi", True)])

    def test_replay_does_not_add_twice(self):
        co = self.pay()
        k = key()
        r1, r2 = self.add(co, "yobi", self.cast1, **k), self.add(co, "yobi", self.cast1, **k)
        self.assertEqual((r1.status_code, r2.status_code), (201, 201))
        self.assertEqual(OrderLine.objects.filter(checkout=co, line_type="yobi").count(), 1)


class RemoveAfterCheckoutTests(Base):
    def test_remove_restores_backs(self):
        self.rule("yobi", 300, calc="fixed")
        self.rule("yobi_subtotal", 10)
        co = self.pay(fees=[("yobi", self.cast1)])
        before = self.backs()
        line_id = self.add(co, "yobi", self.cast2).json()["line_id"]
        self.assertNotEqual(self.backs(), before)
        r = self.remove(co, line_id)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([l["casts"] for l in r.json()["lines"]], [["cast1"]])
        self.assertEqual(self.backs(), before)
        line = OrderLine.objects.get(id=line_id)
        self.assertEqual((line.status, line.checkout_id, line.cancelled_by_id), ("cancelled", None, self.user.id))
        self.assertTrue(AuditLog.objects.filter(action="checkout.fee.cancel", target_id=str(co.id)).exists())
        self.assertEqual(self.remove(co, line_id).status_code, 404)

    def test_charged_line_cannot_be_removed(self):
        co = self.pay(fees=[("yobi", self.cast1)])
        r = self.remove(co, OrderLine.objects.get(checkout=co, line_type="yobi").id)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "line_checked_out"))
        self.assertEqual(OrderLine.objects.get(checkout=co, line_type="yobi").status, "active")


class CheckoutCancelTests(Base):
    """会計のあとに付けたあとで、会計を取り消したとき。"""

    def setUp(self):
        super().setUp()
        self.rule("yobi", 300, calc="fixed")
        self.rule("yobi_subtotal", 10)
        self.co = self.pay(fees=[("yobi", self.cast1)])
        self.add(self.co, "yobi", self.cast2)
        self.expected = self.backs()

    def test_redo_and_checkout_again_gives_same_backs(self):
        visit_id, total = self.co.visit_id, self.co.total
        services.delete_checkout(self.store, self.user, self.co.id)
        self.assertEqual(self.backs(), {})
        visit = services.Visit.objects.get(id=visit_id)
        self.assertEqual(services.quote(visit)[0].total, total)  # お客様の金額は変わらない
        services.confirm_checkout(self.store, self.user, visit_id, {"payments": [{"method": "cash", "amount": str(total), "tendered": str(total)}]})
        self.assertEqual(self.backs(), self.expected)

    def test_full_refund_keeps_backs(self):
        services.cancel_checkout_full(self.store, self.user, self.co.id)
        self.assertEqual(self.backs(), self.expected)

    def test_void_reverses_all(self):
        services.void_checkout(self.store, self.user, self.co.id, "テスト")
        self.assertEqual(self.backs(), {})


class RefusedTests(Base):
    def assert_refused(self, r, status, code=None):
        self.assertEqual(r.status_code, status, r.content)
        if code:
            self.assertEqual(r.json()["error"]["code"], code)
        self.assertFalse(OrderLine.objects.filter(uncharged_fee__isnull=False).exists())
        self.assertFalse(BackEntry.objects.exists())

    def test_closed_day_and_voided_checkout(self):
        co = self.pay()
        BusinessDay.objects.filter(store=self.store).update(status="closed")
        self.assert_refused(self.add(co, "yobi", self.cast1), 409, "day_closed")
        self.assertFalse(self.c.get(f"/api/checkouts/{co.id}/fee-lines").json()["editable"])
        BusinessDay.objects.filter(store=self.store).update(status="open")
        self.assertTrue(self.c.get(f"/api/checkouts/{co.id}/fee-lines").json()["editable"])
        Checkout.objects.filter(id=co.id).update(status="voided")
        self.assert_refused(self.add(co, "yobi", self.cast1), 409, "already_voided")

    def test_remove_refused_after_close(self):
        co = self.pay()
        line_id = self.add(co, "yobi", self.cast1).json()["line_id"]
        BusinessDay.objects.filter(store=self.store).update(status="closed")
        self.assertEqual(self.remove(co, line_id).status_code, 409)
        self.assertEqual(OrderLine.objects.get(id=line_id).status, "active")

    def test_unused_kind_unset_fee_bad_kind_and_no_cast(self):
        co = self.pay()
        self.assert_refused(self.add(co, "product", self.cast1), 400)
        self.assert_refused(self.add(co, "seat_move", self.cast1), 409, "designation_disabled")
        self.assert_refused(self.c.post(f"/api/checkouts/{co.id}/fee-lines", {"kind": "yobi"}, format="json", **key()), 400)
        self.fx.settings.yobi_fee = None
        self.fx.settings.save()
        self.assert_refused(self.add(co, "yobi", self.cast1), 409, "fee_unset")

    def test_other_store_and_other_company_are_refused(self):
        co = self.pay()
        other = make_store("s2", company=self.fx.company)
        oc = client_for(self.fx.users["owner"], other.store)
        # 別の店舗からは、この会計に付けられない・見えない
        self.assert_refused(self.add(co, "yobi", self.cast1, client=oc), 404)
        self.assertEqual(oc.get(f"/api/checkouts/{co.id}/fee-lines").status_code, 404)
        # 別の会社の従業員は付けられない
        fx2 = standard_fixture("s3", company_code="c2")
        self.assert_refused(self.add(co, "yobi", fx2.employees["cast1"]), 400)
        # 付けたあとも、別の店舗からは外せない
        line_id = self.add(co, "yobi", self.cast1).json()["line_id"]
        self.assertEqual(oc.post(f"/api/checkouts/{co.id}/fee-lines/{line_id}/cancel", {}, format="json", **key()).status_code, 404)
        self.assertEqual(OrderLine.objects.get(id=line_id).status, "active")
