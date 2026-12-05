"""
出勤・退勤の画面（タブレットの「出勤・退勤」）用の処理。

- この画面は「誰が出勤中か・退勤したか」と時刻だけを扱う。時給・バック・お渡し額などの金額は出さない
  （金額は「給与・支払い」の画面 = daily-payouts / statements の API）。
  ドライバーの送りは件数だけ（asks_send_count = 退勤のときに件数を聞く人か）。送り 1 件の額は返さない。
- 押し忘れの登録・時刻の直しは「日付 ＋ 時:分」で受け取り、実際の日時はここで決める。
  営業日の切替時刻（例 06:00）より前の時刻は、その日付の翌日の暦日として扱う（12/1 の 1:30 = 12/2 01:30）。
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta

from django.utils import timezone

from apps.core.business_date import business_date_for, business_date_now, current_business_date, store_tz
from apps.core.exceptions import ApiError

from .models import Employee, EmployeeRole, EmployeeStoreAssignment, Shift
from .payroll import send_rate_for, shift_minutes

# いまより先の時刻も受け付ける（閉店の見込みの時刻で先に退勤にして、お渡し・レジ締めを済ませる、など）。
# 選び間違い（日付の選び違いなど）を止めるため、いまからこの時間より先は断る
FUTURE_LIMIT = timedelta(hours=24)
ROLE_ORDER = {"cast": 0, "staff": 1, "manager": 2, "owner": 3}
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def switch_time(store) -> time:
    settings = getattr(store, "settings", None)
    return settings.business_day_switch_time if settings else time(6, 0)


def parse_hm(value, label: str) -> time:
    m = _TIME_RE.match(str(value or "").strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ApiError("validation_error", f"{label}の時刻を選んでください。")
    return time(int(m.group(1)), int(m.group(2)))


def hm(dt: datetime | None, tz) -> str | None:
    return dt.astimezone(tz).strftime("%H:%M") if dt else None


def anchor_date(store, dt: datetime) -> date:
    """その日時が属する日付（営業日の切替時刻で区切る。レジの開閉は見ない）。"""
    return business_date_for(dt, switch_time(store), store_tz(store))


def resolve_at(store, day: date, t: time) -> datetime:
    """日付 day の t 時（切替時刻より前の時刻は翌日の暦日）。"""
    dt = datetime.combine(day, t, tzinfo=store_tz(store))
    return dt + timedelta(days=1) if t < switch_time(store) else dt


def resolve_times(store, day: date, in_time: time, out_time: time | None, *, keep_in: datetime | None = None, keep_out: datetime | None = None):
    """
    日付 ＋ 出勤・退勤の時:分 から実際の日時を決める。
    keep_in / keep_out: いまの記録。時:分が同じなら秒まで元のまま残す（退勤だけ直したときに出勤を動かさない）。
    いまより先の時刻でもよい（見込みの退勤）。24 時間より先だけ断る。
    """
    tz = store_tz(store)
    clock_in = resolve_at(store, day, in_time)
    if keep_in is not None and hm(keep_in, tz) == in_time.strftime("%H:%M") and anchor_date(store, keep_in) == day:
        clock_in = keep_in
    clock_out = None
    if out_time is not None:
        if out_time == in_time:
            raise ApiError("validation_error", "出勤と退勤が同じ時刻です。時刻を選び直してください。")
        clock_out = resolve_at(store, day, out_time)
        if clock_out <= clock_in:
            # 切替時刻をまたぐ勤務（22:00 〜 翌 7:00 など）
            clock_out += timedelta(days=1)
        if keep_out is not None and hm(keep_out, tz) == out_time.strftime("%H:%M") and abs(keep_out - clock_out) < timedelta(minutes=1):
            clock_out = keep_out
    limit = timezone.now() + FUTURE_LIMIT
    if clock_in > limit:
        raise ApiError("validation_error", "出勤の時刻が 24 時間より先です。日付と時刻を確かめてください。")
    if clock_out is not None and clock_out > limit:
        raise ApiError("validation_error", "退勤の時刻が 24 時間より先です。日付と時刻を確かめてください。")
    return clock_in, clock_out


def stamp_date(store, day: date) -> date:
    """
    新しく登録する勤務の営業日。「今日」の分は、出勤ボタンと同じくいまの営業日（レジを締めるまで同じ営業日）に付ける。
    """
    return current_business_date(store) if day == business_date_now(store) else day


def overlapping(store, employee, clock_in: datetime, clock_out: datetime | None, *, exclude_id: int | None = None) -> Shift | None:
    """同じ人の、時間が重なる勤務（この店舗）。"""
    qs = Shift.objects.filter(store=store, employee=employee)
    if exclude_id:
        qs = qs.exclude(id=exclude_id)
    if clock_out is not None:
        qs = qs.filter(clock_in__lt=clock_out)
    for s in qs.order_by("-clock_in")[:50]:
        if s.clock_out is None or s.clock_out > clock_in:
            return s
    return None


def check_no_conflict(store, employee, clock_in: datetime, clock_out: datetime | None, *, exclude_id: int | None = None):
    tz = store_tz(store)
    if clock_out is None:
        open_qs = Shift.objects.filter(employee=employee, clock_out__isnull=True)
        if exclude_id:
            open_qs = open_qs.exclude(id=exclude_id)
        if open_qs.exists():
            raise ApiError("already_clocked_in", f"{employee.display_name}さんは既に出勤中です。先に退勤の時刻を入れてください。", status=409)
    other = overlapping(store, employee, clock_in, clock_out, exclude_id=exclude_id)
    if other is not None:
        span = f"{hm(other.clock_in, tz)}〜{hm(other.clock_out, tz) or '勤務中'}"
        raise ApiError("shift_overlap", f"{employee.display_name}さんは、その時間にもう勤務があります（{other.business_date.month}/{other.business_date.day} {span}）。", status=409)


def fit_breaks(shift: Shift):
    """時刻を直したあと、勤務時間の外に出た休憩を合わせる（外に出た分は切る・全部外なら消す・退勤したら休憩も終える）。"""
    for b in shift.breaks.all():
        start = max(b.started_at, shift.clock_in)
        end = b.ended_at
        if shift.clock_out is not None:
            end = min(end, shift.clock_out) if end is not None else shift.clock_out
        if end is not None and end <= start:
            b.delete()
            continue
        if start != b.started_at or end != b.ended_at:
            b.started_at, b.ended_at = start, end
            b.save(update_fields=["started_at", "ended_at"])


def void_blocker(store, shift: Shift) -> str | None:
    """
    この勤務を取り消せない理由（取り消せるなら None）。
    その営業日の分をもうお渡ししていて、この勤務を消すと渡した額のほうが多くなる（払いすぎになる）ときは断る。
    同じ日に別の勤務があって、渡した額がそちらの分でまかなえるときは取り消せる（退勤してお渡ししたあとに、間違えてもう一度出勤を押した、など）。
    月払いの人・その日に額を決める日払いの人は、その日の勤務と渡した額が 1 対 1 で対応しないので、ここでは止めない（支払集計の残額に出る）。
    金額は画面に返さない（出勤・退勤の画面には金額を出さない）。
    """
    from apps.core.money import D

    from . import payroll

    if payroll.pay_plan(shift.employee, shift.business_date, store)["kind"] not in ("daily", "daily_settlement"):
        return None
    info = payroll.daily_payout(store, shift.employee, shift.business_date)
    settled = D(info["settled_amount"])
    if settled <= 0:
        return None
    pay = payroll.shift_pay(shift, payroll.shift_minutes(shift))
    if D(info["gross_amount"]) - pay["amount"] - pay["send_amount"] >= settled:
        return None
    day = shift.business_date
    return (f"{shift.employee.display_name}さんの {day.month}/{day.day} の分は、もうお渡し済みです。"
            "この勤怠を取り消すと払いすぎになるので、先に「給与・支払い」でお渡しを取り消してください。")


def shift_json(store, shift: Shift, *, today: date, now=None) -> dict:
    """勤務 1 件（時刻だけ。金額は入れない）。"""
    tz = store_tz(store)
    return {
        "id": shift.id,
        "employee_id": shift.employee_id,
        "business_date": shift.business_date.isoformat(),
        # 時刻の基準の日付（「時間を直す」の日付の初期値）
        "date": anchor_date(store, shift.clock_in).isoformat(),
        "clock_in": shift.clock_in.isoformat(),
        "clock_out": shift.clock_out.isoformat() if shift.clock_out else None,
        "clock_in_time": hm(shift.clock_in, tz),
        "clock_out_time": hm(shift.clock_out, tz),
        "on_break": any(b.ended_at is None for b in shift.breaks.all()),
        "worked_minutes": shift_minutes(shift, now),
        # ドライバーの送り件数（件数だけ。金額は返さない）
        "send_count": shift.send_count,
        "corrected": len(shift.corrections.all()) > 0,
        # 前の営業日から出勤のまま（退勤の押し忘れかもしれない）
        "carried_over": shift.clock_out is None and shift.business_date < today,
    }


def board_employees(store, day: date, *, today: date) -> list[tuple[Employee, str]]:
    """
    画面に出す人と役割: この店舗に配属中の在籍者 ＋ その営業日にこの店舗で勤務した人 ＋（今日なら）出勤中のままの人。
    役割がオーナーの人は出勤・退勤を押さないので出さない（役割を変える前の勤務がその日にある・出勤中のまま、のときだけ出る）。
    """
    roles = dict(
        EmployeeStoreAssignment.objects.filter(store=store, is_active=True, employee__is_active=True, employee__company=store.company)
        .values_list("employee_id", "role")
    )
    ids = {i for i, role in roles.items() if role != EmployeeRole.OWNER}
    ids |= set(Shift.objects.filter(store=store, business_date=day).values_list("employee_id", flat=True))
    if day == today:
        ids |= set(Shift.objects.filter(store=store, clock_out__isnull=True).values_list("employee_id", flat=True))
    missing = ids - set(roles)
    if missing:
        roles.update(EmployeeStoreAssignment.objects.filter(store=store, employee_id__in=missing).values_list("employee_id", "role"))
    emps = Employee.objects.filter(id__in=ids, company=store.company)
    rows = [(e, roles.get(e.id, "staff")) for e in emps]
    rows.sort(key=lambda r: (ROLE_ORDER.get(r[1], 9), r[0].display_name, r[0].id))
    return rows


def board_meta(store, day: date) -> dict:
    """一覧の見出しと、時刻を選ぶ画面に要るもの（切替時刻・今日の日付）。"""
    today = current_business_date(store)
    now = timezone.now()
    now_date = business_date_now(store)
    return {
        "business_date": today.isoformat(),
        "date": day.isoformat(),
        "is_today": day == today,
        # 時刻で決まる今日（レジを締めていなくても切替時刻で変わる）。これより先の日付には登録できない
        "now_date": now_date.isoformat(),
        # この一覧から押し忘れを登録するときの日付の初期値
        "entry_date": (now_date if day == today else day).isoformat(),
        "switch_time": switch_time(store).strftime("%H:%M"),
        "server_now": now.isoformat(),
    }


def build_board(store, day: date, *, only_employee: Employee | None = None) -> dict:
    """
    その営業日の出勤・退勤の一覧。
    only_employee: 自分の分だけ見られる人（ほかの人の勤怠を操作できない人）はその人の行だけ。
    """
    today = current_business_date(store)
    now = timezone.now()
    people = board_employees(store, day, today=today)
    if only_employee is not None:
        people = [(e, r) for e, r in people if e.id == only_employee.id]
    ids = [e.id for e, _r in people]
    by_emp: dict[int, list[Shift]] = {i: [] for i in ids}
    for s in Shift.objects.filter(store=store, business_date=day, employee_id__in=ids).prefetch_related("breaks", "corrections").order_by("clock_in"):
        by_emp[s.employee_id].append(s)
    open_by_emp: dict[int, Shift] = {}
    elsewhere: dict[int, str] = {}
    if day == today:
        for s in Shift.objects.filter(store=store, clock_out__isnull=True, employee_id__in=ids).prefetch_related("breaks", "corrections").order_by("clock_in"):
            open_by_emp[s.employee_id] = s
        # 同じ会社の別の店舗で出勤中の人（この店舗では出勤を押せない）
        for s in Shift.objects.filter(clock_out__isnull=True, employee_id__in=ids).exclude(store=store).select_related("store"):
            elsewhere[s.employee_id] = s.store.name
    rows = []
    for emp, role in people:
        shifts = by_emp[emp.id]
        open_shift = open_by_emp.get(emp.id) or next((s for s in shifts if s.clock_out is None), None)
        if open_shift is not None:
            status = "on_break" if any(b.ended_at is None for b in open_shift.breaks.all()) else "working"
        elif shifts:
            status = "left"
        else:
            status = "off"
        listed = list(shifts)
        if open_shift is not None and all(s.id != open_shift.id for s in listed):
            listed.insert(0, open_shift)  # 前の営業日から出勤のままの勤務
        rows.append({
            "employee_id": emp.id,
            "employee_name": emp.display_name,
            "role": role,
            "status": status,
            "open_shift_id": open_shift.id if open_shift else None,
            # 出勤・押し忘れの登録ができる人か（役割がオーナーの人はできない。残っている勤務の退勤・直しだけ）
            "can_clock_in": role != EmployeeRole.OWNER,
            # 退勤のときに送り件数を聞く人（送り 1 件の額が設定されているドライバー）。額そのものは返さない
            "asks_send_count": send_rate_for(emp, store, day) is not None,
            "shifts": [shift_json(store, s, today=today, now=now) for s in listed],
            "other_store": elsewhere.get(emp.id),
        })
    return {
        **board_meta(store, day),
        "rows": rows,
        "totals": {
            "working": sum(1 for r in rows if r["status"] in ("working", "on_break")),
            "left": sum(1 for r in rows if r["status"] == "left"),
            "off": sum(1 for r in rows if r["status"] == "off"),
        },
    }
