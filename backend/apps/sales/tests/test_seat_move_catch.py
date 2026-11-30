"""
席移動・キャッチ: 卓詳細で名前を選んでその子に付ける項目。
- 「使う」と料金は店舗設定（初めは使わない・料金 0）、バックは「指名・同伴」の一覧（会計の%など）。
- 会計の%は種類ごとに別のバックとして、ほかのバック（本指名のある会計など）に上乗せで付く。
- 別店舗の従業員は付けられない。取り消した明細にはバックは付かない。報酬の集計に「席移動バック」「キャッチバック」で出る。
"""
from __future__ import annotations

import uuid
from decimal import Decimal

from rest_framework.test import APITestCase

from apps.core.money import round_yen
from apps.core.models import TermOverride
from apps.core.testing import client_for, standard_fixture
from apps.sales import services
from apps.sales.models import OrderLine
from apps.staff.models import BackEntry

D = Decimal
BACKS = "/api/staff/designation-backs"
# 会計の%（テスト用の値。実際の率は店舗が「指名・同伴」の設定で決める）
RATE = D(15)


def key():
    return {"HTTP_IDEMPOTENCY_KEY": str(uuid.uuid4())}


class SeatMoveCatchTests(APITestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.store = self.fx.store
        self.manager = self.fx.users["manager"]
        self.owner = client_for(self.fx.users["owner"], self.store)
        self.floor = client_for(self.manager, self.store)
        self.cast1 = self.fx.employees["cast1"]
        self.cast2 = self.fx.employees["cast2"]

    # --- helpers -------------------------------------------------------------------------
    def enable(self, **fields):
        body = {"seat_move_enabled": True, "catch_enabled": True, **fields}
        r = self.owner.put("/api/store/settings", body, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def set_backs(self, backs):
        r = self.owner.put(BACKS, {"backs": backs}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        return {row["target"]: row for row in r.json()["backs"]}

    def visit(self, table=0):
        return services.open_visit(self.store, self.manager, {"table_id": self.fx.tables[table].id, "entries": [{"guest_count": 2, "course_id": self.fx.hourly.id}]})

    def add(self, v, kind, emp, client=None):
        return (client or self.floor).post(f"/api/visits/{v.id}/lines/batch", {"items": [{"kind": kind, "employee_id": emp.id, "quantity": 1}]}, format="json", **key())

    def pay(self, v):
        total = services.quote(v)[0].total
        return services.confirm_checkout(self.store, self.manager, v.id, {"payments": [{"method": "card", "amount": str(total)}]})

    # --- settings ------------------------------------------------------------------------
    def test_off_by_default_and_listed_in_settings(self):
        st = self.owner.get("/api/store/settings").json()
        self.assertEqual((st["seat_move_enabled"], st["catch_enabled"]), (False, False))
        self.assertEqual((D(st["seat_move_fee"]), D(st["catch_fee"])), (D(0), D(0)))
        rows = {row["target"]: row for row in self.owner.get(BACKS).json()["backs"]}
        for t in ("seat_move", "catch", "seat_move_subtotal", "catch_subtotal"):
            self.assertEqual((rows[t]["mode"], rows[t]["enabled"]), ("none", False))
        terms = {t["key"]: t["label"] for t in self.owner.get("/api/store/terms").json()["terms"]}
        self.assertEqual((terms["seat_move"], terms["catch"]), ("席移動", "キャッチ"))

    def test_unused_kind_is_rejected(self):
        v = self.visit()
        r = self.add(v, "catch", self.cast1)
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(r.json()["error"]["code"], "designation_disabled")
        self.assertFalse(OrderLine.objects.filter(visit=v, line_type="catch").exists())

    def test_per_cast_is_not_allowed(self):
        r = self.owner.put(BACKS, {"backs": [{"target": "catch_subtotal", "mode": "per_cast"}]}, format="json")
        self.assertEqual(r.status_code, 400, r.content)

    # --- line and back -------------------------------------------------------------------
    def test_catch_back_is_percent_of_bill_on_top_of_other_backs(self):
        self.enable()
        rows = self.set_backs([
            {"target": "catch_subtotal", "mode": "percent", "value": str(RATE)},
            {"target": "nomination_subtotal", "mode": "percent", "value": "10"},
        ])
        self.assertEqual((rows["catch_subtotal"]["mode"], D(rows["catch_subtotal"]["value"]), rows["catch_subtotal"]["enabled"]), ("percent", RATE, True))
        v = self.visit()
        r = self.add(v, "catch", self.cast1)
        self.assertEqual(r.status_code, 201, r.content)
        line = OrderLine.objects.get(visit=v, line_type="catch")
        self.assertEqual((line.amount, line.name), (D(0), f"キャッチ（{self.cast1.display_name}）"))   # お客様の料金なし（料金 0）
        self.assertEqual([t.employee_id for t in line.back_targets.all()], [self.cast1.id])
        services.add_fee_line(self.store, self.manager, v.id, "nomination", {"employee_id": self.cast1.id})
        co = self.pay(v)
        base = D(co.subtotal) - D(co.discount_total)
        catch = BackEntry.objects.get(checkout=co, kind="catch_subtotal")
        self.assertEqual((catch.employee_id, catch.basis_amount, catch.amount), (self.cast1.id, base, round_yen(base * RATE / 100, "floor")))
        # 本指名のある会計のバックも別に付く（上乗せ）
        self.assertEqual(BackEntry.objects.get(checkout=co, kind="yobi_subtotal").amount, round_yen(base * 10 / 100, "floor"))

    def test_seat_move_with_fee_and_back(self):
        self.enable(seat_move_fee="500")
        self.set_backs([{"target": "seat_move_subtotal", "mode": "percent", "value": str(RATE)}])
        v = self.visit()
        self.assertEqual(self.add(v, "seat_move", self.cast2).status_code, 201)
        line = OrderLine.objects.get(visit=v, line_type="seat_move")
        self.assertEqual((line.amount, line.name), (D(500), f"席移動（{self.cast2.display_name}）"))
        co = self.pay(v)
        self.assertEqual(D(co.subtotal), D(5500))                                       # セット 2,500 × 2 ＋ 席移動 500
        e = BackEntry.objects.get(checkout=co, kind="seat_move_subtotal")
        self.assertEqual((e.employee_id, e.amount), (self.cast2.id, round_yen(D(5500) * RATE / 100, "floor")))
        self.assertFalse(BackEntry.objects.filter(checkout=co, kind="catch_subtotal").exists())

    def test_two_casts_split_by_store_setting(self):
        self.enable()
        self.set_backs([{"target": "catch_subtotal", "mode": "percent", "value": str(RATE), "split_mode": "full_each"}])
        v = self.visit()
        self.add(v, "catch", self.cast1)
        self.add(v, "catch", self.cast2)
        co = self.pay(v)
        amounts = sorted(BackEntry.objects.filter(checkout=co, kind="catch_subtotal").values_list("employee_id", "amount"))
        full = round_yen(D(5000) * RATE / 100, "floor")
        self.assertEqual(amounts, sorted([(self.cast1.id, full), (self.cast2.id, full)]))

    def test_cancelled_line_gets_no_back(self):
        self.enable()
        self.set_backs([{"target": "catch_subtotal", "mode": "percent", "value": str(RATE)}])
        v = self.visit()
        self.add(v, "catch", self.cast1)
        line = OrderLine.objects.get(visit=v, line_type="catch")
        r = self.floor.post(f"/api/visits/{v.id}/lines/cancel-batch", {"line_ids": [line.id], "reason": "入力ミス"}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        co = self.pay(v)
        self.assertFalse(BackEntry.objects.filter(checkout=co, kind="catch_subtotal").exists())

    def test_renamed_term_is_used_for_the_line(self):
        self.enable()
        TermOverride.objects.create(store=self.store, key="seat_move", label="席替え")
        v = self.visit()
        self.add(v, "seat_move", self.cast1)
        self.assertEqual(OrderLine.objects.get(visit=v, line_type="seat_move").name, f"席替え（{self.cast1.display_name}）")

    # --- other store ---------------------------------------------------------------------
    def test_employee_of_other_store_is_rejected(self):
        self.enable()
        other = standard_fixture("s2", "c2")
        v = self.visit()
        r = self.add(v, "catch", other.employees["cast1"])
        self.assertIn(r.status_code, (400, 404), r.content)
        self.assertFalse(OrderLine.objects.filter(visit=v, line_type="catch").exists())

    def test_visit_of_other_store_is_rejected(self):
        other = standard_fixture("s2", "c2", seat_move_enabled=True, catch_enabled=True)
        ov = services.open_visit(other.store, other.users["manager"], {"table_id": other.tables[0].id, "entries": [{"guest_count": 1, "course_id": other.hourly.id}]})
        r = self.add(ov, "catch", other.employees["cast1"])                              # 自店の X-Store-Id で別会社の伝票
        self.assertIn(r.status_code, (403, 404), r.content)
        self.assertFalse(OrderLine.objects.filter(visit=ov, line_type="catch").exists())

    # --- report --------------------------------------------------------------------------
    def test_pay_report_shows_catch_and_seat_move_backs(self):
        self.enable()
        self.set_backs([
            {"target": "catch_subtotal", "mode": "percent", "value": str(RATE)},
            {"target": "seat_move_subtotal", "mode": "percent", "value": str(RATE)},
        ])
        v = self.visit()
        self.add(v, "catch", self.cast1)
        self.add(v, "seat_move", self.cast1)
        co = self.pay(v)
        month = f"{co.business_date.year}-{co.business_date.month:02d}"
        r = self.owner.get("/api/reports/cast", {"month": month})
        self.assertEqual(r.status_code, 200, r.content)
        row = [x for x in r.json()["rows"] if x["employee_id"] == self.cast1.id][0]
        each = round_yen(D(5000) * RATE / 100, "floor")
        self.assertEqual((D(row["back_catch"]), D(row["back_seat_move"])), (each, each))
        self.assertEqual(D(row["back_total"]), each * 2)
        self.assertEqual(D(row["back_other"]), D(0))
        csv = self.owner.get("/api/reports/people-cast.csv", {"month": month})
        self.assertEqual(csv.status_code, 200)
        head = csv.content.decode("utf-8-sig").splitlines()[0]
        self.assertIn("キャッチバック", head)
        self.assertIn("席移動バック", head)
