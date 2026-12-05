"""出勤・退勤の画面の API（金額を返さない一覧・押し忘れの登録・時刻の直し）。"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from importlib import import_module
from unittest import mock

from django.apps import apps as django_apps
from rest_framework.test import APITestCase

from apps.core import tablet
from apps.core.business_date import TOKYO
from apps.core.models import StoreMembership, StoreSettings
from apps.core.testing import add_employee, client_for, make_store, standard_fixture
from apps.staff.models import Shift, ShiftBreak, ShiftCorrection, WageSetting

BOARD = "/api/staff/attendance-board"
MONEY_WORDS = ("amount", "wage", "back", "paid", "gross", "pay", "rate", "price", "yen")


def key():
    return {"HTTP_IDEMPOTENCY_KEY": str(uuid.uuid4())}


def at(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=TOKYO)


def all_keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in all_keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in all_keys(v)}
    return set()


class AttendanceBoardBase(APITestCase):
    """いまは 2026-11-20（金）23:30。営業日の切替は 06:00 なので、営業日は 11/20。"""

    NOW = at(2026, 11, 20, 23, 30)
    TODAY = date(2026, 11, 20)

    def setUp(self):
        clock = mock.patch("django.utils.timezone.now", return_value=self.NOW)
        self.now_mock = clock.start()
        self.addCleanup(clock.stop)   # 止め忘れると、あとのテストまで時刻が固定されたままになる
        self.fx = standard_fixture()
        self.store = self.fx.store
        self.e = self.fx.employees
        self.manager = client_for(self.fx.users["manager"], self.store)
        self.cast = client_for(self.fx.users["cast"], self.store)

    def set_now(self, when):
        self.now_mock.return_value = when

    def board(self, client=None, query=""):
        r = (client or self.manager).get(BOARD + query)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def row(self, name, **kw):
        return next(r for r in self.board(**kw)["rows"] if r["employee_name"] == name)

    def create(self, emp, client=None, **body):
        return (client or self.manager).post(f"{BOARD}/shifts", {"employee_id": emp.id, **body}, format="json", **key())

    def times(self, shift_id, client=None, **body):
        return (client or self.manager).post(f"{BOARD}/shifts/{shift_id}/times", body, format="json", **key())


class BoardViewTests(AttendanceBoardBase):
    def test_lists_everyone_with_status_and_no_money(self):
        Shift.objects.create(employee=self.e["cast2"], store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20), clock_out=at(2026, 11, 20, 22, 15))
        r = self.manager.post("/api/staff/shifts/clock-in", {"employee_id": self.e["cast1"].id}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        data = self.board()
        self.assertEqual((data["business_date"], data["date"], data["is_today"], data["switch_time"]), ("2026-11-20", "2026-11-20", True, "06:00"))
        self.assertTrue(data["can_manage"])
        # キャスト → スタッフの順。名前順
        self.assertEqual([r["employee_name"] for r in data["rows"]], ["cast1", "cast2", "staff1"])
        by = {r["employee_name"]: r for r in data["rows"]}
        self.assertEqual([by[n]["status"] for n in ("cast1", "cast2", "staff1")], ["working", "left", "off"])
        self.assertEqual(by["cast1"]["open_shift_id"], by["cast1"]["shifts"][0]["id"])
        self.assertEqual((by["cast2"]["shifts"][0]["clock_in_time"], by["cast2"]["shifts"][0]["clock_out_time"], by["cast2"]["shifts"][0]["worked_minutes"]), ("20:00", "22:15", 135))
        self.assertEqual(data["totals"], {"working": 1, "left": 1, "off": 1})
        # 金額に関わる項目は 1 つも返さない
        leaked = [k for k in all_keys(data) if any(w in k for w in MONEY_WORDS)]
        self.assertEqual(leaked, [])

    def test_cast_login_sees_only_own_row_and_cannot_edit_others(self):
        Shift.objects.create(employee=self.e["cast2"], store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20))
        data = self.board(self.cast)
        self.assertFalse(data["can_manage"])
        self.assertEqual([r["employee_name"] for r in data["rows"]], ["cast1"])
        self.assertEqual(data["own_employee_id"], self.e["cast1"].id)
        other = Shift.objects.get(employee=self.e["cast2"])
        self.assertEqual(self.create(self.e["cast2"], self.cast, date="2026-11-20", clock_in_time="20:00").status_code, 403)
        self.assertEqual(self.times(other.id, self.cast, date="2026-11-20", clock_in_time="19:00", reason="押し忘れ").status_code, 403)

    def test_login_without_employee_gets_empty_board(self):
        staff = client_for(self.fx.users["staff"], self.store)   # スタッフ（従業員の紐付けなし）
        data = self.board(staff)
        if not data["can_manage"]:
            self.assertEqual(data["rows"], [])
            self.assertIn("message", data)

    def test_break_shows_on_break(self):
        s = Shift.objects.create(employee=self.e["cast1"], store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20))
        ShiftBreak.objects.create(shift=s, started_at=at(2026, 11, 20, 23))
        row = self.row("cast1")
        self.assertEqual(row["status"], "on_break")
        self.assertTrue(row["shifts"][0]["on_break"])
        self.assertEqual(row["shifts"][0]["worked_minutes"], 180)

    def test_shift_left_open_from_previous_day_is_flagged(self):
        """退勤の押し忘れ: 前の営業日から出勤のままの人は、今日の一覧に「出勤のまま」で出る。"""
        from apps.cash.models import BusinessDay

        s = Shift.objects.create(employee=self.e["cast1"], store=self.store, business_date=date(2026, 11, 19), clock_in=at(2026, 11, 19, 20))
        BusinessDay.objects.filter(store=self.store).update(date=self.TODAY)
        row = self.row("cast1")
        self.assertEqual((row["status"], row["open_shift_id"]), ("working", s.id))
        self.assertTrue(row["shifts"][0]["carried_over"])
        self.assertEqual((row["shifts"][0]["business_date"], row["shifts"][0]["date"]), ("2026-11-19", "2026-11-19"))
        # 前の日の一覧にも出る
        prev = self.row("cast1", query="?date=2026-11-19")
        self.assertEqual(prev["shifts"][0]["id"], s.id)

    def test_past_day_and_future_day(self):
        Shift.objects.create(employee=self.e["staff1"], store=self.store, business_date=date(2026, 11, 18), clock_in=at(2026, 11, 18, 19), clock_out=at(2026, 11, 19, 1))
        data = self.board(query="?date=2026-11-18")
        self.assertEqual((data["is_today"], data["entry_date"]), (False, "2026-11-18"))
        by = {r["employee_name"]: r for r in data["rows"]}
        self.assertEqual((by["staff1"]["status"], by["cast1"]["status"]), ("left", "off"))
        self.assertEqual(by["staff1"]["shifts"][0]["clock_out_time"], "01:00")
        self.assertEqual(self.manager.get(BOARD + "?date=2026-11-21").status_code, 400)
        self.assertEqual(self.manager.get(BOARD + "?date=xx").status_code, 400)

    def test_meta_only_and_single_shift(self):
        s = Shift.objects.create(employee=self.e["cast1"], store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20))
        meta = self.board(query="?rows=0")
        self.assertNotIn("rows", meta)
        self.assertEqual((meta["switch_time"], meta["now_date"], meta["entry_date"]), ("06:00", "2026-11-20", "2026-11-20"))
        r = self.manager.get(f"{BOARD}/shifts/{s.id}")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["employee_name"], r.json()["clock_in_time"], r.json()["date"]), ("cast1", "20:00", "2026-11-20"))
        self.assertEqual([k for k in all_keys(r.json()) if any(w in k for w in MONEY_WORDS)], [])
        # キャスト本人のログインでは開けない
        self.assertEqual(self.cast.get(f"{BOARD}/shifts/{s.id}").status_code, 403)

    def test_working_at_another_store_is_shown(self):
        other = make_store("s2", company=self.fx.company)
        Shift.objects.create(employee=self.e["cast1"], store=other.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20))
        row = self.row("cast1")
        self.assertEqual((row["status"], row["other_store"]), ("off", other.store.name))

    def test_other_store_is_rejected(self):
        """所属していない店舗の一覧は見られない。別の店舗の勤怠・従業員の ID は受け付けない。"""
        other = standard_fixture("s9", company_code="c9")
        theirs = Shift.objects.create(employee=other.employees["cast1"], store=other.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20))
        self.assertEqual(client_for(self.fx.users["manager"], other.store).get(BOARD).status_code, 403)
        # 別の会社の従業員
        self.assertEqual(self.create(other.employees["cast1"], date="2026-11-20", clock_in_time="20:00").status_code, 400)
        # 別の店舗の勤怠
        self.assertEqual(self.manager.get(f"{BOARD}/shifts/{theirs.id}").status_code, 404)
        self.assertEqual(self.times(theirs.id, date="2026-11-20", clock_in_time="19:00", reason="押し忘れ").status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.clock_in, at(2026, 11, 20, 20))
        # 同じ会社でも、この店舗に配属されていない従業員は登録できない
        sister = make_store("s2", company=self.fx.company)
        outsider = add_employee(sister, "helper")
        self.assertEqual(self.create(outsider, date="2026-11-20", clock_in_time="20:00").status_code, 400)
        self.assertFalse(Shift.objects.filter(employee=outsider).exists())


class ForgottenPunchTests(AttendanceBoardBase):
    def test_forgot_clock_in_registers_open_shift_for_today(self):
        r = self.create(self.e["cast1"], date="2026-11-20", clock_in_time="20:00", reason="押し忘れ")
        self.assertEqual(r.status_code, 201, r.content)
        s = Shift.objects.get(employee=self.e["cast1"])
        self.assertEqual((s.business_date, s.clock_in, s.clock_out), (self.TODAY, at(2026, 11, 20, 20), None))
        self.assertEqual(self.row("cast1")["status"], "working")
        self.assertEqual(r.json()["clock_in_time"], "20:00")
        # もう出勤中なので、二重には登録できない
        again = self.create(self.e["cast1"], date="2026-11-20", clock_in_time="21:00")
        self.assertEqual((again.status_code, again.json()["error"]["code"]), (409, "already_clocked_in"))

    def test_after_midnight_time_means_next_calendar_day(self):
        """営業日の切替（06:00）より前の時刻は、その日付の翌日の暦日として扱う。"""
        self.set_now(at(2026, 11, 21, 2, 0))   # 11/20 の営業中（日付が変わったあと）
        r = self.create(self.e["cast1"], date="2026-11-20", clock_in_time="21:00", clock_out_time="01:30")
        self.assertEqual(r.status_code, 201, r.content)
        s = Shift.objects.get(employee=self.e["cast1"])
        self.assertEqual((s.business_date, s.clock_in, s.clock_out), (self.TODAY, at(2026, 11, 20, 21), at(2026, 11, 21, 1, 30)))
        # 0:30 に来た人
        r = self.create(self.e["cast2"], date="2026-11-20", clock_in_time="00:30")
        self.assertEqual(r.status_code, 201, r.content)
        s2 = Shift.objects.get(employee=self.e["cast2"])
        self.assertEqual((s2.business_date, s2.clock_in), (self.TODAY, at(2026, 11, 21, 0, 30)))

    def test_shift_crossing_the_switch_time(self):
        """22:00 〜 翌 7:00 のように切替時刻をまたぐ勤務は、退勤を翌日にする。"""
        r = self.create(self.e["staff1"], date="2026-11-19", clock_in_time="22:00", clock_out_time="07:00")
        self.assertEqual(r.status_code, 201, r.content)
        s = Shift.objects.get(employee=self.e["staff1"])
        self.assertEqual((s.business_date, s.clock_in, s.clock_out), (date(2026, 11, 19), at(2026, 11, 19, 22), at(2026, 11, 20, 7)))

    def test_today_is_stamped_on_the_open_register_day(self):
        """レジを締めないまま切替時刻を過ぎても、今日の分は出勤ボタンと同じ営業日（開いている営業日）に付く。"""
        self.set_now(at(2026, 11, 21, 6, 30))   # 11/20 の営業日を締めていない
        r = self.create(self.e["cast1"], date="2026-11-21", clock_in_time="06:10")
        self.assertEqual(r.status_code, 201, r.content)
        s = Shift.objects.get(employee=self.e["cast1"])
        self.assertEqual((s.business_date, s.clock_in), (self.TODAY, at(2026, 11, 21, 6, 10)))
        self.assertEqual(r.json()["date"], "2026-11-21")

    def test_validation(self):
        emp = self.e["cast1"]
        # 今日より先の日付
        self.assertEqual(self.create(emp, date="2026-11-21", clock_in_time="20:00").status_code, 400)
        # 前の日は退勤も要る
        self.assertEqual(self.create(emp, date="2026-11-19", clock_in_time="20:00").status_code, 400)
        # 同じ時刻・形の合わない時刻・日付なし
        self.assertEqual(self.create(emp, date="2026-11-20", clock_in_time="20:00", clock_out_time="20:00").status_code, 400)
        self.assertEqual(self.create(emp, date="2026-11-20", clock_in_time="25:00").status_code, 400)
        self.assertEqual(self.create(emp, clock_in_time="20:00").status_code, 400)
        # 従業員の指定なし・数字でない
        for bad in (None, "", "abc"):
            r = self.manager.post(f"{BOARD}/shifts", {"employee_id": bad, "date": "2026-11-20", "clock_in_time": "20:00"}, format="json", **key())
            self.assertEqual(r.status_code, 400, r.content)
        self.assertFalse(Shift.objects.filter(employee=emp).exists())

    def test_times_ahead_of_now_are_accepted(self):
        """いまより先の時刻でも登録できる（閉店の見込みの時刻で先に退勤にして、お渡し・レジ締めを済ませる）。"""
        # 23:30 のいま、退勤を翌 5:00 の見込みで登録
        r = self.create(self.e["cast1"], date="2026-11-20", clock_in_time="20:00", clock_out_time="05:00")
        self.assertEqual(r.status_code, 201, r.content)
        s = Shift.objects.get(employee=self.e["cast1"])
        self.assertEqual((s.clock_in, s.clock_out), (at(2026, 11, 20, 20), at(2026, 11, 21, 5)))
        row = self.row("cast1")
        self.assertEqual((row["status"], row["shifts"][0]["clock_out_time"], row["shifts"][0]["worked_minutes"]), ("left", "05:00", 540))
        # 出勤も先の時刻で登録できる
        self.assertEqual(self.create(self.e["cast2"], date="2026-11-20", clock_in_time="23:55").status_code, 201)

    def test_times_more_than_a_day_ahead_are_rejected(self):
        self.set_now(at(2026, 11, 20, 6, 30))
        # 出勤 翌 5:50 → 退勤 5:40 は翌々日の 5:40（47 時間先）になるので断る
        r = self.create(self.e["cast1"], date="2026-11-20", clock_in_time="05:50", clock_out_time="05:40")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn("24 時間", r.json()["error"]["message"])
        self.assertFalse(Shift.objects.filter(employee=self.e["cast1"]).exists())

    def test_fix_clock_out_to_a_time_ahead_and_pay_for_the_planned_time(self):
        """出勤中の人の退勤を見込みの時刻（いまより先）にすると、退勤済みになり、その時刻までの勤務時間で計算する。"""
        from apps.staff import payroll

        emp = self.e["cast1"]
        s = Shift.objects.create(employee=emp, store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20))
        r = self.times(s.id, date="2026-11-20", clock_in_time="20:00", clock_out_time="01:00", reason="時間の訂正")
        self.assertEqual(r.status_code, 200, r.content)
        s.refresh_from_db()
        self.assertEqual(s.clock_out, at(2026, 11, 21, 1))
        self.assertEqual(self.row("cast1")["status"], "left")
        d = payroll.daily_payout(self.store, emp, self.TODAY)
        self.assertEqual((d["status"], d["worked_minutes"], d["wage_amount"]), ("ready", 300, "7500"))   # 5 時間 × 1,500

    def test_clock_in_button_is_blocked_until_the_planned_clock_out(self):
        emp = self.e["cast1"]
        Shift.objects.create(employee=emp, store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20), clock_out=at(2026, 11, 21, 1))
        r = self.manager.post("/api/staff/shifts/clock-in", {"employee_id": emp.id}, format="json", **key())
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "shift_overlap"))
        self.assertEqual(Shift.objects.filter(employee=emp).count(), 1)
        # 見込みの退勤の時刻を過ぎたら、出勤できる
        self.set_now(at(2026, 11, 21, 1, 5))
        r = self.manager.post("/api/staff/shifts/clock-in", {"employee_id": emp.id}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)

    def test_overlapping_shift_is_rejected(self):
        emp = self.e["cast1"]
        Shift.objects.create(employee=emp, store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20), clock_out=at(2026, 11, 20, 22))
        r = self.create(emp, date="2026-11-20", clock_in_time="21:00", clock_out_time="23:00")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "shift_overlap"))
        # 重ならなければ、同じ日に 2 回目の勤務を登録できる
        self.assertEqual(self.create(emp, date="2026-11-20", clock_in_time="22:30").status_code, 201)

    def test_double_tap_does_not_duplicate(self):
        k = key()
        body = {"employee_id": self.e["cast1"].id, "date": "2026-11-19", "clock_in_time": "20:00", "clock_out_time": "23:00"}
        a = self.manager.post(f"{BOARD}/shifts", body, format="json", **k)
        b = self.manager.post(f"{BOARD}/shifts", body, format="json", **k)
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        self.assertEqual(Shift.objects.filter(employee=self.e["cast1"]).count(), 1)


class FixTimesTests(AttendanceBoardBase):
    def test_forgot_clock_out_enter_the_time_later(self):
        """退勤の押し忘れ: 翌日に、前の日の退勤の時刻を入れる。出勤は動かさない。休憩中のままなら休憩も終える。"""
        from apps.cash.models import BusinessDay

        clock_in = at(2026, 11, 19, 20, 3).replace(second=27)
        s = Shift.objects.create(employee=self.e["cast1"], store=self.store, business_date=date(2026, 11, 19), clock_in=clock_in)
        ShiftBreak.objects.create(shift=s, started_at=at(2026, 11, 19, 23))
        BusinessDay.objects.filter(store=self.store).update(date=self.TODAY)
        r = self.times(s.id, date="2026-11-19", clock_in_time="20:03", clock_out_time="01:10", reason="押し忘れ")
        self.assertEqual(r.status_code, 200, r.content)
        s.refresh_from_db()
        self.assertEqual((s.clock_in, s.clock_out, s.business_date), (clock_in, at(2026, 11, 20, 1, 10), date(2026, 11, 19)))
        self.assertEqual(s.breaks.get().ended_at, at(2026, 11, 20, 1, 10))
        c = ShiftCorrection.objects.get(shift=s)
        self.assertEqual((c.reason, c.before["clock_out"], c.corrected_by), ("押し忘れ", None, self.fx.users["manager"]))
        self.assertIsNotNone(c.after["clock_out"])
        body = r.json()
        self.assertEqual((body["clock_out_time"], body["carried_over"], body["corrected"]), ("01:10", False, True))
        # 今日はもう出勤中ではないので、出勤を押せる
        self.assertEqual(self.row("cast1")["status"], "off")
        self.assertEqual(self.manager.post("/api/staff/shifts/clock-in", {"employee_id": self.e["cast1"].id}, format="json", **key()).status_code, 201)

    def test_undo_clock_out_and_change_clock_in(self):
        emp = self.e["cast1"]
        s = Shift.objects.create(employee=emp, store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20), clock_out=at(2026, 11, 20, 23, 20))
        # 退勤の押し間違い → 勤務中に戻す
        r = self.times(s.id, date="2026-11-20", clock_in_time="20:00", clock_out_time="", reason="退勤の押し間違い")
        self.assertEqual(r.status_code, 200, r.content)
        s.refresh_from_db()
        self.assertIsNone(s.clock_out)
        self.assertEqual(self.row("cast1")["status"], "working")
        # 出勤の時刻を直す
        r = self.times(s.id, date="2026-11-20", clock_in_time="19:30", reason="時間の訂正")
        self.assertEqual(r.status_code, 200, r.content)
        s.refresh_from_db()
        self.assertEqual((s.clock_in, s.clock_out, s.business_date), (at(2026, 11, 20, 19, 30), None, self.TODAY))
        self.assertEqual(ShiftCorrection.objects.filter(shift=s).count(), 2)

    def test_cannot_reopen_when_already_working(self):
        emp = self.e["cast1"]
        old = Shift.objects.create(employee=emp, store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 18), clock_out=at(2026, 11, 20, 19))
        Shift.objects.create(employee=emp, store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20))
        r = self.times(old.id, date="2026-11-20", clock_in_time="18:00", clock_out_time="", reason="押し間違い")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "already_clocked_in"))
        # ほかの勤務に重なる時刻にも直せない
        r = self.times(old.id, date="2026-11-20", clock_in_time="18:00", clock_out_time="21:00", reason="時間の訂正")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "shift_overlap"))

    def test_moving_the_date_moves_the_business_date(self):
        s = Shift.objects.create(employee=self.e["cast1"], store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20), clock_out=at(2026, 11, 20, 23))
        r = self.times(s.id, date="2026-11-19", clock_in_time="20:00", clock_out_time="23:00", reason="時間の訂正")
        self.assertEqual(r.status_code, 200, r.content)
        s.refresh_from_db()
        self.assertEqual((s.business_date, s.clock_in, s.clock_out), (date(2026, 11, 19), at(2026, 11, 19, 20), at(2026, 11, 19, 23)))

    def test_breaks_outside_the_new_times_are_trimmed(self):
        s = Shift.objects.create(employee=self.e["cast1"], store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 18), clock_out=at(2026, 11, 20, 23))
        ShiftBreak.objects.create(shift=s, started_at=at(2026, 11, 20, 18, 30), ended_at=at(2026, 11, 20, 19))      # 新しい出勤より前 → 消える
        ShiftBreak.objects.create(shift=s, started_at=at(2026, 11, 20, 21, 30), ended_at=at(2026, 11, 20, 22, 30))  # 新しい退勤をまたぐ → 切る
        r = self.times(s.id, date="2026-11-20", clock_in_time="20:00", clock_out_time="22:00", reason="時間の訂正")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([(b.started_at, b.ended_at) for b in s.breaks.all()], [(at(2026, 11, 20, 21, 30), at(2026, 11, 20, 22))])
        self.assertEqual(r.json()["worked_minutes"], 90)

    def test_reason_is_required(self):
        s = Shift.objects.create(employee=self.e["cast1"], store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20))
        self.assertEqual(self.times(s.id, date="2026-11-20", clock_in_time="19:00").status_code, 400)
        self.assertEqual(self.times(s.id, date="2026-11-20", clock_in_time="19:00", reason="  ").status_code, 400)
        self.assertEqual(self.times(999999, date="2026-11-20", clock_in_time="19:00", reason="押し忘れ").status_code, 404)


class SendCountTests(AttendanceBoardBase):
    """ドライバーの送り: この画面では件数だけを扱い、送り 1 件の額は返さない。"""

    def setUp(self):
        super().setUp()
        self.driver = self.e["staff1"]
        WageSetting.objects.create(employee=self.driver, store=self.store, hourly_wage=1200, per_send_amount=500, effective_from=date(2026, 11, 1))

    def test_board_tells_who_is_asked_for_send_count_without_the_amount(self):
        data = self.board()
        by = {r["employee_name"]: r for r in data["rows"]}
        self.assertEqual((by["staff1"]["asks_send_count"], by["cast1"]["asks_send_count"]), (True, False))
        self.assertEqual([k for k in all_keys(data) if any(w in k for w in MONEY_WORDS)], [])
        self.assertNotIn("500", str(data))

    def test_register_and_fix_send_count(self):
        r = self.create(self.driver, date="2026-11-19", clock_in_time="20:00", clock_out_time="01:00", send_count=3)
        self.assertEqual(r.status_code, 201, r.content)
        s = Shift.objects.get(employee=self.driver)
        self.assertEqual((s.send_count, r.json()["send_count"]), (3, 3))
        one = self.manager.get(f"{BOARD}/shifts/{s.id}").json()
        self.assertEqual((one["asks_send_count"], one["send_count"]), (True, 3))
        # 件数だけ直す（時刻はそのまま）
        r = self.times(s.id, date="2026-11-19", clock_in_time="20:00", clock_out_time="01:00", send_count=5, reason="時間の訂正")
        self.assertEqual(r.status_code, 200, r.content)
        s.refresh_from_db()
        self.assertEqual((s.send_count, s.clock_in, s.clock_out), (5, at(2026, 11, 19, 20), at(2026, 11, 20, 1)))
        c = ShiftCorrection.objects.get(shift=s)
        self.assertEqual((c.before["send_count"], c.after["send_count"]), (3, 5))
        # 件数を送らなければ変えない。形の合わない件数は受け付けない
        self.assertEqual(self.times(s.id, date="2026-11-19", clock_in_time="20:10", clock_out_time="01:00", reason="時間の訂正").status_code, 200)
        s.refresh_from_db()
        self.assertEqual(s.send_count, 5)
        self.assertEqual(self.times(s.id, date="2026-11-19", clock_in_time="20:10", clock_out_time="01:00", send_count=100, reason="時間の訂正").status_code, 400)
        self.assertEqual(self.create(self.e["cast1"], date="2026-11-19", clock_in_time="20:00", clock_out_time="23:00", send_count="x").status_code, 400)


class TabletTests(AttendanceBoardBase):
    def test_tablet_account_uses_the_board_and_has_the_payroll_screen_by_default(self):
        StoreMembership.objects.filter(user=self.fx.users["manager"], store=self.store).update(is_tablet=True)
        self.assertIn("/payroll", tablet.resolve_menu(self.store))
        self.assertIn("/attendance", tablet.resolve_menu(self.store))
        data = self.board()
        self.assertTrue(data["can_manage"])
        self.assertEqual(len(data["rows"]), 3)
        # 「ほかの人の出勤・退勤の操作・修正」を外したタブレットは、押し忘れの登録・時刻の直しができない
        StoreSettings.objects.filter(store=self.store).update(tablet_ops=[k for k in tablet.DEFAULT_TABLET_OPS if k != "attendance_manage"])
        self.assertEqual(self.create(self.e["cast1"], date="2026-11-20", clock_in_time="20:00").status_code, 403)

    def test_migration_adds_payroll_screen_to_tablets_that_had_attendance(self):
        other = make_store("s2", company=self.fx.company)
        third = make_store("s3", company=self.fx.company)
        StoreSettings.objects.filter(store=self.store).update(tablet_menu=["/floor", "/attendance"])
        StoreSettings.objects.filter(store=other.store).update(tablet_menu=["/floor", "/sales"])
        migration = import_module("apps.core.migrations.0021_tablet_menu_payroll")
        migration.add_payroll_screen(django_apps, None)
        migration.add_payroll_screen(django_apps, None)   # 2 回流しても増えない
        menus = {s.store_id: s.tablet_menu for s in StoreSettings.objects.all()}
        self.assertEqual(menus[self.store.id], ["/floor", "/attendance", "/payroll"])
        self.assertEqual(menus[other.store.id], ["/floor", "/sales"])     # 出勤・退勤を出していなかった店舗はそのまま
        self.assertEqual(menus[third.store.id], [])                        # 未設定（既定）はそのまま。既定に /payroll が入っている
        self.store.settings.refresh_from_db()
        self.assertEqual(tablet.resolve_menu(self.store), ["/floor", "/attendance", "/payroll"])
