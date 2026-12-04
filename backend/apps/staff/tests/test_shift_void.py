"""
勤怠の取り消し（押し間違い・二重の出勤など）: 勤務の記録を消し、消した内容を操作履歴に残す。

- ほかの人の勤怠を操作できる人（attendance.manage）だけ。別の店舗・別の会社の勤務の ID は 404。
- その日の分をもうお渡ししていて、取り消すと払いすぎになるときは断る（先にお渡しを取り消す）。
  同じ日の別の勤務で渡した額がまかなえるとき（お渡しのあとに間違えてもう一度出勤した、など）は取り消せる。
金額・時給はこのテストの中で決めた値（テスト用データ）で、アプリの定数ではない。
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounting.models import CastContract
from apps.core.business_date import business_date_now
from apps.core.models import AuditLog
from apps.core.testing import add_employee, client_for, make_store, standard_fixture
from apps.staff.models import EmployeePayment, Shift, ShiftBreak, ShiftCorrection

from .test_attendance_board import BOARD, MONEY_WORDS, AttendanceBoardBase, all_keys, at, key


class ShiftVoidTests(AttendanceBoardBase):
    def void(self, shift_id, client=None, **body):
        return (client or self.manager).post(f"{BOARD}/shifts/{shift_id}/void", body, format="json", **key())

    def test_void_mistaken_clock_in(self):
        """間違えて押した出勤を取り消す: 勤務が消えて未出勤に戻り、もう一度出勤を押せる。"""
        r = self.manager.post("/api/staff/shifts/clock-in", {"employee_id": self.e["cast1"].id}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        shift_id = r.json()["id"]
        ShiftBreak.objects.create(shift_id=shift_id, started_at=self.NOW)
        self.assertEqual(self.row("cast1")["status"], "on_break")
        r = self.void(shift_id, reason="出勤の押し間違い")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual((body["id"], body["employee_name"], body["business_date"], body["clock_in_time"], body["clock_out_time"], body["voided"]),
                         (shift_id, "cast1", "2026-11-20", "23:30", None, True))
        # 金額に関わる項目は返さない
        self.assertEqual([k for k in all_keys(body) if any(w in k for w in MONEY_WORDS)], [])
        self.assertFalse(Shift.objects.filter(id=shift_id).exists())
        self.assertFalse(ShiftBreak.objects.filter(shift_id=shift_id).exists())
        row = self.row("cast1")
        self.assertEqual((row["status"], row["open_shift_id"], row["shifts"]), ("off", None, []))
        # 消した内容は操作履歴に残る
        log = AuditLog.objects.get(action="shift.void")
        self.assertEqual((log.target_type, log.target_id, log.user, log.store), ("Shift", str(shift_id), self.fx.users["manager"], self.store))
        self.assertEqual((log.changes["employee"], log.changes["reason"], log.changes["clock_out"], len(log.changes["breaks"])),
                         ("cast1", "出勤の押し間違い", None, 1))
        # もう一度、出勤を押せる
        self.assertEqual(self.manager.post("/api/staff/shifts/clock-in", {"employee_id": self.e["cast1"].id}, format="json", **key()).status_code, 201)

    def test_void_finished_shift_of_a_past_day(self):
        s = Shift.objects.create(employee=self.e["cast2"], store=self.store, business_date=date(2026, 11, 18), clock_in=at(2026, 11, 18, 20),
                                 clock_out=at(2026, 11, 19, 1), send_count=2)
        self.assertEqual(self.times(s.id, date="2026-11-18", clock_in_time="20:00", clock_out_time="01:30", reason="時間の訂正").status_code, 200)
        r = self.void(s.id)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["date"], r.json()["clock_in_time"], r.json()["clock_out_time"]), ("2026-11-18", "20:00", "01:30"))
        self.assertFalse(Shift.objects.filter(id=s.id).exists())
        self.assertFalse(ShiftCorrection.objects.filter(shift_id=s.id).exists())
        self.assertEqual(self.row("cast2", query="?date=2026-11-18")["shifts"], [])
        log = AuditLog.objects.get(action="shift.void")
        # 理由を入れなければ「押し間違い」。直した履歴・送り件数も残す
        self.assertEqual((log.changes["reason"], log.changes["send_count"], [c["reason"] for c in log.changes["corrections"]]), ("押し間違い", 2, ["時間の訂正"]))
        # もう無い勤務は 404
        self.assertEqual(self.void(s.id).status_code, 404)

    def test_only_people_who_manage_attendance(self):
        """キャスト本人・スタッフのログインでは、自分の勤怠でも取り消せない。"""
        s = Shift.objects.create(employee=self.e["cast1"], store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20))
        self.assertEqual(self.void(s.id, self.cast).status_code, 403)
        self.assertEqual(self.void(s.id, client_for(self.fx.users["staff"], self.store)).status_code, 403)
        self.assertTrue(Shift.objects.filter(id=s.id).exists())
        self.assertEqual(self.void(s.id, client_for(self.fx.users["owner"], self.store)).status_code, 200)

    def test_other_store_shift_is_rejected(self):
        """別の会社・同じ会社の別の店舗の勤務の ID は受け付けない（消えない）。"""
        other = standard_fixture("s9", company_code="c9")
        theirs = Shift.objects.create(employee=other.employees["cast1"], store=other.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20))
        sister = make_store("s2", company=self.fx.company)
        helper = add_employee(sister, "helper")
        sisters = Shift.objects.create(employee=helper, store=sister.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20))
        for s in (theirs, sisters):
            self.assertEqual(self.void(s.id).status_code, 404)
        self.assertEqual(Shift.objects.filter(id__in=[theirs.id, sisters.id]).count(), 2)
        self.assertFalse(AuditLog.objects.filter(action="shift.void").exists())
        # 所属していない店舗としては呼べない
        self.assertEqual(self.void(theirs.id, client_for(self.fx.users["manager"], other.store)).status_code, 403)

    def test_double_tap_voids_once(self):
        s = Shift.objects.create(employee=self.e["cast1"], store=self.store, business_date=self.TODAY, clock_in=at(2026, 11, 20, 20))
        k = key()
        a = self.manager.post(f"{BOARD}/shifts/{s.id}/void", {"reason": "押し間違い"}, format="json", **k)
        b = self.manager.post(f"{BOARD}/shifts/{s.id}/void", {"reason": "押し間違い"}, format="json", **k)
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        self.assertEqual(a.json(), b.json())
        self.assertEqual(AuditLog.objects.filter(action="shift.void").count(), 1)


class ShiftVoidAfterPayoutTests(APITestCase):
    """お渡し（日払い）が済んでいる日の勤怠。"""

    def setUp(self):
        self.fx = standard_fixture()
        self.store = self.fx.store
        self.manager = client_for(self.fx.users["manager"], self.store)
        self.cast1 = self.fx.employees["cast1"]   # 時給 1,500
        self.bd = business_date_now(self.store)

    def work(self, emp, *, ago, minutes):
        """ago 分前に終わった minutes 分の勤務。"""
        end = timezone.now() - timedelta(minutes=ago)
        return Shift.objects.create(employee=emp, store=self.store, business_date=self.bd, clock_in=end - timedelta(minutes=minutes), clock_out=end)

    def void(self, shift_id):
        return self.manager.post(f"{BOARD}/shifts/{shift_id}/void", {}, format="json", **key())

    def pay(self, emp):
        r = self.manager.post("/api/staff/daily-payouts/pay", {"employee_id": emp.id}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def test_paid_shift_cannot_be_voided_until_the_payout_is_undone(self):
        s = self.work(self.cast1, ago=10, minutes=120)   # 3,000 円
        paid = self.pay(self.cast1)
        self.assertEqual(Decimal(paid["amount"]), Decimal(3000))
        r = self.void(s.id)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "shift_paid"))
        # 断る文にも金額は出さない
        self.assertNotIn("3,000", r.json()["error"]["message"])
        self.assertNotIn("3000", r.json()["error"]["message"])
        self.assertTrue(Shift.objects.filter(id=s.id).exists())
        # お渡しを取り消せば、勤怠も取り消せる
        r = self.manager.post(f"/api/cash/movements/{paid['cash_movement_id']}/void", {"reason": "押し間違い"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(EmployeePayment.objects.get(id=paid["payment_id"]).is_voided)
        self.assertEqual(self.void(s.id).status_code, 200)
        self.assertFalse(Shift.objects.filter(id=s.id).exists())

    def test_second_mistaken_shift_after_payout_can_be_voided(self):
        """退勤してお渡ししたあとに、間違えてもう一度出勤を押した: あとの勤務だけ取り消せる。先の勤務は取り消せない。"""
        first = self.work(self.cast1, ago=30, minutes=120)
        self.pay(self.cast1)
        r = self.manager.post("/api/staff/shifts/clock-in", {"employee_id": self.cast1.id}, format="json", **key())
        self.assertEqual(r.status_code, 201, r.content)
        second = r.json()["id"]
        r = self.void(first.id)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "shift_paid"))
        self.assertEqual(self.void(second).status_code, 200)
        self.assertEqual(list(Shift.objects.filter(employee=self.cast1).values_list("id", flat=True)), [first.id])
        # 渡した記録はそのまま
        self.assertEqual(EmployeePayment.objects.filter(employee=self.cast1, is_voided=False).count(), 1)

    def test_unpaid_day_and_monthly_person_are_not_blocked(self):
        s = self.work(self.cast1, ago=10, minutes=60)
        self.assertEqual(self.void(s.id).status_code, 200)
        # 月払いの人は日払いで渡さないので、その日の分で止めない
        boy = self.fx.employees["staff1"]
        CastContract.objects.create(company=self.fx.company, employee=boy, contract_type="employment", start_date=self.bd - timedelta(days=30),
                                    payment_method="monthly_cash")
        s2 = self.work(boy, ago=10, minutes=60)
        self.assertEqual(self.void(s2.id).status_code, 200)
        self.assertFalse(Shift.objects.filter(employee__in=[self.cast1, boy]).exists())
