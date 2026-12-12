"""セット構成の削除。伝票で使っていないセットだけ消せる。使ったセットは消さずに非表示（is_active=false）にする。"""
from __future__ import annotations

import uuid
from decimal import Decimal

from rest_framework.test import APITestCase

from apps.catalog.models import Course, CourseExtensionOption
from apps.core.models import AuditLog
from apps.core.testing import client_for, make_store, standard_fixture
from apps.sales.models import CourseEntry


def key():
    return {"HTTP_IDEMPOTENCY_KEY": str(uuid.uuid4())}


class CourseDeleteTests(APITestCase):
    def setUp(self):
        self.fx = standard_fixture()
        self.store = self.fx.store
        self.manager = client_for(self.fx.users["manager"], self.store)
        self.staff = client_for(self.fx.users["staff"], self.store)
        self.unused = Course.objects.create(store=self.store, name="ボトル制 2時間", price=Decimal(5000), duration_minutes=120,
                                            extension_price=Decimal(4000), extension_minutes=120)
        CourseExtensionOption.objects.create(course=self.unused, minutes=60, price=Decimal(3000), sort_order=0)
        CourseExtensionOption.objects.create(course=self.unused, minutes=120, price=Decimal(4000), sort_order=1)

    def open_visit(self, course):
        r = self.manager.post("/api/visits", {"table_id": self.fx.tables[0].id, "entries": [{"guest_count": 2, "course_id": course.id}]},
                              format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def test_list_tells_which_courses_are_in_use(self):
        self.open_visit(self.fx.hourly)
        rows = {c["id"]: c for c in self.manager.get("/api/store/courses").json()}
        self.assertTrue(rows[self.fx.hourly.id]["in_use"])
        self.assertFalse(rows[self.unused.id]["in_use"])
        # 1 件の取得・変更の結果にも出る
        self.assertTrue(self.manager.get(f"/api/store/courses/{self.fx.hourly.id}").json()["in_use"])
        r = self.manager.patch(f"/api/store/courses/{self.unused.id}", {"price": "5500"}, format="json")
        self.assertEqual((r.status_code, r.json()["in_use"]), (200, False))

    def test_delete_unused_course_removes_it_with_extension_options(self):
        option_ids = list(self.unused.extension_options.values_list("id", flat=True))
        r = self.manager.delete(f"/api/store/courses/{self.unused.id}")
        self.assertEqual(r.status_code, 204, r.content)
        self.assertFalse(Course.objects.filter(id=self.unused.id).exists())
        self.assertFalse(CourseExtensionOption.objects.filter(id__in=option_ids).exists())
        log = AuditLog.objects.filter(action="catalog.course.delete").get()
        self.assertEqual((log.target_type, log.target_id), ("Course", str(self.unused.id)))
        self.assertEqual(log.changes["name"], "ボトル制 2時間")
        self.assertEqual([(o["minutes"], o["price"]) for o in log.changes["extension_options"]], [(60, "3000.00"), (120, "4000.00")])
        # 一覧から消え、入店の候補にも出ない
        self.assertNotIn(self.unused.id, [c["id"] for c in self.manager.get("/api/store/courses").json()])
        self.assertNotIn(self.unused.id, [c["id"] for c in self.staff.get("/api/store/courses?active=1").json()])

    def test_course_used_by_a_slip_is_not_deleted_but_can_be_hidden(self):
        self.open_visit(self.unused)
        r = self.manager.delete(f"/api/store/courses/{self.unused.id}")
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(r.json()["error"]["code"], "course_in_use")
        self.assertIn("非表示にする", r.json()["error"]["message"])
        self.unused.refresh_from_db()
        self.assertTrue(self.unused.is_active)
        self.assertEqual(self.unused.extension_options.count(), 2)
        self.assertFalse(AuditLog.objects.filter(action="catalog.course.delete").exists())
        # 非表示にすると入店の候補から外れ、伝票のセットはそのまま
        r = self.manager.patch(f"/api/store/courses/{self.unused.id}", {"is_active": False}, format="json")
        self.assertEqual((r.status_code, r.json()["is_active"], r.json()["in_use"]), (200, False, True))
        self.assertNotIn(self.unused.id, [c["id"] for c in self.staff.get("/api/store/courses?active=1").json()])
        self.assertEqual(CourseEntry.objects.filter(course=self.unused).count(), 1)
        # 表示に戻せる
        r = self.manager.patch(f"/api/store/courses/{self.unused.id}", {"is_active": True}, format="json")
        self.assertEqual((r.status_code, r.json()["is_active"]), (200, True))
        self.assertIn(self.unused.id, [c["id"] for c in self.staff.get("/api/store/courses?active=1").json()])

    def test_course_set_for_unlimited_change_is_not_deleted(self):
        # make_store は「飲み放題・時間無制限」を店舗設定の「無制限への変更」のセットにしている（伝票では未使用）
        r = self.manager.delete(f"/api/store/courses/{self.fx.unlimited.id}")
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(r.json()["error"]["code"], "course_in_settings")
        self.assertTrue(Course.objects.filter(id=self.fx.unlimited.id).exists())

    def test_needs_catalog_edit(self):
        r = self.staff.delete(f"/api/store/courses/{self.unused.id}")
        self.assertEqual(r.status_code, 403)
        self.assertTrue(Course.objects.filter(id=self.unused.id).exists())

    def test_other_store_course_is_rejected(self):
        other = make_store("s2", company_code="c2")
        spare = Course.objects.create(store=other.store, name="別の店のセット", price=Decimal(3000), duration_minutes=60)
        r = self.manager.delete(f"/api/store/courses/{spare.id}")
        self.assertEqual(r.status_code, 404)
        self.assertTrue(Course.objects.filter(id=spare.id).exists())
        # 別の店舗の ID を X-Store-Id に入れても、所属していなければ通らない
        r = client_for(self.fx.users["manager"], other.store).delete(f"/api/store/courses/{spare.id}")
        self.assertIn(r.status_code, (403, 404))
        self.assertTrue(Course.objects.filter(id=spare.id).exists())
