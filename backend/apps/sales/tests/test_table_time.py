"""
卓の時間。
- 途中合流した人のセットは、卓の時間（最初に入った人の開始〜終了予定）に合わせる（店舗設定 join_time_mode = table。既定）。
  合流した時刻から数える店舗は own。
- セットの開始時刻を 5 分単位などにそろえる（店舗設定 set_time_unit / set_time_rounding。既定の 1 分はそろえない）。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock

from rest_framework.test import APITestCase

from apps.core.business_date import TOKYO, align_to_unit
from apps.core.models import StoreSettings
from apps.core.testing import add_employee, client_for, standard_fixture
from apps.sales.models import CourseEntry, CourseEvent, Visit, VisitGuest


def key():
    return {"HTTP_IDEMPOTENCY_KEY": str(uuid.uuid4())}


def at(hh, mm=0, ss=0, day=20):
    return datetime(2026, 11, day, hh, mm, ss, tzinfo=TOKYO)


class Base(APITestCase):
    """いまは 2026-11-20 22:32:20（営業日 11/20）。"""

    NOW = at(22, 32, 20)

    def setUp(self):
        clock = mock.patch("django.utils.timezone.now", return_value=self.NOW)
        self.now_mock = clock.start()
        self.addCleanup(clock.stop)
        self.fx = standard_fixture()
        self.store = self.fx.store
        self.c = client_for(self.fx.users["manager"], self.store)
        self.set60 = self.fx.hourly      # 2,500 円・60 分・延長 60 分 2,500 円
        self.unlimited = self.fx.unlimited

    def set_now(self, when):
        self.now_mock.return_value = when

    def settings(self, **kw):
        StoreSettings.objects.filter(store=self.store).update(**kw)

    def open(self, course=None, guests=1, with_guests=False):
        body = {"table_id": self.fx.tables[0].id, "entries": [{"course_id": (course or self.set60).id, "guest_count": guests}]}
        if with_guests:
            body["guests"] = [{"entry_index": 0} for _ in range(guests)]
        r = self.c.post("/api/visits", body, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def join(self, v, course=None, guests=1, **extra):
        r = self.c.post(f"/api/visits/{v['id']}/course-entries", {"guest_count": guests, "course_id": (course or self.set60).id, **extra}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def entries(self, v):
        return list(CourseEntry.objects.filter(visit_id=v["id"]).order_by("id"))


class JoinTimeTests(Base):
    def test_joiner_takes_the_table_time(self):
        """22:32 に入った卓に 23:00 に合流しても、合流した人は 22:32〜23:32（人ごとに 1 時間にしない）。料金はセット料金のまま。"""
        v = self.open()
        self.set_now(at(23, 0))
        d = self.join(v)
        first, joined = self.entries(v)
        self.assertEqual((joined.started_at, joined.planned_end_at), (first.started_at, first.planned_end_at))
        self.assertEqual(first.planned_end_at - first.started_at, timedelta(minutes=60))
        self.assertEqual(Decimal(d["quote"]["total"]), Decimal(5000))
        self.assertEqual(d["guest_count"], 2)
        note = CourseEvent.objects.get(course_entry=joined, kind="start").note
        self.assertIn("途中合流 23:00", note)
        self.assertIn("卓の時間 22:32〜23:32 に合わせた", note)

    def test_joiner_follows_the_extended_end(self):
        """卓がもう延長していたら、延長後の終了予定に合わせる（合流した人に延長料金は付けない）。"""
        v = self.open()
        e = v["course_entries"][0]
        r = self.c.post(f"/api/visits/{v['id']}/course-entries/{e['id']}/extend", {}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.set_now(at(23, 50))
        d = self.join(v)
        first, joined = self.entries(v)
        self.assertEqual(first.planned_end_at - first.started_at, timedelta(minutes=120))
        self.assertEqual((joined.started_at, joined.planned_end_at, joined.extension_count), (first.started_at, first.planned_end_at, 0))
        self.assertEqual(Decimal(d["quote"]["total"]), Decimal(2500 + 2500 + 2500))  # セット 2 人 ＋ 最初の人の延長 1 回

    def test_guest_row_keeps_the_real_join_time(self):
        v = self.open(guests=1, with_guests=True)
        self.set_now(at(23, 0))
        self.join(v)
        g1, g2 = VisitGuest.objects.filter(visit_id=v["id"]).order_by("seq")
        first, joined = self.entries(v)
        self.assertEqual(g1.joined_at, first.started_at)
        self.assertEqual(g2.joined_at, at(23, 0))          # 来た時刻は残す
        self.assertEqual(joined.started_at, first.started_at)

    def test_own_mode_counts_from_the_join(self):
        self.settings(join_time_mode="own")
        v = self.open()
        self.set_now(at(23, 0))
        self.join(v)
        first, joined = self.entries(v)
        self.assertEqual((joined.started_at, joined.planned_end_at), (at(23, 0), at(0, 0, day=21)))
        self.assertNotEqual(joined.planned_end_at, first.planned_end_at)
        self.assertEqual(CourseEvent.objects.get(course_entry=joined, kind="start").note, "")

    def test_unlimited_sets_are_not_aligned(self):
        # 合流した人が時間無制限: 終了予定なし・合流した時刻から
        v = self.open()
        self.set_now(at(23, 0))
        self.join(v, course=self.unlimited)
        joined = self.entries(v)[1]
        self.assertEqual((joined.started_at, joined.planned_end_at, joined.is_unlimited), (at(23, 0), None, True))
        # 卓が時間無制限だけ: 合わせる先がないので、合流した時刻から 60 分
        self.c.post(f"/api/visits/{v['id']}/cancel", {"reason": "テスト"}, format="json", **key())
        r = self.c.post("/api/visits", {"table_id": self.fx.tables[1].id, "entries": [{"course_id": self.unlimited.id, "guest_count": 1}]}, format="json", **key())
        v2 = r.json()
        self.set_now(at(23, 30))
        self.join(v2)
        joined2 = self.entries(v2)[1]
        self.assertEqual((joined2.started_at, joined2.planned_end_at), (at(23, 30), at(0, 30, day=21)))

    def test_table_time_is_the_first_started_set(self):
        """合わせる先は、会計前の時間制のセットのうち最初に始まったもの（あとから延長したセットがあっても、最初の人の時間）。"""
        v = self.open()
        self.set_now(at(23, 0))
        self.join(v)
        first, second = self.entries(v)
        # 2 人目だけ延長 → 3 人目は最初の人の時間に合わせる
        self.c.post(f"/api/visits/{v['id']}/course-entries/{second.id}/extend", {}, format="json", **key())
        self.set_now(at(23, 10))
        self.join(v)
        third = self.entries(v)[2]
        first.refresh_from_db()
        self.assertEqual((third.started_at, third.planned_end_at), (first.started_at, first.planned_end_at))

    def test_change_time_moves_the_sets_on_the_same_table_time(self):
        v = self.open()
        self.set_now(at(23, 0))
        self.join(v)
        first, joined = self.entries(v)
        r = self.c.post(f"/api/visits/{v['id']}/course-entries/{first.id}/change-time", {"started_at": at(22, 20).isoformat()}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        first.refresh_from_db()
        joined.refresh_from_db()
        self.assertEqual((first.started_at, first.planned_end_at), (at(22, 20), at(23, 20)))
        self.assertEqual((joined.started_at, joined.planned_end_at), (at(22, 20), at(23, 20)))
        self.assertTrue(CourseEvent.objects.filter(course_entry=joined, kind="change_time").exists())
        self.assertEqual(Visit.objects.get(id=v["id"]).opened_at, at(22, 20))

    def test_change_time_moves_only_one_set_in_own_mode(self):
        self.settings(join_time_mode="own")
        r = self.c.post("/api/visits", {"table_id": self.fx.tables[0].id, "entries": [
            {"course_id": self.set60.id, "guest_count": 1}, {"course_id": self.set60.id, "guest_count": 1}]}, format="json", **key())
        v = r.json()
        a, b = self.entries(v)
        self.set_now(at(23, 0))
        r = self.c.post(f"/api/visits/{v['id']}/course-entries/{a.id}/change-time", {"started_at": at(22, 20).isoformat()}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        b.refresh_from_db()
        self.assertEqual(b.started_at, self.NOW)

    def test_settings_api_validates_the_mode(self):
        owner = client_for(self.fx.users["owner"], self.store)
        self.assertEqual(owner.put("/api/store/settings", {"join_time_mode": "own"}, format="json").status_code, 200)
        self.assertEqual(StoreSettings.objects.get(store=self.store).join_time_mode, "own")
        self.assertEqual(owner.put("/api/store/settings", {"join_time_mode": "each"}, format="json").status_code, 400)
        self.assertEqual(owner.get("/api/store/settings").json()["join_time_mode"], "own")


class SetTimeUnitTests(Base):
    def test_align_to_unit(self):
        self.assertEqual(align_to_unit(at(22, 32, 20), 5, "ceil"), at(22, 35))
        self.assertEqual(align_to_unit(at(22, 32, 20), 5, "floor"), at(22, 30))
        self.assertEqual(align_to_unit(at(22, 30, 40), 5, "ceil"), at(22, 30))      # 秒は切り捨ててからそろえる
        self.assertEqual(align_to_unit(at(23, 58), 15, "ceil"), at(0, 0, day=21))   # 時・日をまたぐ
        self.assertEqual(align_to_unit(at(22, 32, 20), 1, "ceil"), at(22, 32, 20))  # 1 分単位は何もしない

    def test_default_keeps_the_entry_minute(self):
        v = self.open()
        e = self.entries(v)[0]
        self.assertEqual((e.started_at, e.planned_end_at), (self.NOW, self.NOW + timedelta(minutes=60)))

    def test_round_up_to_five_minutes(self):
        """22:32 入店 → 22:35 開始・23:35 終了。経過時間も 22:35 から。"""
        self.settings(set_time_unit=5, set_time_rounding="ceil")
        v = self.open()
        e = self.entries(v)[0]
        self.assertEqual((e.started_at, e.planned_end_at), (at(22, 35), at(23, 35)))
        self.assertEqual(Visit.objects.get(id=v["id"]).opened_at, at(22, 35))

    def test_round_down_to_five_minutes(self):
        self.settings(set_time_unit=5, set_time_rounding="floor")
        v = self.open()
        e = self.entries(v)[0]
        self.assertEqual((e.started_at, e.planned_end_at), (at(22, 30), at(23, 30)))

    def test_join_in_own_mode_is_rounded_too(self):
        self.settings(set_time_unit=5, set_time_rounding="ceil", join_time_mode="own")
        v = self.open()
        self.set_now(at(23, 1, 5))
        self.join(v)
        joined = self.entries(v)[1]
        self.assertEqual((joined.started_at, joined.planned_end_at), (at(23, 5), at(0, 5, day=21)))

    def test_change_time_accepts_the_rounded_start(self):
        """切り上げた開始（いまより少し先）に直せる。単位より先の時刻は今までどおり断る。"""
        self.settings(set_time_unit=5, set_time_rounding="ceil")
        v = self.open()
        e = self.entries(v)[0]
        url = f"/api/visits/{v['id']}/course-entries/{e.id}/change-time"
        self.assertEqual(self.c.post(url, {"started_at": at(22, 30).isoformat()}, format="json", **key()).status_code, 200)
        self.assertEqual(self.c.post(url, {"started_at": at(22, 35).isoformat()}, format="json", **key()).status_code, 200)
        self.assertEqual(self.c.post(url, {"started_at": at(22, 45).isoformat()}, format="json", **key()).status_code, 400)
        # 1 分単位の店舗は、先の時刻にできない
        self.settings(set_time_unit=1)
        self.assertEqual(self.c.post(url, {"started_at": at(22, 34).isoformat()}, format="json", **key()).status_code, 400)

    def test_settings_api_validates_the_unit(self):
        owner = client_for(self.fx.users["owner"], self.store)
        r = owner.put("/api/store/settings", {"set_time_unit": 5, "set_time_rounding": "floor"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["set_time_unit"], r.json()["set_time_rounding"]), (5, "floor"))
        self.assertEqual(owner.put("/api/store/settings", {"set_time_unit": 7}, format="json").status_code, 400)
        self.assertEqual(owner.put("/api/store/settings", {"set_time_rounding": "half_up"}, format="json").status_code, 400)

    def test_other_store_settings_are_not_touched(self):
        """別の店舗の設定は変わらない（店舗設定は X-Store-Id の店舗だけ）。"""
        other = standard_fixture("s2", company_code="c2")
        owner = client_for(self.fx.users["owner"], other.store)
        self.assertIn(owner.put("/api/store/settings", {"set_time_unit": 5}, format="json").status_code, (403, 404))
        self.assertEqual(StoreSettings.objects.get(store=other.store).set_time_unit, 1)
        add_employee(other, "x")  # ほかの店舗のデータがあっても、この店舗の入店は変わらない
        v = self.open()
        self.assertEqual(self.entries(v)[0].started_at, self.NOW)
