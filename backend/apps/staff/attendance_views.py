"""
出勤・退勤の画面（タブレットの「出勤・退勤」）の API。金額は返さない。

  GET  staff/attendance-board?date=           その営業日の一覧（誰が出勤中・退勤済みか、時刻）。rows=0 で見出しだけ
  POST staff/attendance-board/shifts          押し忘れの登録（日付 ＋ 時:分）
  GET  staff/attendance-board/shifts/<id>     勤務 1 件（時刻を直す画面の初期値）
  POST staff/attendance-board/shifts/<id>/times  時刻を直す（日付 ＋ 時:分。退勤を空にすると勤務中に戻す）
  POST staff/attendance-board/shifts/<id>/void   勤怠を取り消す（押し間違いなど。勤務の記録を消し、消した内容を操作履歴に残す）

出勤・退勤・休憩のボタンそのものは、これまでの staff/shifts/clock-in・clock-out・break を使う。
"""
from __future__ import annotations

from datetime import date

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.audit import audit
from apps.core.business_date import current_business_date
from apps.core.exceptions import ApiError
from apps.core.idempotency import idempotent
from apps.core.permissions import CAP_ATTENDANCE_MANAGE, CAP_ATTENDANCE_SELF, StoreCaps

from . import attendance, roles
from .models import Employee, EmployeeStoreAssignment, Shift, ShiftCorrection
from .payroll import send_rate_for
from .views import _own_employee, _send_count, _shift_snapshot

DEFAULT_REASON = "押し忘れ"
DEFAULT_VOID_REASON = "押し間違い"


def _entry_date(request) -> date:
    """時刻の基準の日付（今日より先は不可）。"""
    day = parse_date(str(request.data.get("date") or ""))
    if day is None:
        raise ApiError("validation_error", "日付を選んでください。")
    if day > attendance.anchor_date(request.store, timezone.now()):
        raise ApiError("validation_error", "今日より先の日付には登録できません。")
    return day


def _out_time(request):
    raw = request.data.get("clock_out_time")
    return attendance.parse_hm(raw, "退勤") if raw not in (None, "") else None


def _board_shift(store, shift: Shift) -> dict:
    fresh = Shift.objects.prefetch_related("breaks", "corrections").get(pk=shift.pk)
    return attendance.shift_json(store, fresh, today=current_business_date(store))


class AttendanceBoardView(APIView):
    """出勤・退勤の一覧。ほかの人の勤怠を操作できない人（キャスト本人のログインなど）には自分の行だけ返す。"""

    def get_permissions(self):
        return [StoreCaps(CAP_ATTENDANCE_SELF)]

    def get(self, request):
        store = request.store
        today = current_business_date(store)
        raw = request.query_params.get("date")
        day = parse_date(raw) if raw else today
        if day is None:
            raise ApiError("validation_error", "日付の形式が正しくありません。")
        if day > today:
            raise ApiError("validation_error", "今日より先の日付は表示できません。")
        can_manage = CAP_ATTENDANCE_MANAGE in request.store_access.caps
        own = _own_employee(request)
        if request.query_params.get("rows") == "0":
            return Response({**attendance.board_meta(store, day), "can_manage": can_manage, "own_employee_id": own.id if own else None})
        if can_manage:
            data = attendance.build_board(store, day)
        elif own is not None:
            data = attendance.build_board(store, day, only_employee=own)
        else:
            data = attendance.build_board(store, day)
            data["rows"] = []
            data["totals"] = {"working": 0, "left": 0, "off": 0}
            data["message"] = "ログインユーザーに従業員情報が紐付いていません。"
        data["can_manage"] = can_manage
        data["own_employee_id"] = own.id if own else None
        return Response(data)


class AttendanceShiftCreateView(APIView):
    """
    押し忘れの登録: {employee_id, date, clock_in_time, clock_out_time?, send_count?, reason?}
    退勤を入れないと「いま勤務中」として登録する（今日の分だけ）。
    """

    def get_permissions(self):
        return [StoreCaps(CAP_ATTENDANCE_MANAGE)]

    @idempotent
    @transaction.atomic
    def post(self, request):
        store = request.store
        # この店舗に配属されている（いた）人だけ。別の店舗・別の会社の従業員は登録できない
        try:
            employee_id = int(request.data.get("employee_id"))
        except (TypeError, ValueError):
            raise ApiError("validation_error", "従業員を選んでください。")
        emp = Employee.objects.select_for_update().filter(id=employee_id, company=store.company).first()
        if emp is None or not EmployeeStoreAssignment.objects.filter(employee=emp, store=store).exists():
            raise ApiError("validation_error", "従業員が見つかりません。")
        # 役割がオーナーの人は出勤・退勤を記録しない
        roles.require_attendance(store, emp)
        day = _entry_date(request)
        in_time = attendance.parse_hm(request.data.get("clock_in_time"), "出勤")
        out_time = _out_time(request)
        business_date = attendance.stamp_date(store, day)
        if out_time is None and business_date != current_business_date(store):
            raise ApiError("validation_error", "前の日の勤務は、退勤の時刻も入れてください。")
        clock_in, clock_out = attendance.resolve_times(store, day, in_time, out_time)
        attendance.check_no_conflict(store, emp, clock_in, clock_out)
        reason = (request.data.get("reason") or "").strip() or DEFAULT_REASON
        shift = Shift.objects.create(
            employee=emp, store=store, business_date=business_date, clock_in=clock_in, clock_out=clock_out,
            note=f"{reason}（あとから登録）"[:200], created_by=request.user, send_count=_send_count(request.data.get("send_count") or 0),
        )
        audit(request, "shift.create", target=shift,
              changes={"employee": emp.display_name, "reason": reason, "date": day.isoformat(), "send_count": shift.send_count})
        return Response(_board_shift(store, shift), status=201)


