"""
店舗での役割「オーナー」（従業員の配属）。どの会社でも選べて、
- 出勤・退勤を記録しない（一覧に出さない・出勤を受け付けない）
- ドリンクや指名を付けても、その人にバックは付かない（お客様への料金は変わらない）
- ログインの店舗権限は店舗管理者と同じ（会社オーナーの権限にはならない）
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase

from apps.core.business_date import business_date_now
from apps.core.models import StoreMembership
from apps.core.permissions import CAP_COMPANY_MANAGE, resolve_store_access
from apps.core.testing import PASSWORD, add_employee, add_user, client_for, make_store, standard_fixture
from apps.sales import services
from apps.sales.models import OrderLine
from apps.staff.models import BackEntry, BackRule, EmployeeStoreAssignment, Shift

PAST = date(2020, 1, 1)


def key():
    return {"HTTP_IDEMPOTENCY_KEY": str(uuid.uuid4())}


class OwnerBase(APITestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.store = self.fx.store
        self.user = self.fx.users["manager"]
        self.manager = client_for(self.user, self.store)
        self.owner = add_employee(self.fx, "owner1", role="owner", wage=None)
        self.cast1 = self.fx.employees["cast1"]
        self.cast2 = self.fx.employees["cast2"]
        self.p = self.fx.products

    def set_role(self, emp, role, client=None):
        return (client or self.manager).put(f"/api/staff/employees/{emp.id}/assignment", {"role": role, "is_active": True}, format="json")


class OwnerRoleChoiceTests(OwnerBase):
    def test_owner_can_be_chosen_when_adding_an_employee(self):
        r = self.manager.post("/api/staff/employees", {"display_name": "社長", "full_name": "社長 太郎", "role": "owner"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["this_store_role"], "owner")
        self.assertEqual(r.json()["assignments"][0]["role"], "owner")

    def test_role_can_be_changed_to_owner_and_back(self):
        r = self.set_role(self.cast2, "owner")
        self.assertEqual((r.status_code, r.json()["this_store_role"]), (200, "owner"))
        r = self.set_role(self.cast2, "cast")
        self.assertEqual((r.status_code, r.json()["this_store_role"]), (200, "cast"))

    def test_unknown_role_is_rejected(self):
        self.assertEqual(self.set_role(self.cast2, "boss").status_code, 400)
        r = self.manager.post("/api/staff/employees", {"display_name": "x", "full_name": "x", "role": "admin"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_owner_role_works_in_any_company(self):
        """店舗ごと・会社ごとの設定は要らない（別の会社でもそのまま選べる）。"""
        other = standard_fixture("b1", company_code="c2")
        c = client_for(other.users["manager"], other.store)
        r = c.post("/api/staff/employees", {"display_name": "オーナー", "full_name": "別会社 オーナー", "role": "owner"}, format="json")
        self.assertEqual((r.status_code, r.json()["this_store_role"]), (201, "owner"))

    def test_other_company_employee_cannot_be_made_owner(self):
        other = standard_fixture("b1", company_code="c2")
        r = self.set_role(other.employees["cast1"], "owner")
        self.assertEqual(r.status_code, 404)
        self.assertFalse(EmployeeStoreAssignment.objects.filter(employee=other.employees["cast1"], role="owner").exists())


class OwnerLoginTests(OwnerBase):
    """ログインの店舗権限に「owner」は作らない（StoreAccess.role の owner は会社オーナーのこと）。"""

    def test_new_login_of_owner_gets_manager_permission(self):
        r = self.manager.post(f"/api/staff/employees/{self.owner.id}/login-account", {"username": "owner1_login", "password": PASSWORD}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.owner.refresh_from_db()
        sm = StoreMembership.objects.get(user=self.owner.user, store=self.store)
        self.assertEqual((sm.role, sm.is_active), ("manager", True))
        access = resolve_store_access(self.owner.user, self.store.id)
        self.assertEqual(access.role, "manager")
        self.assertNotIn(CAP_COMPANY_MANAGE, access.caps)

    def test_changing_role_to_owner_updates_login_to_manager(self):
        user = self.fx.users["cast"]   # cast1 に紐付いたログイン
        self.assertEqual(StoreMembership.objects.get(user=user, store=self.store).role, "cast")
        self.assertEqual(self.set_role(self.cast1, "owner").status_code, 200)
        self.assertEqual(StoreMembership.objects.get(user=user, store=self.store).role, "manager")
        self.assertFalse(StoreMembership.objects.filter(role="owner").exists())


class OwnerAttendanceTests(OwnerBase):
    def board(self):
        r = self.manager.get("/api/staff/attendance-board")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_owner_is_not_listed_on_the_board(self):
        data = self.board()
        self.assertEqual([r["employee_name"] for r in data["rows"]], ["cast1", "cast2", "staff1"])
        self.assertEqual(data["totals"], {"working": 0, "left": 0, "off": 3})
        self.assertTrue(all(r["can_clock_in"] for r in data["rows"]))

    def test_clock_in_is_rejected(self):
        r = self.manager.post("/api/staff/shifts/clock-in", {"employee_id": self.owner.id}, format="json", **key())
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "owner_no_attendance"))
        self.assertIn("owner1", r.json()["error"]["message"])
        self.assertFalse(Shift.objects.filter(employee=self.owner).exists())

    def test_forgotten_shift_and_manual_shift_are_rejected(self):
        today = business_date_now(self.store)
        r = self.manager.post("/api/staff/attendance-board/shifts", {"employee_id": self.owner.id, "date": (today - timedelta(days=1)).isoformat(),
                                                                      "clock_in_time": "20:00", "clock_out_time": "23:00"}, format="json", **key())
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "owner_no_attendance"))
        now = timezone.now()
        r = self.manager.post("/api/staff/shifts", {"employee_id": self.owner.id, "clock_in": (now - timedelta(hours=3)).isoformat(),
                                                    "clock_out": (now - timedelta(hours=1)).isoformat()}, format="json", **key())
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "owner_no_attendance"))
        self.assertFalse(Shift.objects.filter(employee=self.owner).exists())

    def test_owner_login_cannot_clock_in_self(self):
        add_user(self.fx, "owner_login", store_role="manager", employee=self.owner)
        c = client_for(self.fx.users["owner_login"], self.store)
        r = c.post("/api/staff/shifts/clock-in", {}, format="json", **key())
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "owner_no_attendance"))

    def test_shift_left_open_before_the_role_change_can_be_closed(self):
        """役割を変える前に出勤のままだった勤務は、一覧に出て退勤にできる（出勤・登録のボタンは出さない）。"""
        self.assertEqual(self.manager.post("/api/staff/shifts/clock-in", {"employee_id": self.cast2.id}, format="json", **key()).status_code, 201)
        self.assertEqual(self.set_role(self.cast2, "owner").status_code, 200)
        row = next(r for r in self.board()["rows"] if r["employee_name"] == "cast2")
        self.assertEqual((row["role"], row["status"], row["can_clock_in"]), ("owner", "working", False))
        r = self.manager.post(f"/api/staff/shifts/{row['open_shift_id']}/clock-out", {}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        row = next(r for r in self.board()["rows"] if r["employee_name"] == "cast2")
        self.assertEqual((row["status"], row["can_clock_in"]), ("left", False))
        # もう一度の出勤は受け付けない
        r = self.manager.post("/api/staff/shifts/clock-in", {"employee_id": self.cast2.id}, format="json", **key())
        self.assertEqual(r.status_code, 409)

    def test_employee_list_has_no_shift_status_for_owner(self):
        """担当を選ぶ画面で「未出勤」と出さない（出勤していなくても選べる）。"""
        rows = {r["display_name"]: r for r in self.manager.get("/api/staff/employees?active=1").json()}
        self.assertEqual((rows["owner1"]["this_store_role"], rows["owner1"]["shift_status"], rows["owner1"]["shift_since"]), ("owner", None, None))
        self.assertEqual(rows["cast1"]["shift_status"], "off")

    def test_owner_is_not_listed_in_daily_payouts(self):
        names = [r["employee_name"] for r in self.manager.get("/api/staff/daily-payouts?view=names").json()["rows"]]
        self.assertNotIn("owner1", names)
        self.assertIn("cast1", names)
        self.assertEqual(self.manager.get(f"/api/staff/daily-payouts?employee={self.owner.id}").status_code, 404)


class OwnerBackTests(OwnerBase):
    def rule(self, **kw):
        base = dict(store=self.store, name="r", calc_type="percent", value=Decimal(50), effective_from=PAST)
        base.update(kw)
        return BackRule.objects.create(**base)

    def visit(self, fx=None, user=None):
        fx = fx or self.fx
        return services.open_visit(fx.store, user or self.user, {"table_id": fx.tables[0].id, "entries": [{"guest_count": 1, "course_id": fx.hourly.id}]})

    def drink(self, visit, targets):
        return services.add_product_line(self.store, self.user, visit.id, {"product_id": self.p["cast_drink"].id, "quantity": 1, "back_targets": targets})

    def checkout(self, v):
        totals, _ = services.quote(v)
        return services.confirm_checkout(self.store, self.user, v.id, {"payments": [{"method": "cash", "amount": str(totals.total)}]})

    def test_drink_for_owner_is_charged_but_makes_no_back(self):
        self.rule(target_type="category_kind", category_kind="cast_drink")
        v = self.visit()
        before, _ = services.quote(v)
        line = self.drink(v, [{"employee_id": self.owner.id}])
        # お客様への料金はそのまま付く
        self.assertEqual(line.amount, Decimal("1500"))
        after, _ = services.quote(v)
        self.assertGreater(after.total, before.total)
        # 誰に付けたか（担当）は残るが、バックは作らない
        self.assertEqual([t.employee_id for t in line.back_targets.all()], [self.owner.id])
        self.assertFalse(BackEntry.objects.filter(order_line=line).exists())
        # キャストに付けた分は、これまでどおり付く
        other = self.drink(v, [{"employee_id": self.cast1.id}])
        self.assertEqual([(e.employee_id, e.amount) for e in BackEntry.objects.filter(order_line=other)], [(self.cast1.id, Decimal("750"))])

    def test_personal_rule_of_owner_is_not_used(self):
        self.rule(target_type="category_kind", category_kind="cast_drink", value=Decimal(80), employee=self.owner)
        line = self.drink(self.visit(), [{"employee_id": self.owner.id}])
        self.assertFalse(BackEntry.objects.filter(order_line=line).exists())

    def test_split_with_owner_gives_cast_only_their_share(self):
        self.rule(target_type="category_kind", category_kind="cast_drink")
        line = self.drink(self.visit(), [{"employee_id": self.owner.id, "share_value": 50}, {"employee_id": self.cast1.id, "share_value": 50}])
        entries = list(BackEntry.objects.filter(order_line=line))
        self.assertEqual([(e.employee_id, e.share_percent, e.amount) for e in entries], [(self.cast1.id, Decimal("50"), Decimal("375"))])

    def test_nomination_of_owner_charges_fee_without_back(self):
        self.rule(target_type="nomination", calc_type="fixed", value=Decimal(500))
        v = self.visit()
        line = services.add_fee_line(self.store, self.user, v.id, "nomination", {"employee_id": self.owner.id})
        self.assertEqual(line.amount, Decimal("1000"))
        self.assertFalse(BackEntry.objects.filter(order_line=line).exists())

    def test_checkout_makes_no_back_for_owner(self):
        """会計の確定でも作らない（明細のバック・会計の%のバックの両方）。同じ会計のキャストの取り分は増えない。"""
        self.rule(target_type="category_kind", category_kind="cast_drink")
        self.rule(target_type="nomination_subtotal", value=Decimal(10), split_mode="equal")
        v = self.visit()
        self.drink(v, [{"employee_id": self.owner.id}])
        services.add_fee_line(self.store, self.user, v.id, "nomination", {"employee_id": self.owner.id})
        services.add_fee_line(self.store, self.user, v.id, "nomination", {"employee_id": self.cast1.id})
        co = self.checkout(v)
        self.assertFalse(BackEntry.objects.filter(employee=self.owner).exists())
        entries = list(BackEntry.objects.filter(checkout=co, kind="yobi_subtotal"))
        self.assertEqual([e.employee_id for e in entries], [self.cast1.id])
        # 2 人で均等に割った半分が基準額（オーナーの分は店に残る）
        self.assertEqual(entries[0].basis_amount * 2, co.subtotal)
        self.assertEqual(entries[0].amount, (co.subtotal / 2 * Decimal("0.10")).quantize(Decimal("1")))

    def test_only_owner_nominated_makes_no_subtotal_back(self):
        self.rule(target_type="nomination_subtotal", value=Decimal(10))
        v = self.visit()
        services.add_fee_line(self.store, self.user, v.id, "nomination", {"employee_id": self.owner.id})
        co = self.checkout(v)
        self.assertFalse(BackEntry.objects.filter(checkout=co).exists())

    def test_backs_from_before_the_role_change_are_kept(self):
        """役割をオーナーに変えても、それまでに付いたバックは書き換えない。変えたあとの注文から付かなくなる。"""
        self.rule(target_type="category_kind", category_kind="cast_drink")
        v = self.visit()
        first = self.drink(v, [{"employee_id": self.cast2.id}])
        self.assertEqual(self.set_role(self.cast2, "owner").status_code, 200)
        second = self.drink(v, [{"employee_id": self.cast2.id}])
        self.assertEqual([e.amount for e in BackEntry.objects.filter(order_line=first)], [Decimal("750")])
        self.assertFalse(BackEntry.objects.filter(order_line=second).exists())
        self.checkout(v)
        self.assertEqual([(e.status, e.amount) for e in BackEntry.objects.filter(employee=self.cast2)], [("confirmed", Decimal("750"))])

    def test_changing_the_person_on_a_line_to_owner_removes_the_back(self):
        self.rule(target_type="category_kind", category_kind="cast_drink")
        v = self.visit()
        line = self.drink(v, [{"employee_id": self.cast1.id}])
        services.set_back_targets(self.store, self.user, v.id, line.id, [{"employee_id": self.owner.id}])
        self.assertEqual([e.status for e in BackEntry.objects.filter(order_line=line)], ["reversed"])
        self.assertEqual(OrderLine.objects.get(pk=line.pk).amount, Decimal("1500"))

    def test_role_is_per_store(self):
        """この店舗ではオーナー、同じ会社の別の店舗ではキャスト、という人は、別の店舗ではこれまでどおりバックが付き、出勤もできる。"""
        other = make_store("s2", company=self.fx.company)
        boss = add_user(other, "manager2", store_role="manager")
        EmployeeStoreAssignment.objects.create(employee=self.owner, store=other.store, role="cast")
        BackRule.objects.create(store=other.store, name="r", target_type="category_kind", category_kind="cast_drink", calc_type="percent",
                                value=Decimal(50), effective_from=PAST)
        v = self.visit(other, boss)
        line = services.add_product_line(other.store, boss, v.id, {"product_id": other.products["cast_drink"].id, "quantity": 1,
                                                                   "back_targets": [{"employee_id": self.owner.id}]})
        self.assertEqual([(e.employee_id, e.amount) for e in BackEntry.objects.filter(order_line=line)], [(self.owner.id, Decimal("750"))])
        c = client_for(boss, other.store)
        self.assertEqual(c.post("/api/staff/shifts/clock-in", {"employee_id": self.owner.id}, format="json", **key()).status_code, 201)
        self.assertIn("owner1", [r["employee_name"] for r in c.get("/api/staff/attendance-board").json()["rows"]])
