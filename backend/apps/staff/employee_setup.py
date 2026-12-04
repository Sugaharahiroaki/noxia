"""
従業員管理の 1 画面で、人・この店舗の役割・時給・支払い方（契約）・個人のバックをまとめて読み書きする。

これまでは、時給は「従業員管理」、月払いなどの支払い方は「キャスト契約」と画面が分かれていて、
1 人を登録するのに両方の画面で登録する必要があった。ここは新しい保存先を作らず、既存のもの
（Employee / EmployeeStoreAssignment / WageSetting / accounting.CastContract / BackRule）へ 1 つの取引で書く。

操作ごとの権限はこれまでと同じ（送ってきた部分だけ確かめる）:
  人・役割 = employees.edit ／ 時給 = wages.edit ／ 支払い方 = contracts.edit ／ 個人のバック = backs.rules.edit
見せる範囲も同じ: 時給 = wages.view、支払い方 = contracts.edit か tax.view。

取引（transaction）は呼び出し側（ビュー）で張る。会社・店舗はどちらも同じ動きで、店舗ごとの切り替えはない。
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date

from apps.core.audit import audit
from apps.core.business_date import current_business_date
from apps.core.exceptions import ApiError
from apps.core.models import StoreMembership
from apps.core.permissions import CAP_BACK_RULES_EDIT, CAP_CONTRACTS_EDIT, CAP_TAX_VIEW, CAP_WAGES_EDIT, CAP_WAGES_VIEW

from . import payroll, roles
from .models import Employee, EmployeeRole, EmployeeStoreAssignment, Shift, WageSetting
from .serializers import EmployeeSerializer, WageSettingSerializer

EMPLOYEE_FIELDS = ("display_name", "full_name", "hired_on", "left_on", "is_active", "note")
# 契約を新しく作るときの契約区分（「キャスト契約」の画面の最初の値と同じ）。税務区分は契約名称では決まらず、経営者の確認で決まる
DEFAULT_CONTRACT_TYPE = "outsourcing"


# --- 人・配属（従業員の API と共用） ---------------------------------------------
def create_employee(request, fields, role) -> Employee:
    role = role or EmployeeRole.CAST
    if role not in EmployeeRole.values:
        raise ApiError("validation_error", "役割の値が不正です。")
    ser = EmployeeSerializer(data=fields, context={"store": request.store})
    ser.is_valid(raise_exception=True)
    emp = ser.save(company=request.store.company)
    EmployeeStoreAssignment.objects.create(employee=emp, store=request.store, role=role, started_on=emp.hired_on)
    audit(request, "employee.create", target=emp, changes={"display_name": emp.display_name, "role": role})
    return emp


def update_employee(request, emp: Employee, fields) -> None:
    ser = EmployeeSerializer(emp, data=fields, partial=True, context={"store": request.store})
    ser.is_valid(raise_exception=True)
    ser.save()
    if "is_active" in fields and not emp.is_active:
        # 退職: ログインを無効化し、配属も停止する（過去データは残す）
        emp.assignments.update(is_active=False)
        if emp.user_id:
            emp.user.is_active = False
            emp.user.save(update_fields=["is_active"])
            StoreMembership.objects.filter(user=emp.user).update(is_active=False)
    audit(request, "employee.update", target=emp, changes={k: v for k, v in fields.items() if k != "note"})


def set_assignment(request, emp: Employee, role, is_active: bool) -> None:
    """この店舗への配属（役割・有効）。ログインがあれば店舗権限もそろえる。"""
    role = role or EmployeeRole.CAST
    if role not in EmployeeRole.values:
        raise ApiError("validation_error", "役割の値が不正です。")
    EmployeeStoreAssignment.objects.update_or_create(
        employee=emp, store=request.store, defaults={"role": role, "is_active": is_active, "ended_on": None if is_active else timezone.localdate()}
    )
    if emp.user_id:
        # ログインの店舗権限に「オーナー」は無い（店舗管理者と同じにする）
        StoreMembership.objects.update_or_create(
            user=emp.user, store=request.store, defaults={"role": roles.login_role(role), "is_active": is_active and emp.user.is_active})
    audit(request, "employee.assignment", target=emp, changes={"role": role, "is_active": is_active})


# --- 一覧に出す「時給」「支払い方」 -------------------------------------------------
def _wage_json(ws: WageSetting | None) -> dict | None:
    if ws is None:
        return None
    return {"hourly_wage": str(ws.hourly_wage), "per_send_amount": str(ws.per_send_amount), "effective_from": ws.effective_from.isoformat()}


def summary(store, caps, employee_ids) -> dict:
    """
    従業員ごとの今の時給（この店舗）と支払い方（その日に有効な契約）。見る権限のない部分は項目ごと返さない。
      wage: 今日（営業日）に有効な時給。無ければ null（未設定）。wage_next: これから始まる時給（あれば）
      pay: 有効な契約の支払方法。契約が無ければ payment_method は ""（= 日払い。その日の分をその日に渡す）
    """
    from apps.accounting.models import CastContract

    bd = current_business_date(store)
    ids = list(employee_ids)
    rows: dict[int, dict] = {i: {"employee_id": i} for i in ids}
    if CAP_WAGES_VIEW in caps:
        cur: dict[int, WageSetting] = {}
        nxt: dict[int, WageSetting] = {}
        for ws in WageSetting.objects.filter(store=store, employee_id__in=ids).order_by("effective_from", "id"):
            if ws.effective_from <= bd:
                cur[ws.employee_id] = ws  # 適用開始日がいちばん新しいもの（payroll._wage_setting と同じ決め方）
            else:
                nxt.setdefault(ws.employee_id, ws)
        for i in ids:
            rows[i]["wage"] = _wage_json(cur.get(i))
            rows[i]["wage_next"] = _wage_json(nxt.get(i))
    if CAP_CONTRACTS_EDIT in caps or CAP_TAX_VIEW in caps:
        current: dict[int, CastContract] = {}
        qs = (CastContract.objects.filter(company=store.company, employee_id__in=ids, is_active=True, start_date__lte=bd)
              .filter(Q(end_date__isnull=True) | Q(end_date__gte=bd)).order_by("start_date", "id"))
        for c in qs:
            current[c.employee_id] = c  # 開始日がいちばん新しいもの（compensation.contract_for と同じ決め方）
        for i in ids:
            c = current.get(i)
            rows[i]["pay"] = {
                "contract_id": c.id if c else None,
                "payment_method": c.payment_method if c else "",
                "daily_pay_amount": str(c.daily_pay_amount) if c and c.daily_pay_amount is not None else None,
                "contract_type": c.contract_type if c else None,
                "start_date": c.start_date.isoformat() if c else None,
            }
    return {"business_date": bd.isoformat(), "daily_pay_custom": payroll.custom_daily_pay(store), "rows": [rows[i] for i in ids]}


# --- まとめて保存 ------------------------------------------------------------------
def _require(request, cap: str, what: str) -> None:
    if cap not in request.store_access.caps:
        raise ApiError("forbidden", f"{what}を変える権限がありません。", status=403)


def _section(data, name: str):
    """data の一部分（無ければ None = 変えない）。形が違えばエラー。"""
    value = data.get(name)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ApiError("validation_error", "送信された内容の形が正しくありません。")
    return value


def _first_day(emp: Employee, store, bd: date) -> date:
    """はじめて時給を入れる人の適用開始日: 入店日・この店舗での最初の勤務日・今日のいちばん早い日（もう働いた日も計算できるように）。"""
    first_shift = Shift.objects.filter(employee=emp, store=store).order_by("business_date").values_list("business_date", flat=True).first()
    return min(d for d in (emp.hired_on, first_shift, bd) if d)


def _save_wage(request, emp: Employee, raw) -> None:
    """時給・送り 1 件の額。値が変わるときだけ履歴を 1 行足す（過去の行は書き換えない）。"""
    _require(request, CAP_WAGES_EDIT, "時給")
    store = request.store
    bd = current_business_date(store)
    given = raw.get("effective_from")
    if given:
        eff = parse_date(str(given))
        if eff is None:
            raise ApiError("validation_error", "時給をいつから使うかの日付が正しくありません。", details={"wage.effective_from": "不正"})
    elif WageSetting.objects.filter(employee=emp, store=store).exists():
        eff = bd
    else:
        eff = _first_day(emp, store, bd)
    ser = WageSettingSerializer(data={"hourly_wage": raw.get("hourly_wage"), "per_send_amount": raw.get("per_send_amount") or "0",
                                      "effective_from": eff.isoformat(), "note": str(raw.get("note") or "")[:200]})
    ser.is_valid(raise_exception=True)
    v = ser.validated_data
    if v["hourly_wage"] < 0:
        raise ApiError("validation_error", "時給は0以上で入力してください。", details={"wage.hourly_wage": "0以上"})
    cur = WageSetting.objects.filter(employee=emp, store=store, effective_from__lte=eff).order_by("-effective_from", "-id").first()
    if cur is not None and cur.hourly_wage == v["hourly_wage"] and cur.per_send_amount == v["per_send_amount"]:
        return  # その日の時給と同じ → 履歴を増やさない
    ws = ser.save(employee=emp, store=store, created_by=request.user)
    audit(request, "wage.set", target=emp, changes={"hourly_wage": ws.hourly_wage, "per_send_amount": ws.per_send_amount, "effective_from": ws.effective_from})


def _contract_start(emp: Employee, bd: date) -> date:
    """
    契約を新しく作るときの開始日。過去の日の支払い方を書き換えないように決める:
      もう勤務がある人 = 今日（営業日）から。まだ勤務のない人 = 入店日と今日の早いほう。
      前に終わった契約がある人は、その終了日の次の日より前にしない。
    """
    from apps.accounting.models import CastContract

    start = bd if Shift.objects.filter(employee=emp, business_date__lt=bd).exists() else min(emp.hired_on or bd, bd)
    last_end = (CastContract.objects.filter(employee=emp, is_active=True, end_date__lt=bd).order_by("-end_date").values_list("end_date", flat=True).first())
    if last_end is not None:
        start = max(start, last_end + timedelta(days=1))
    return start


def _amount(value):
    """金額の比べ用（空は None）。数字でないものはそのまま返し、保存のときの確かめで断らせる。"""
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return value


def _save_pay(request, emp: Employee, raw) -> None:
    """
    支払い方（日払い・月払い など）と契約区分。その日に有効な契約があれば直し、無ければ作る。
    入力の確かめ・税務区分の確認のやり直し・操作履歴は「キャスト契約」の画面と同じ（accounting.contracts）。
    """
    _require(request, CAP_CONTRACTS_EDIT, "支払い方")
    from apps.accounting import contracts as contract_ops
    from apps.accounting.compensation import contract_for

    bd = current_business_date(request.store)
    method = raw.get("payment_method") or "daily_cash"
    fields: dict = {"payment_method": method, "daily_pay_amount": raw.get("daily_pay_amount") if method == "mixed" else None}
    if raw.get("contract_type"):
        fields["contract_type"] = raw["contract_type"]
    cur = contract_for(emp, bd)
    if cur is None:
        fields.setdefault("contract_type", DEFAULT_CONTRACT_TYPE)
        contract_ops.create_contract(request, {**fields, "employee": emp.id, "start_date": _contract_start(emp, bd).isoformat()}, via="employees")
        return
    if (cur.payment_method == method and _amount(fields["daily_pay_amount"]) == _amount(cur.daily_pay_amount)
            and fields.get("contract_type", cur.contract_type) == cur.contract_type):
        return  # 変わっていない → 契約に触らない
    contract_ops.update_contract(request, cur, fields)


def _save_backs(request, emp: Employee, raw) -> None:
    _require(request, CAP_BACK_RULES_EDIT, "バック")
    from . import designation_backs

    if not emp.assignments.filter(store=request.store).exists():
        raise ApiError("forbidden", "この店舗に配属されていない従業員です。", status=403)
    changes = designation_backs.save_employee(request.store, request.user, emp, raw)
    if changes:
        audit(request, "back_rule.employee_designation_update", target=emp, changes=changes)


def save(request, emp: Employee | None, data) -> Employee:
    """
    1 人分をまとめて保存する（emp が None なら新しく登録）。data の各部分は、無ければ変えない:
      employee: {display_name, full_name, hired_on, left_on, is_active, note}
      role / assigned: この店舗での役割・配属
      wage: {hourly_wage, per_send_amount, effective_from?}
      pay: {payment_method, daily_pay_amount?, contract_type?}
      backs: [{target, value}]（個人の「会計の%」のバック）
    """
    if not isinstance(data, dict):
        raise ApiError("validation_error", "送信された内容の形が正しくありません。")
    store = request.store
    person = _section(data, "employee")
    fields = {k: person[k] for k in EMPLOYEE_FIELDS if k in person} if person else {}
    for k in ("hired_on", "left_on"):
        if fields.get(k) == "":
            fields[k] = None
    if emp is None:
        display = str(fields.get("display_name") or "").strip()
        if not display:
            raise ApiError("validation_error", "名前（表示名・源氏名）を入力してください。", details={"employee.display_name": "必須"})
        fields["display_name"] = display
        fields["full_name"] = str(fields.get("full_name") or "").strip() or display
        # 同じ名前の人がこの店舗にもういる → 二重に登録しない（もう一度「保存」を押したとき・登録済みに気づかなかったとき）
        if Employee.objects.filter(company=store.company, display_name=display, is_active=True,
                                   assignments__store=store, assignments__is_active=True).exists():
            raise ApiError("duplicate_employee", f"「{display}」さんはすでにこの店舗に登録されています。一覧の「編集」から直してください。", status=409,
                           details={"employee.display_name": "登録済み"})
        emp = create_employee(request, fields, data.get("role"))
    else:
        if fields:
            update_employee(request, emp, fields)
        if "role" in data or "assigned" in data:
            current = emp.assignments.filter(store=store).first()
            role = data.get("role") or (current.role if current else EmployeeRole.CAST)
            assigned = bool(data["assigned"]) if "assigned" in data else (current.is_active if current else True)
            set_assignment(request, emp, role, assigned and emp.is_active)
    wage = _section(data, "wage")
    if wage is not None:
        _save_wage(request, emp, wage)
    pay = _section(data, "pay")
    if pay is not None:
        _save_pay(request, emp, pay)
    if data.get("backs") is not None:
        _save_backs(request, emp, data["backs"])
    return emp