class AttendanceShiftView(APIView):
    """勤務 1 件（時刻だけ）。時刻を直す画面の初期値に使う。"""

    def get_permissions(self):
        return [StoreCaps(CAP_ATTENDANCE_MANAGE)]

    def get(self, request, shift_id):
        shift = Shift.objects.filter(id=shift_id, store=request.store).select_related("employee").first()
        if shift is None:
            raise ApiError("not_found", "勤怠が見つかりません。", status=404)
        return Response({
            **_board_shift(request.store, shift),
            "employee_name": shift.employee.display_name,
            "asks_send_count": send_rate_for(shift.employee, request.store, shift.business_date) is not None,
        })


class AttendanceShiftTimesView(APIView):
    """
    時刻を直す: {date, clock_in_time, clock_out_time?, send_count?, reason}
    退勤を空にすると勤務中に戻す（退勤の押し間違い）。直した履歴（前後の時刻・理由・直した人）を残す。
    """

    def get_permissions(self):
        return [StoreCaps(CAP_ATTENDANCE_MANAGE)]

    @idempotent
    @transaction.atomic
    def post(self, request, shift_id):
        store = request.store
        shift = Shift.objects.select_for_update().filter(id=shift_id, store=store).first()
        if shift is None:
            raise ApiError("not_found", "勤怠が見つかりません。", status=404)
        reason = (request.data.get("reason") or "").strip()
        if not reason:
            raise ApiError("validation_error", "直す理由を選んでください。")
        day = _entry_date(request)
        in_time = attendance.parse_hm(request.data.get("clock_in_time"), "出勤")
        out_time = _out_time(request)
        before = _shift_snapshot(shift)
        old_day = attendance.anchor_date(store, shift.clock_in)
        clock_in, clock_out = attendance.resolve_times(store, day, in_time, out_time, keep_in=shift.clock_in, keep_out=shift.clock_out)
        attendance.check_no_conflict(store, shift.employee, clock_in, clock_out, exclude_id=shift.id)
        shift.clock_in, shift.clock_out = clock_in, clock_out
        if request.data.get("send_count") not in (None, ""):
            shift.send_count = _send_count(request.data["send_count"])
        if day != old_day:
            # 日付を変えたときだけ営業日も動かす（同じ日のままなら、出勤を押したときの営業日を残す）
            shift.business_date = attendance.stamp_date(store, day)
        shift.save()
        attendance.fit_breaks(shift)
        shift = Shift.objects.prefetch_related("breaks", "corrections").get(pk=shift.pk)
        ShiftCorrection.objects.create(shift=shift, before=before, after=_shift_snapshot(shift), reason=reason[:200], corrected_by=request.user)
        audit(request, "shift.correct", target=shift, changes={"reason": reason})
        return Response(_board_shift(store, shift))


class AttendanceShiftVoidView(APIView):
    """
    勤怠の取り消し: {reason?}
    間違えて押した出勤・二重の出勤・別の人の出勤など、勤務そのものが無かったときに使う（時刻が違うだけなら「直す」）。
    勤務の記録を消す（休憩・直した履歴も一緒に消える）。消した内容（時刻・休憩・送り件数・理由・消した人）は操作履歴に残す。
    その日の分をもうお渡ししていて、取り消すと払いすぎになるときは断る（先にお渡しを取り消す）。
    金額は返さない。
    """

    def get_permissions(self):
        return [StoreCaps(CAP_ATTENDANCE_MANAGE)]

    @idempotent
    @transaction.atomic
    def post(self, request, shift_id):
        store = request.store
        # この店舗の勤務だけ（別の店舗・別の会社の勤務の ID は見つからない扱い）
        shift = Shift.objects.select_for_update().filter(id=shift_id, store=store).first()
        if shift is None:
            raise ApiError("not_found", "勤怠が見つかりません（もう取り消されているかもしれません）。", status=404)
        shift = Shift.objects.select_related("employee").prefetch_related("breaks", "corrections").get(pk=shift.pk)
        blocker = attendance.void_blocker(store, shift)
        if blocker:
            raise ApiError("shift_paid", blocker, status=409)
        reason = (request.data.get("reason") or "").strip()[:200] or DEFAULT_VOID_REASON
        tz = attendance.store_tz(store)
        result = {
            "id": shift.id,
            "employee_id": shift.employee_id,
            "employee_name": shift.employee.display_name,
            "business_date": shift.business_date.isoformat(),
            "date": attendance.anchor_date(store, shift.clock_in).isoformat(),
            "clock_in_time": attendance.hm(shift.clock_in, tz),
            "clock_out_time": attendance.hm(shift.clock_out, tz),
            "voided": True,
        }
        changes = {
            "employee": shift.employee.display_name, "reason": reason, **_shift_snapshot(shift),
            "corrections": [{"reason": c.reason, "corrected_at": c.corrected_at.isoformat()} for c in shift.corrections.all()],
        }
        shift_pk = shift.pk
        shift.delete()
        audit(request, "shift.void", target_type="Shift", target_id=shift_pk, changes=changes)
        return Response(result)
