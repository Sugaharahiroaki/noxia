"""
時給の計算: 出勤・退勤の時刻をそろえる単位（店舗設定 wage_time_unit・wage_clock_in_rounding・wage_clock_out_rounding）。
- 既定（1 分単位）はこれまでどおり、記録した時刻のままの分数 × 時給。
- 15 分単位・出勤は切り上げ・退勤は切り捨てなら、20:03〜1:10 の勤務は 20:15〜1:00（4 時間 45 分）で計算する。
- 勤務を登録した時点の設定を勤務に保存する。設定を変えても、退勤済みの勤務の計算は変わらない（勤務中の勤務は新しい設定になる）。
"""
from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from unittest import mock

from rest_framework.test import APITestCase

from apps.core.business_date import TOKYO
from apps.core.models import StoreSettings
from apps.core.testing import client_for, standard_fixture
from apps.staff import payroll
from apps.staff.models import Shift, ShiftBreak


def key():
    return {"HTTP_IDEMPOTENCY_KEY": str(uuid.uuid4())}


def at(d, hh, mm=0, ss=0):
    return datetime(2026, 11, d, hh, mm, ss, tzinfo=TOKYO)


class PayTimeUnitTests(APITestCase):
    """いまは 2026-11-21 02:00（営業日 11/20）。cast1 の時給は 1,500 円。"""

    NOW = at(21, 2, 0)
    TODAY = date(2026, 11, 20)

    def setUp(self):
        clock = mock.patch("django.utils.timezone.now", return_value=self.NOW)
        self.now_mock = clock.start()
        self.addCleanup(clock.stop)
        self.fx = standard_fixture()
        self.store = self.fx.store
        self.emp = self.fx.employees["cast1"]
        self.owner = client_for(self.fx.users["owner"], self.store)
        self.manager = client_for(self.fx.users["manager"], self.store)

    def rule(self, unit, rin="ceil", rout="floor"):
        StoreSettings.objects.filter(store=self.store).update(wage_time_unit=unit, wage_clock_in_rounding=rin, wage_clock_out_rounding=rout)
        self.store.refresh_from_db()

    def shift(self, clock_in, clock_out, emp=None):
        return Shift.objects.create(employee=emp or self.emp, store=self.store, business_date=self.TODAY, clock_in=clock_in, clock_out=clock_out)

    def pay(self, s):
        s = Shift.objects.prefetch_related("breaks").get(pk=s.pk)
        return payroll.shift_pay(s, payroll.shift_minutes(s))

    def test_default_is_per_minute(self):
        s = self.shift(at(20, 20, 3), at(21, 1, 10))
        self.assertEqual((s.pay_time_unit, s.pay_in_rounding, s.pay_out_rounding), (1, "ceil", "floor"))
        p = self.pay(s)
        self.assertEqual((p["pay_minutes"], p["amount"]), (307, Decimal("7675")))   # 5 時間 7 分 × 1,500

    def test_shift_from_before_this_setting_is_per_minute(self):
        self.rule(15)
        s = self.shift(at(20, 20, 3), at(21, 1, 10))
        Shift.objects.filter(pk=s.pk).update(pay_time_unit=None, pay_in_rounding="", pay_out_rounding="")
        self.assertEqual(self.pay(s)["pay_minutes"], 307)

    def test_fifteen_minutes_in_up_out_down(self):
        """出勤 20:03 → 20:15、退勤 1:10 → 1:00。記録した勤務時間は 5 時間 7 分のまま。"""
        self.rule(15, "ceil", "floor")
        s = self.shift(at(20, 20, 3), at(21, 1, 10))
        self.assertEqual((s.pay_time_unit, s.pay_in_rounding, s.pay_out_rounding), (15, "ceil", "floor"))
        p = self.pay(s)
        self.assertEqual(payroll.shift_minutes(s), 307)
        self.assertEqual((p["pay_minutes"], p["amount"]), (285, Decimal("7125")))

    def test_fifteen_minutes_in_down_out_up(self):
        self.rule(15, "floor", "ceil")
        s = self.shift(at(20, 20, 3), at(21, 1, 10))
        p = self.pay(s)
        self.assertEqual((p["pay_minutes"], p["amount"]), (315, Decimal("7875")))    # 20:00〜1:15

    def test_five_minutes(self):
        self.rule(5, "ceil", "floor")
        p = self.pay(self.shift(at(20, 20, 3), at(21, 1, 13)))
        self.assertEqual((p["pay_minutes"], p["amount"]), (305, Decimal("7625")))    # 20:05〜1:10

    def test_seconds_do_not_push_to_the_next_unit(self):
        """20:00:30 の出勤は 20:00 ちょうどとして扱う（切り上げで 20:15 にしない）。"""
        self.rule(15, "ceil", "floor")
        p = self.pay(self.shift(at(20, 20, 0, 30), at(21, 1, 0, 45)))
        self.assertEqual(p["pay_minutes"], 300)

    def test_breaks_are_subtracted_as_recorded(self):
        self.rule(15, "ceil", "floor")
        s = self.shift(at(20, 20, 3), at(21, 1, 10))
        ShiftBreak.objects.create(shift=s, started_at=at(20, 22, 0), ended_at=at(20, 22, 20))
        self.assertEqual(self.pay(s)["pay_minutes"], 265)

    def test_never_negative(self):
        self.rule(15, "ceil", "floor")
        p = self.pay(self.shift(at(20, 20, 3), at(20, 20, 10)))   # 20:15〜20:00
        self.assertEqual((p["pay_minutes"], p["amount"]), (0, Decimal("0")))

    def test_open_shift_uses_now_with_the_clock_out_rule(self):
        self.rule(15, "ceil", "floor")
        s = self.shift(at(20, 20, 3), None)
        self.now_mock.return_value = at(21, 1, 40)
        self.assertEqual(self.pay(s)["pay_minutes"], 315)   # 20:15〜1:30

    def test_changing_the_setting_keeps_closed_shifts_and_moves_open_shifts(self):
        closed = self.shift(at(20, 20, 3), at(21, 1, 10))
        opened = self.shift(at(20, 21, 3), None, emp=self.fx.employees["cast2"])
        r = self.owner.put("/api/store/settings", {"wage_time_unit": 15, "wage_clock_in_rounding": "ceil", "wage_clock_out_rounding": "floor"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        closed.refresh_from_db()
        opened.refresh_from_db()
        self.assertEqual(closed.pay_time_unit, 1)                 # 退勤済みは変わらない
        self.assertEqual(self.pay(closed)["pay_minutes"], 307)
        self.assertEqual((opened.pay_time_unit, opened.pay_in_rounding, opened.pay_out_rounding), (15, "ceil", "floor"))
        # このあとの出勤は新しい設定
        r = self.manager.post("/api/staff/shifts/clock-in", {"employee_id": self.fx.employees["staff1"].id}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Shift.objects.get(employee=self.fx.employees["staff1"]).pay_time_unit, 15)

    def test_statement_and_daily_payout_use_the_rounded_time(self):
        self.rule(15, "ceil", "floor")
        self.shift(at(20, 20, 3), at(21, 1, 10))
        st = payroll.compute_statement(self.store, self.emp, self.TODAY, self.TODAY)
        self.assertEqual((st["worked_minutes"], st["pay_minutes"], st["wage_amount"]), (307, 285, "7125"))
        self.assertEqual((st["shifts"][0]["minutes"], st["shifts"][0]["pay_minutes"]), (307, 285))
        d = payroll.daily_payout(self.store, self.emp, self.TODAY)
        self.assertEqual((d["worked_minutes"], d["pay_minutes"], d["wage_amount"], d["gross_amount"]), (307, 285, "7125", "7125"))
        r = self.owner.get(f"/api/staff/daily-payouts?date={self.TODAY.isoformat()}")
        self.assertEqual(r.status_code, 200, r.content)

    def test_settings_api_validates(self):
        self.assertEqual(self.owner.put("/api/store/settings", {"wage_time_unit": 7}, format="json").status_code, 400)
        self.assertEqual(self.owner.put("/api/store/settings", {"wage_clock_in_rounding": "half_up"}, format="json").status_code, 400)
        r = self.owner.put("/api/store/settings", {"wage_time_unit": 30, "wage_clock_in_rounding": "floor", "wage_clock_out_rounding": "ceil"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["wage_time_unit"], r.json()["wage_clock_in_rounding"], r.json()["wage_clock_out_rounding"]), (30, "floor", "ceil"))

    def test_other_store_shifts_are_not_touched(self):
        """設定を変えても、別の店舗の勤務中の勤務は変わらない。"""
        other = standard_fixture("s2", company_code="c2")
        s = Shift.objects.create(employee=other.employees["cast1"], store=other.store, business_date=self.TODAY, clock_in=at(20, 21), clock_out=None)
        self.owner.put("/api/store/settings", {"wage_time_unit": 15}, format="json")
        s.refresh_from_db()
        self.assertEqual(s.pay_time_unit, 1)
