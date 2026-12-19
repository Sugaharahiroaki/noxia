"""
延長の確認画面で、時間と料金を横にスワイプして変える（入店時のセットの時間・料金と同じ）。
- GET extend-preview / POST extend に minutes（分）・price（1 人あたり／1 組あたりの単価）。省けば候補のまま
- 金額（単価 × 延長する人数）と新しい終了予定はサーバーが計算する
- 候補と違う時間・料金にしたら、セットの記録（CourseEvent）に「延長時に変更: …」と残す
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from apps.catalog.models import CourseExtensionOption
from apps.core.testing import client_for, standard_fixture
from apps.sales.models import CourseEntry, CourseEvent, OrderLine

from .test_table_time import Base, at, key


class ExtendTermsTests(Base):
    def setUp(self):
        super().setUp()
        self.v = self.open(guests=2, with_guests=True)
        self.e = self.v["course_entries"][0]
        self.url = f"/api/visits/{self.v['id']}/course-entries/{self.e['id']}"
        self.set_now(at(23, 33))

    def entry(self):
        return CourseEntry.objects.get(id=self.e["id"])

    def ext_line(self):
        return OrderLine.objects.filter(course_entry_id=self.e["id"], line_type="extension", status="active").order_by("-id").first()

    def test_preview_tells_the_candidate_and_the_steps(self):
        """何も変えなければ候補のまま。ダイヤルの刻みは入店時と同じ店舗設定。"""
        self.settings(entry_price_step=1000, entry_minutes_step=15)
        pv = self.c.get(f"{self.url}/extend-preview").json()
        self.assertEqual((pv["minutes"], Decimal(pv["unit_price"]), pv["base_minutes"], Decimal(pv["base_unit_price"])), (60, Decimal(2500), 60, Decimal(2500)))
        self.assertEqual((pv["price_step"], pv["minutes_step"], pv["per_person"]), (1000, 15, True))
        self.assertEqual(Decimal(pv["amount"]), Decimal(5000))

    def test_preview_with_other_time_and_price(self):
        pv = self.c.get(f"{self.url}/extend-preview?minutes=30&price=1500").json()
        self.assertEqual((pv["minutes"], Decimal(pv["unit_price"]), Decimal(pv["amount"])), (30, Decimal(1500), Decimal(3000)))   # 2 人分
        self.assertEqual((pv["base_minutes"], Decimal(pv["base_unit_price"])), (60, Decimal(2500)))
        end = timezone.localtime(self.entry().planned_end_at)
        self.assertEqual(pv["to_planned_end_at"][:16], (end + timedelta(minutes=30)).isoformat()[:16])
        # 人数と一緒に変えても、サーバーが単価 × 人数で計算する
        pv = self.c.get(f"{self.url}/extend-preview?minutes=90&price=4000&guest_count=1").json()
        self.assertEqual((pv["guest_count"], Decimal(pv["amount"])), (1, Decimal(4000)))

    def test_extend_with_other_time_and_price(self):
        before = self.entry().planned_end_at
        r = self.c.post(f"{self.url}/extend", {"minutes": 90, "price": 4000}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Decimal(r.json()["quote"]["total"]), Decimal(2500 * 2 + 4000 * 2))
        line = self.ext_line()
        self.assertEqual((line.name, line.unit_price, line.quantity, line.amount, line.extension_minutes), ("延長 90分", Decimal(4000), Decimal(2), Decimal(8000), 90))
        entry = self.entry()
        self.assertEqual(entry.planned_end_at, before + timedelta(minutes=90))   # 元の終了予定から 90 分
        self.assertEqual(entry.extension_count, 1)
        ev = CourseEvent.objects.filter(course_entry=entry, kind="extend").get()
        self.assertEqual(ev.note, "延長時に変更: 時間 60分 → 90分・料金 2,500円 → 4,000円")
        self.assertEqual(ev.amount, Decimal(8000))

    def test_one_of_two_with_other_price(self):
        r = self.c.post(f"{self.url}/extend", {"minutes": 30, "price": 2000, "guest_count": 1}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        line = self.ext_line()
        self.assertEqual((line.unit_price, line.quantity, line.amount, line.extension_minutes), (Decimal(2000), Decimal(1), Decimal(2000), 30))

    def test_same_as_the_candidate_leaves_no_note(self):
        r = self.c.post(f"{self.url}/extend", {"minutes": 60, "price": "2500"}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(CourseEvent.objects.get(course_entry_id=self.e["id"], kind="extend").note, "")
        self.assertEqual(self.ext_line().amount, Decimal(5000))

    def test_free_extension(self):
        """0 円の延長（サービス）もできる。時間はのびる。"""
        before = self.entry().planned_end_at
        r = self.c.post(f"{self.url}/extend", {"minutes": 30, "price": 0}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((self.ext_line().amount, self.entry().planned_end_at), (Decimal(0), before + timedelta(minutes=30)))
        self.assertEqual(Decimal(r.json()["quote"]["total"]), Decimal(5000))

    def test_bad_time_or_price_is_refused(self):
        for body in ({"minutes": 0}, {"minutes": -30}, {"minutes": 24 * 60 + 1}, {"minutes": "x"},
                     {"price": -1}, {"price": "100.5"}, {"price": "x"}, {"price": 10000001}, {"price": "NaN"}):
            r = self.c.post(f"{self.url}/extend", body, format="json", **key())
            self.assertEqual(r.status_code, 400, (body, r.content))
        for q in ("minutes=0", "price=-500", "price=abc"):
            self.assertEqual(self.c.get(f"{self.url}/extend-preview?{q}").status_code, 400, q)
        self.assertEqual(self.entry().extension_count, 0)
        self.assertIsNone(self.ext_line())

    def test_candidate_of_the_course_with_other_price(self):
        """延長の候補（30分 2,000円）を選んで、料金だけ変える。ほかのコースの候補は今までどおり断る。"""
        mine = CourseExtensionOption.objects.create(course=self.set60, minutes=30, price=Decimal(2000), sort_order=0)
        theirs = CourseExtensionOption.objects.create(course=self.unlimited, minutes=30, price=Decimal(1000), sort_order=0)
        pv = self.c.get(f"{self.url}/extend-preview?option_id={mine.id}&price=1500").json()
        self.assertEqual((pv["option_id"], pv["minutes"], Decimal(pv["unit_price"]), pv["base_minutes"], Decimal(pv["base_unit_price"])), (mine.id, 30, Decimal(1500), 30, Decimal(2000)))
        r = self.c.post(f"{self.url}/extend", {"option_id": mine.id, "price": 1500}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((self.ext_line().unit_price, self.ext_line().extension_minutes), (Decimal(1500), 30))
        self.assertEqual(CourseEvent.objects.get(course_entry_id=self.e["id"], kind="extend").note, "延長時に変更: 料金 2,000円 → 1,500円")
        r = self.c.post(f"{self.url}/extend", {"option_id": theirs.id, "price": 1500}, format="json", **key())
        self.assertEqual(r.status_code, 400, r.content)

    def test_per_group_price(self):
        """1 組あたりの料金の店舗は、選んだ料金がそのまま 1 組分。"""
        self.settings(price_basis="per_group")
        pv = self.c.get(f"{self.url}/extend-preview?price=3000").json()
        self.assertEqual((pv["per_person"], Decimal(pv["amount"])), (False, Decimal(3000)))
        r = self.c.post(f"{self.url}/extend", {"price": 3000, "minutes": 30}, format="json", **key())
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((self.ext_line().quantity, self.ext_line().amount), (Decimal(1), Decimal(3000)))

    def test_unlimited_set_cannot_be_extended_even_with_terms(self):
        v = self.open(course=self.unlimited)
        e = v["course_entries"][0]
        r = self.c.post(f"/api/visits/{v['id']}/course-entries/{e['id']}/extend", {"minutes": 30, "price": 1000}, format="json", **key())
        self.assertEqual(r.status_code, 409, r.content)

    def test_other_store_cannot_extend_with_terms(self):
        other = standard_fixture("s2", company_code="c2")
        oc = client_for(other.users["manager"], other.store)
        self.assertEqual(oc.post(f"{self.url}/extend", {"minutes": 30, "price": 1000}, format="json", **key()).status_code, 404)
        self.assertEqual(oc.get(f"{self.url}/extend-preview?minutes=30&price=1000").status_code, 404)
        self.assertEqual(self.entry().extension_count, 0)
