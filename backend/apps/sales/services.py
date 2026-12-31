"""
伝票・会計のサービス層。金額の確定はすべてここ（サーバー側）で行う。
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from apps.cash.services import require_open_business_day
from apps.core.business_date import align_to_unit, store_tz
from apps.core.exceptions import ApiError
from apps.core.ids import format_public_id
from apps.core.models import Store
from apps.core.money import D, ZERO, round_yen
from apps.inventory.services import record_sale, reverse_sale
from apps.staff import backs as backs_svc
from apps.staff.models import BackEntry, BackEntryStatus, Employee

from .models import (
    FEE_LINE_TYPES, Checkout, CheckoutStatus, CourseEntry, CourseEvent, LineStatus, LineType, OrderLine, OrderLineBackTarget, Payment,
    PaymentMethod, Receivable, ReceivableCollection, Refund, Visit, VisitStatus,
)
from .pricing import RATE_METHODS, compute_totals, has_method_rates, line_inputs_from_orderlines, rate_method_for_payments


# --- 共通 ---------------------------------------------------------------------
def allocate_number(store: Store, field: str) -> int:
    """店舗行をロックして連番を採番する（店舗内で一意）。"""
    locked = Store.objects.select_for_update().get(pk=store.pk)
    number = getattr(locked, field)
    setattr(locked, field, number + 1)
    locked.save(update_fields=[field])
    return number


def store_settings(store):
    from apps.core.models import StoreSettings

    st, _ = StoreSettings.objects.get_or_create(store=store)
    return st


def course_amount(st, course_price: Decimal, guest_count: int) -> Decimal:
    if st.price_basis == "per_person":
        return D(course_price) * Decimal(guest_count)
    return D(course_price)


def set_start_time(st, store: Store, at):
    """
    セットの開始時刻。店舗設定の単位（5 分など）にそろえる（10:32 入店 → 切り上げ 10:35 ／ 切り捨て 10:30）。
    単位が 1 分（既定）なら入店した時刻のまま。
    """
    return align_to_unit(at, st.set_time_unit, st.set_time_rounding, store_tz(store))


def table_time_base(visit: Visit) -> CourseEntry | None:
    """
    卓の時間のもとになるセット: 会計前の時間制のセットのうち、最初に始まったもの（無ければ None）。
    全員が退店したセット・ほかのセットだけ延長して置いていかれたセット（帰った人）は除く
    （11:00〜12:00 に延長した卓に 11:30 に合流した人は、12:00 まで）。残るセットが無ければ、従来どおり最初に始まったもの。
    """
    from .alarms import timer_off_ids

    entries = list(visit.course_entries.filter(is_active=True, is_unlimited=False, planned_end_at__isnull=False)
                   .order_by("started_at", "id").prefetch_related("guests"))
    off = timer_off_ids(entries)
    return next((e for e in entries if e.id not in off), entries[0] if entries else None)


def _employee_in_store(store: Store, employee_id) -> Employee | None:
    if employee_id in (None, ""):
        return None
    emp = Employee.objects.filter(id=employee_id, company=store.company).first()
    if emp is None:
        raise ApiError("validation_error", "この店舗で利用できない従業員が指定されました。")
    return emp


def _lock_visit(visit_id, store) -> Visit:
    visit = Visit.objects.select_for_update().filter(id=visit_id, store=store).first()
    if visit is None:
        raise ApiError("not_found", "伝票が見つかりません。", status=404)
    return visit


def _require_no_terminal_payment(visit: Visit, exclude_id=None, line_ids=None):
    """決済端末でカード読み取り待ちの伝票は、二重請求を防ぐため手入力の会計や、送った明細の取消をさせない。"""
    from apps.terminals.models import ACTIVE_TERMINAL_STATUSES, TerminalPayment

    qs = TerminalPayment.objects.filter(visit=visit, status__in=ACTIVE_TERMINAL_STATUSES)
    if exclude_id:
        qs = qs.exclude(id=exclude_id)
    for tp in qs:
        if line_ids is None or set(int(x) for x in line_ids) & set(tp.line_ids or []):
            raise ApiError("terminal_busy", "この伝票は決済端末で処理中です。端末の結果を待つか、会計画面でキャンセルしてください。", status=409)


def _require_open(visit: Visit):
    if visit.status != VisitStatus.OPEN:
        raise ApiError("visit_closed", "この伝票は会計済み（または取消済み）のため変更できません。", status=409)


# --- 入店 ---------------------------------------------------------------------
@transaction.atomic
def open_visit(store: Store, user, data: dict) -> Visit:
    from apps.catalog.models import Course, Table

    st = store_settings(store)
    table = Table.objects.filter(store=store, id=data.get("table_id"), is_active=True).first()
    if table is None:
        raise ApiError("validation_error", "卓を選択してください。")
    entries_in = data.get("entries") or []
    if not entries_in:
        raise ApiError("validation_error", "コースを1つ以上選択してください。")
    day = require_open_business_day(store)
    # 入店時刻 = セットの開始時刻（店舗設定で 5 分単位などにそろえる。経過時間もここから数える）
    opened_at = data.get("opened_at") or set_start_time(st, store, timezone.now())
    primary = _employee_in_store(store, data.get("primary_employee_id"))
    customer = None
    if data.get("customer_id"):
        from apps.customers.services import get_customer_for_store

        customer = get_customer_for_store(store, data["customer_id"])
    guest_count = sum(int(e.get("guest_count") or 1) for e in entries_in)
    guests_in = _parse_guests(store, st, data.get("guests"), entries_in)
    visit = Visit.objects.create(
        store=store, business_date=day.date, slip_number=allocate_number(store, "next_slip_number"), table=table,
        opened_at=opened_at, guest_count=guest_count, customer=customer, customer_name=(data.get("customer_name") or "")[:80],
        primary_employee=primary, note=(data.get("note") or "")[:300], created_by=user,
    )
    entries = []
    for e in entries_in:
        course = Course.objects.filter(store=store, id=e.get("course_id"), is_active=True).first()
        if course is None:
            raise ApiError("validation_error", "この店舗で利用できないコースが指定されました。")
        entries.append(_add_entry(visit, st, course, e, user, default_started_at=opened_at))
    _create_guests(visit, st, user, guests_in, entries, start_seq=1)
    return visit


GUEST_DESIGNATIONS = ("", "nomination", "jounai", "yobi", "douhan")


def _parse_guests(store: Store, st, raw, entries_in: list) -> list[dict]:
    """
    客ごとの指定 [{label?, employee_id?, designation?, entry_index?, yobi_employee_id?}] を検証する。None / 空なら客の行を作らない（従来の動き）。
    指定するなら全員分（各セットの人数ぶん）を渡す。料金が未設定の指定は、伝票を作る前に拒否する。
    yobi_employee_id: 同伴のお客様に、呼びも一緒に付ける（同伴ではバックを付けず、呼びでバックを付ける店がある）。
    呼びのキャストは同伴のキャストと同じ人でも別の人でもよい。同伴でない指定と一緒には付けない（呼びは designation=yobi で付ける）。
    """
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ApiError("validation_error", "お客様の指定の形式が正しくありません。")
    counts = [int(e.get("guest_count") or 1) for e in entries_in]
    used = [0] * len(counts)
    out = []
    for g in raw:
        if not isinstance(g, dict):
            raise ApiError("validation_error", "お客様の指定の形式が正しくありません。")
        try:
            idx = int(g.get("entry_index") or 0)
        except (TypeError, ValueError):
            raise ApiError("validation_error", "お客様のセットの指定が正しくありません。")
        if idx < 0 or idx >= len(counts):
            raise ApiError("validation_error", "お客様のセットの指定が正しくありません。")
        used[idx] += 1
        designation = g.get("designation") or ""
        if designation not in GUEST_DESIGNATIONS:
            raise ApiError("validation_error", "本指名・場内・呼び・同伴の指定が正しくありません。")
        emp = _employee_in_store(store, g.get("employee_id"))
        if designation:
            if emp is None:
                raise ApiError("validation_error", "本指名・場内・呼び・同伴は、キャストを選んでから指定してください。")
            fee_setting(st, designation)  # 未設定なら fee_unset
        yobi_emp = None
        if g.get("yobi_employee_id") not in (None, ""):
            if designation != "douhan":
                raise ApiError("validation_error", "呼びを一緒に付けられるのは、同伴のお客様だけです。")
            yobi_emp = _employee_in_store(store, g.get("yobi_employee_id"))
            fee_setting(st, "yobi")  # 呼びを使わない店・料金が未設定なら拒否
        out.append({"entry_index": idx, "label": (g.get("label") or "")[:60], "employee": emp, "designation": designation,
                    "yobi_employee": yobi_emp})
    if used != counts:
        raise ApiError("validation_error", "お客様の指定の人数が、セットの人数と合っていません。")
    return out


def _create_guests(visit: Visit, st, user, guests_in: list[dict], entries: list, *, start_seq: int, joined_at=None) -> list:
    """joined_at: 途中合流の人が実際に来た時刻（セットの時間を卓に合わせても、来た時刻は残す）。省くとセットの開始時刻。"""
    from .models import VisitGuest

    created = []
    seq = start_seq
    for g in guests_in:
        entry = entries[g["entry_index"]]
        fee_line = _create_fee_line(visit, st, user, g["designation"], g["employee"]) if g["designation"] else None
        if g.get("yobi_employee"):
            # 同伴と一緒の呼び。卓詳細の「＋呼び」と同じ明細（客の行の fee_line は同伴のまま）
            _create_fee_line(visit, st, user, "yobi", g["yobi_employee"])
        created.append(VisitGuest.objects.create(
            visit=visit, store=visit.store, seq=seq, label=g["label"], course_entry=entry, employee=g["employee"],
            designation=g["designation"], fee_line=fee_line, joined_at=joined_at or entry.started_at,
        ))
        seq += 1
    return created


def preview_visit(store: Store, data: dict) -> dict:
    """
    入店ウィザードの金額表示用。保存せずに、open_visit と同じ規則でセット・指名・同伴の明細を組み立てて見積もる。
    画面はこの値をそのまま出す（画面で掛け算しない）。
    """
    from apps.catalog.models import Course

    from .pricing import LineInput

    st = store_settings(store)
    entries_in = data.get("entries") or []
    if not entries_in:
        raise ApiError("validation_error", "コースを1つ以上選択してください。")
    lines = []
    inputs = []
    chosen = []
    for e in entries_in:
        course = Course.objects.filter(store=store, id=e.get("course_id"), is_active=True).first()
        if course is None:
            raise ApiError("validation_error", "この店舗で利用できないコースが指定されました。")
        chosen.append(course)
        n = int(e.get("guest_count") or 1)
        if n < 1:
            raise ApiError("validation_error", "人数は1以上で入力してください。")
        price, minutes, charge = entry_terms(course, e)
        amount = course_amount(st, price, n)
        qty = n if st.price_basis == "per_person" else 1
        lines.append({"line_type": "course_set", "name": course.name, "unit_price": str(price), "quantity": qty, "amount": str(amount),
                      "duration_minutes": minutes})
        inputs.append(LineInput(id=None, line_type="course_set", amount=amount, tax_rate=D(course.tax_rate), tax_included=st.prices_include_tax))
        if charge:
            fee = D(course.charge_amount)
            lines.append({"line_type": "charge", "name": "チャージ", "unit_price": str(fee), "quantity": n, "amount": str(fee * n)})
            inputs.extend(LineInput(id=None, line_type="charge", amount=fee, tax_rate=D(course.tax_rate), tax_included=st.prices_include_tax)
                          for _ in range(n))
    for g in _parse_guests(store, st, data.get("guests"), entries_in):
        fees = ([(g["designation"], g["employee"])] if g["designation"] else []) + ([("yobi", g["yobi_employee"])] if g["yobi_employee"] else [])
        for kind, emp in fees:
            fee, label, line_type = fee_setting(st, kind)
            lines.append({"line_type": str(line_type), "name": f"{label}（{emp.display_name}）", "unit_price": str(fee), "quantity": 1, "amount": str(D(fee))})
            inputs.append(LineInput(id=None, line_type=str(line_type), amount=D(fee), tax_rate=D(st.default_tax_rate), tax_included=st.prices_include_tax))
    # 「サービス料をかけない」のセットを選んでいれば、入店後の伝票と同じくサービス料なしで見積もる
    no_sc = any(c.no_service_charge for c in chosen)
    return {"lines": lines, "quote": compute_totals(inputs, st, no_service_charge=no_sc).as_dict(), "no_service_charge": no_sc,
            "guest_count": sum(int(e.get("guest_count") or 1) for e in entries_in)}


MAX_ENTRY_PRICE = Decimal("10000000")
MAX_ENTRY_MINUTES = 24 * 60


def entry_terms(course, e: dict) -> tuple[Decimal, int | None, bool]:
    """
    入店時に選んだセットの料金・時間・チャージ（入店画面で横にスワイプして選ぶ）。渡されなければセット構成のとおり。
    duration_minutes = 0 は時間無制限（卓一覧は経過時間を数え上げる）。charge が true ならチャージ料を 1 人 1 行で入れる。
    """
    price = D(course.price)
    if e.get("price") not in (None, ""):
        try:
            price = Decimal(str(e["price"]))
        except (ArithmeticError, ValueError, TypeError):
            raise ApiError("validation_error", "セットの料金を数字で入力してください。")
        if not price.is_finite() or price < 0 or price > MAX_ENTRY_PRICE or price != price.to_integral_value():
            raise ApiError("validation_error", "セットの料金は 0 円以上の円単位で入力してください。")
        price = price.quantize(Decimal("0.01"))  # DB の金額と同じ桁（2,500.00）にそろえる
    minutes = course.duration_minutes
    if e.get("duration_minutes") not in (None, ""):
        try:
            m = int(e["duration_minutes"])
        except (TypeError, ValueError):
            raise ApiError("validation_error", "セットの時間を分で入力してください。")
        if m < 0 or m > MAX_ENTRY_MINUTES:
            raise ApiError("validation_error", "セットの時間は 0（無制限）〜24 時間で入力してください。")
        minutes = None if m == 0 else m
    charge = e.get("charge") in (True, 1, "1", "true")
    if charge and D(course.charge_amount) <= 0:
        raise ApiError("validation_error", "このセットにはチャージ料が設定されていません。")
    return price, minutes, charge


def _minutes_text(minutes: int | None) -> str:
    return "無制限" if minutes is None else f"{minutes}分"


def _add_entry(visit: Visit, st, course, e: dict, user, default_started_at, *, align_to: CourseEntry | None = None, joined_at=None) -> CourseEntry:
    """
    align_to: 途中合流で、時間を合わせる先のセット（卓の時間）。時間制のセットなら、開始・終了予定をこのセットと同じにする
    （11:00 に合流しても、卓が 10:32〜11:32 なら 10:32〜11:32。料金はセット料金のまま）。時間無制限のセットは合わせない。
    """
    guest_count = int(e.get("guest_count") or 1)
    if guest_count < 1:
        raise ApiError("validation_error", "人数は1以上で入力してください。")
    price, minutes, charge = entry_terms(course, e)
    started_at = e.get("started_at") or default_started_at
    employee = _employee_in_store(visit.store, e.get("employee_id"))
    planned_end = None if minutes is None else started_at + timedelta(minutes=minutes)
    aligned = align_to is not None and minutes is not None and not e.get("started_at") and align_to.planned_end_at is not None
    if aligned:
        started_at, planned_end = align_to.started_at, align_to.planned_end_at
    entry = CourseEntry.objects.create(
        visit=visit, store=visit.store, label=(e.get("label") or "")[:60], guest_count=guest_count, course=course,
        course_name=course.name, course_price=price, extension_price=course.extension_price,
        extension_minutes=course.extension_minutes or 60, started_at=started_at, planned_end_at=planned_end,
        is_unlimited=minutes is None, employee=employee, no_service_charge=course.no_service_charge, created_by=user,
    )
    amount = course_amount(st, price, guest_count)
    suffix = f"（{entry.label}）" if entry.label else ""
    # セット料金は「注文」の明細として 1 人 1 行（1 組あたりの料金なら 1 行）。セットカットはこの行の取消で、
    # セットの枠（人数・時間）はそのまま残る。セットごと外すのは remove_course_entry
    for _ in range(guest_count if st.price_basis == "per_person" else 1):
        OrderLine.objects.create(
            visit=visit, store=visit.store, line_type=LineType.COURSE_SET, course_entry=entry,
            name=f"{course.name}{suffix}", unit_price=price, quantity=Decimal(1), amount=price,
            tax_rate=course.tax_rate, tax_included=st.prices_include_tax, category_kind="course", created_by=user,
        )
    # 入店時にセット構成と違う料金・時間にしたら、記録に残す
    changed = []
    if price != D(course.price):
        changed.append(f"料金 {int(D(course.price)):,}円 → {int(price):,}円")
    if minutes != course.duration_minutes:
        changed.append(f"時間 {_minutes_text(course.duration_minutes)} → {_minutes_text(minutes)}")
    note = ("入店時に変更: " + "・".join(changed)) if changed else ""
    if aligned:
        hm = lambda d: timezone.localtime(d).strftime("%H:%M")  # noqa: E731
        joined = f"途中合流 {hm(joined_at)}・" if joined_at else ""
        note = f"{joined}卓の時間 {hm(started_at)}〜{hm(planned_end)} に合わせた" + (f"／{note}" if note else "")
    CourseEvent.objects.create(course_entry=entry, kind="start", performed_by=user, to_planned_end_at=planned_end, amount=amount, note=note[:200])
    if charge:
        # 1 人 1 行（チャージカットは 1 人分ずつ明細の取消）。セットごと外したときに一緒に取り消せるよう、セットに紐づける
        for _ in range(guest_count):
            OrderLine.objects.create(
                visit=visit, store=visit.store, line_type=LineType.CHARGE, course_entry=entry, name=f"チャージ{suffix}",
                unit_price=D(course.charge_amount), quantity=Decimal(1), amount=D(course.charge_amount),
                tax_rate=course.tax_rate, tax_included=st.prices_include_tax, category_kind="charge", created_by=user,
            )
    return entry


@transaction.atomic
def add_course_entry(store: Store, user, visit_id, data: dict) -> CourseEntry:
    """途中合流・別コースの追加。"""
    from apps.catalog.models import Course

    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    st = store_settings(store)
    course = Course.objects.filter(store=store, id=data.get("course_id"), is_active=True).first()
    if course is None:
        raise ApiError("validation_error", "この店舗で利用できないコースが指定されました。")
    has_guests = visit.guests.exists()
    guests_in = _parse_guests(store, st, data.get("guests"), [data])
    now = timezone.now()
    # 店舗設定「途中合流の時間」: 卓の時間に合わせる（既定。最初に入った人の開始〜終了と同じ）か、合流した時刻から数えるか
    base = table_time_base(visit) if st.join_time_mode == "table" else None
    entry = _add_entry(visit, st, course, data, user, default_started_at=set_start_time(st, store, now), align_to=base, joined_at=now)
    visit.guest_count = sum(ce.guest_count for ce in visit.course_entries.filter(is_active=True))
    visit.save(update_fields=["guest_count"])
    if has_guests or guests_in:
        # 客の行で人数を数えている伝票は、途中合流の人にも客の行を作る（指定が無ければ人数ぶんの空の行）
        if not guests_in:
            guests_in = [{"entry_index": 0, "label": "", "employee": None, "designation": ""} for _ in range(entry.guest_count)]
        last = visit.guests.order_by("-seq").values_list("seq", flat=True).first() or 0
        _create_guests(visit, st, user, guests_in, [entry], start_seq=last + 1, joined_at=now)
    return entry


def entry_present_count(entry: CourseEntry) -> int:
    """セットの在席人数。客の行があるセットは在席の行の数、無いセット（従来の伝票）はセットの人数。"""
    rows = list(entry.guests.all())
    if not rows:
        return entry.guest_count
    return sum(1 for g in rows if g.status == "present")


def visit_present_count(visit: Visit) -> int:
    rows = list(visit.guests.all())
    if not rows:
        return visit.guest_count
    return sum(1 for g in rows if g.status == "present")


def extension_candidates(entry: CourseEntry) -> list[dict]:
    """延長の候補 [{option_id, minutes, price}]。コースに候補が無ければ、セットに保存した延長料金・分数の 1 件（option_id=None）。"""
    options = list(entry.course.extension_options.all())
    if not options:
        return [{"option_id": None, "minutes": entry.extension_minutes or 60, "price": D(entry.extension_price)}]
    return [{"option_id": o.id, "minutes": o.minutes, "price": D(o.price)} for o in options]


def resolve_extension(entry: CourseEntry, option_id=None, minutes=None, price=None) -> dict:
    """
    option_id を省いたら従来どおり（セットに保存した延長料金・分数）。指定したら、そのコースの候補に限る。
    minutes・price を渡すと、その候補の時間・単価を変える（延長の確認画面で横にスワイプして選ぶ。入店時の entry_terms と同じ）。
    返り値の base_minutes・base_price は候補のままの値（「候補の時間・料金に戻す」と記録用）。
    """
    if option_id in (None, ""):
        cand = {"option_id": None, "minutes": entry.extension_minutes or 60, "price": D(entry.extension_price)}
    else:
        cand = next((c for c in extension_candidates(entry) if c["option_id"] is not None and str(c["option_id"]) == str(option_id)), None)
        if cand is None:
            raise ApiError("validation_error", "このコースで選べない延長が指定されました。")
    cand = {**cand, "base_minutes": cand["minutes"], "base_price": cand["price"]}
    if price not in (None, ""):
        try:
            p = Decimal(str(price))
        except (ArithmeticError, ValueError, TypeError):
            raise ApiError("validation_error", "延長の料金を数字で入力してください。")
        if not p.is_finite() or p < 0 or p > MAX_ENTRY_PRICE or p != p.to_integral_value():
            raise ApiError("validation_error", "延長の料金は 0 円以上の円単位で入力してください。")
        cand["price"] = p.quantize(Decimal("0.01"))  # DB の金額と同じ桁にそろえる
    if minutes not in (None, ""):
        try:
            m = int(minutes)
        except (TypeError, ValueError):
            raise ApiError("validation_error", "延長の時間を分で入力してください。")
        if m < 1 or m > MAX_ENTRY_MINUTES:
            raise ApiError("validation_error", "延長の時間は 1 分〜24 時間で入力してください。")
        cand["minutes"] = m
    return cand


def extension_change_note(cand: dict) -> str:
    """延長の確認画面で候補と違う時間・料金にしたときの記録（入店時の「入店時に変更: …」と同じ書き方）。変えていなければ空。"""
    changed = []
    if cand["minutes"] != cand["base_minutes"]:
        changed.append(f"時間 {cand['base_minutes']}分 → {cand['minutes']}分")
    if D(cand["price"]) != D(cand["base_price"]):
        changed.append(f"料金 {int(D(cand['base_price'])):,}円 → {int(D(cand['price'])):,}円")
    return ("延長時に変更: " + "・".join(changed)) if changed else ""


@transaction.atomic
def leave_guest(store: Store, user, visit_id, guest_id):
    """
    客を 1 人退店にする（ほかの客は在席のまま）。
    開始済みのセット・延長の料金は減らさない。退店後の延長は在席人数で計算する（UNIFIED_PLAN 6 章 Q3 の扱い）。
    最後の 1 人は退店にできない（会計するか、伝票を削除する）。
    """
    from .models import VisitGuest

    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    guest = VisitGuest.objects.select_for_update().filter(id=guest_id, visit=visit).first()
    if guest is None:
        raise ApiError("not_found", "お客様が見つかりません。", status=404)
    if guest.status != "present":
        raise ApiError("already_left", "このお客様はすでに退店しています。", status=409)
    if visit.guests.filter(status="present").count() <= 1:
        raise ApiError("last_guest", "最後の 1 人は退店にできません。お帰りのときは会計を、入力ミスのときは伝票の削除をしてください。", status=409)
    guest.status = "left"
    guest.left_at = timezone.now()
    guest.save(update_fields=["status", "left_at", "updated_at"])
    return guest


@transaction.atomic
def set_visit_tags(store: Store, user, visit_id, tag_ids) -> Visit:
    """伝票のタグを、渡した一覧に入れ替える（この店舗の有効なタグだけ）。"""
    from .models import Tag, VisitTag

    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    if not isinstance(tag_ids, list):
        raise ApiError("validation_error", "タグの指定が正しくありません。")
    try:
        wanted = {int(x) for x in tag_ids}
    except (TypeError, ValueError):
        raise ApiError("validation_error", "タグの指定が正しくありません。")
    tags = list(Tag.objects.filter(store=store, is_active=True, id__in=wanted))
    if len(tags) != len(wanted):
        raise ApiError("validation_error", "この店舗で利用できないタグが指定されました。")
    current = {vt.tag_id: vt for vt in visit.visit_tags.all()}
    for tid, vt in current.items():
        if tid not in wanted:
            vt.delete()
    for t in tags:
        if t.id not in current:
            VisitTag.objects.create(visit=visit, tag=t, created_by=user)
    return visit


# --- 延長・無制限へ変更 --------------------------------------------------------
def extension_count_choice(st, entry: CourseEntry, raw=None) -> tuple[int, int]:
    """
    延長する人数 (人数, 選べる上限)。上限は在席人数。指定が無ければ、前の延長と同じ人数（在席より多ければ在席人数）、
    初めての延長は在席の全員。2 人のうち 1 人だけ延長するときは 1 を渡す（退店を押さなくてよい。終了予定はセットごとのびる）。
    1 組あたりの料金の店舗は人数で変わらないので、いつも在席人数。
    """
    present = entry_present_count(entry)
    if st.price_basis != "per_person" or present < 1:
        return present, present
    if raw in (None, ""):
        last = entry.lines.filter(line_type=LineType.EXTENSION, status=LineStatus.ACTIVE).order_by("-id").first()
        return (min(present, max(1, int(last.quantity))) if last else present), present
    try:
        n = int(raw)
    except (TypeError, ValueError):
        raise ApiError("validation_error", "延長する人数を数字で指定してください。")
    if n < 1 or n > present:
        raise ApiError("validation_error", f"延長する人数は 1〜{present} 名で指定してください。")
    return n, present


@transaction.atomic
def extend_entry(store: Store, user, visit_id, entry_id, option_id=None, guest_count=None, minutes=None, price=None) -> tuple[CourseEntry, OrderLine]:
    """
    延長する。option_id = 延長の候補（省くとセットに保存した延長）。minutes・price を渡すと、その候補の時間・単価を変えて延長する
    （延長の確認画面で横にスワイプして選んだ値。金額は人数ぶんをここで計算する）。
    """
    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    entry = CourseEntry.objects.select_for_update().filter(id=entry_id, visit=visit, is_active=True).first()
    if entry is None:
        raise ApiError("not_found", "対象のコースが見つかりません。", status=404)
    if entry.is_unlimited or entry.planned_end_at is None:
        raise ApiError("not_extendable", "時間無制限のコースは延長できません。", status=409)
    st = store_settings(store)
    cand = resolve_extension(entry, option_id, minutes, price)
    minutes = cand["minutes"]
    if entry_present_count(entry) < 1:
        raise ApiError("no_present_guest", "このセットに在席のお客様がいないため延長できません。", status=409)
    # 延長する人数（指定が無ければ前の延長と同じ人数・初めては在席の全員）
    present, _ = extension_count_choice(st, entry, guest_count)
    from_end = entry.planned_end_at
    # 延長は元の終了予定時刻から加算する（操作時刻ではない）
    to_end = from_end + timedelta(minutes=minutes)
    # 人数は在席人数（客の行が無い従来の伝票はセットの人数のまま）
    amount = course_amount(st, cand["price"], present)
    line = OrderLine.objects.create(
        visit=visit, store=store, line_type=LineType.EXTENSION, course_entry=entry,
        name=f"延長 {minutes}分" + (f"（{entry.label}）" if entry.label else ""), unit_price=cand["price"],
        quantity=Decimal(present if st.price_basis == "per_person" else 1), amount=amount,
        tax_rate=entry.course.tax_rate, tax_included=st.prices_include_tax, category_kind="course", extension_minutes=minutes, created_by=user,
    )
    entry.planned_end_at = to_end
    entry.extension_count += 1
    entry.save(update_fields=["planned_end_at", "extension_count", "updated_at"])
    CourseEvent.objects.create(course_entry=entry, kind="extend", performed_by=user, from_planned_end_at=from_end, to_planned_end_at=to_end, amount=amount,
                               note=extension_change_note(cand)[:200])
    return entry, line


def unlimited_change_price(st, entry: CourseEntry) -> tuple[Decimal, str]:
    """無制限への変更料金（1人あたり／1組あたりの単価）と説明。未設定なら ApiError。"""
    target = st.default_unlimited_course
    if target is None or target.store_id != st.store_id:
        raise ApiError("unlimited_course_unset", "店舗設定で「無制限へ変更」で適用するコースを設定してください。", status=409)
    if entry.extension_count > 0:
        mode = st.unlimited_change_after_ext_mode
        if mode == "unset":
            raise ApiError("unlimited_change_unset", "延長後に無制限へ変更する料金が未設定です。店舗設定で確定してください。", status=409)
        if mode == "fixed":
            if st.unlimited_change_after_ext_price is None:
                raise ApiError("unlimited_change_unset", "延長後の無制限変更料金（固定額）が未設定です。", status=409)
            return D(st.unlimited_change_after_ext_price), "延長後の変更料金（固定額）"
        if mode == "same_as_change":
            return _normal_change_price(st, entry, target)
        if mode == "difference":
            paid = D(entry.course_price) + D(entry.extension_price) * entry.extension_count
            diff = D(target.price) - paid
            return (diff if diff > 0 else ZERO), "無制限料金と支払済み（セット＋延長）との差額"
        raise ApiError("unlimited_change_unset", "延長後の無制限変更料金の設定が不正です。", status=409)
    return _normal_change_price(st, entry, target)


def _normal_change_price(st, entry: CourseEntry, target) -> tuple[Decimal, str]:
    mode = st.unlimited_change_mode
    if mode == "unset":
        raise ApiError("unlimited_change_unset", "無制限へ変更する料金が未設定です。店舗設定で確定してください（0円として処理はしません）。", status=409)
    if mode == "fixed":
        if st.unlimited_change_price is None:
            raise ApiError("unlimited_change_unset", "無制限変更料金（固定額）が未設定です。", status=409)
        return D(st.unlimited_change_price), "無制限への変更料金（固定額）"
    if mode == "difference":
        diff = D(target.price) - D(entry.course_price)
        return (diff if diff > 0 else ZERO), "無制限コース料金との差額"
    raise ApiError("unlimited_change_unset", "無制限変更料金の設定が不正です。", status=409)


@transaction.atomic
def change_to_unlimited(store: Store, user, visit_id, entry_id) -> tuple[CourseEntry, OrderLine]:
    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    entry = CourseEntry.objects.select_for_update().filter(id=entry_id, visit=visit, is_active=True).first()
    if entry is None:
        raise ApiError("not_found", "対象のコースが見つかりません。", status=404)
    if entry.is_unlimited:
        raise ApiError("already_unlimited", "既に時間無制限です。", status=409)
    st = store_settings(store)
    unit_price, label = unlimited_change_price(st, entry)
    amount = course_amount(st, unit_price, entry.guest_count)
    target = st.default_unlimited_course
    line = OrderLine.objects.create(
        visit=visit, store=store, line_type=LineType.COURSE_CHANGE, course_entry=entry,
        name=f"{target.name}へ変更" + (f"（{entry.label}）" if entry.label else ""), unit_price=unit_price,
        quantity=Decimal(entry.guest_count if st.price_basis == "per_person" else 1), amount=amount,
        tax_rate=target.tax_rate, tax_included=st.prices_include_tax, category_kind="course", note=label, created_by=user,
    )
    from_end = entry.planned_end_at
    entry.is_unlimited = True
    entry.planned_end_at = None
    entry.save(update_fields=["is_unlimited", "planned_end_at", "updated_at"])
    CourseEvent.objects.create(course_entry=entry, kind="change_unlimited", performed_by=user, from_planned_end_at=from_end, to_planned_end_at=None, amount=amount, note=label)
    return entry, line


# --- 明細 ---------------------------------------------------------------------
def _parse_targets(store: Store, raw_targets, line_amount: Decimal) -> list[dict]:
    targets = []
    for t in raw_targets or []:
        emp = _employee_in_store(store, t.get("employee_id"))
        if emp is None:
            raise ApiError("validation_error", "バック対象の従業員を指定してください。")
        targets.append({"employee": emp, "share_type": t.get("share_type") or "percent", "share_value": t.get("share_value", 100)})
    return backs_svc.validate_targets(targets, line_amount)


def _save_targets(line: OrderLine, targets: list[dict]):
    line.back_targets.all().delete()
    for t in targets:
        OrderLineBackTarget.objects.create(order_line=line, employee=t["employee"], share_type=t["share_type"], share_value=t["share_value"])


def _product_discount(data: dict, price: Decimal) -> tuple[Decimal, str]:
    """
    商品の値引き（1 つあたりの額, 理由）。指定が無い・0 なら (0, "")。
    円単位で売値まで（売値と同じ = 無料）。値引きするときは理由が要る（伝票全体の値引きと同じ）。
    """
    raw = data.get("discount")
    if raw is None or raw == "":
        return ZERO, ""
    try:
        if isinstance(raw, bool):
            raise ValueError(raw)
        amount = D(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise ApiError("validation_error", "値引き額を数字で入れてください。")
    if not amount.is_finite() or amount < 0 or amount != amount.to_integral_value():
        raise ApiError("validation_error", "値引き額は 0 円以上の円単位で入れてください。")
    if amount == 0:
        return ZERO, ""
    if amount > price:
        raise ApiError("validation_error", f"値引き額は売値（{price:,.0f}円）までです。")
    reason = (data.get("discount_reason") or "").strip()
    if not reason:
        raise ApiError("validation_error", "値引きの理由を入力してください。")
    return amount, reason[:200]


@transaction.atomic
def add_product_line(store: Store, user, visit_id, data: dict) -> OrderLine:
    from apps.catalog.models import Product

    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    st = store_settings(store)
    product = Product.objects.select_related("category").filter(store=store, id=data.get("product_id"), is_active=True).first()
    if product is None:
        raise ApiError("validation_error", "この店舗で販売中の商品を選択してください。")
    qty = D(data.get("quantity") or 1)
    if qty <= 0:
        raise ApiError("validation_error", "数量は1以上で入力してください。")
    discount, discount_reason = _product_discount(data, D(product.price))
    unit_price = D(product.price) - discount
    amount = unit_price * qty
    # 折半の手配分（円）の上限も値引き後の金額
    targets = _parse_targets(store, data.get("back_targets"), amount)
    now = timezone.now()
    line = OrderLine.objects.create(
        visit=visit, store=store, line_type=LineType.PRODUCT, product=product, name=product.name, unit_price=unit_price,
        quantity=qty, amount=amount, tax_rate=product.tax_rate, tax_included=st.prices_include_tax, unit_discount=discount,
        discount_reason=discount_reason, category_kind=product.category.kind, category_id_snapshot=product.category_id,
        note=(data.get("note") or "")[:200], created_by=user,
    )
    _save_targets(line, targets)
    record_sale(product, line, qty, now, user)
    backs_svc.create_entries_for_line(line, user=user, business_date=visit.business_date, default_timing=st.default_back_confirm_timing, now=now)
    if data.get("register_bottle_keep") and visit.customer_id and product.is_bottle_keepable:
        from apps.customers.services import create_bottle_keep_from_line

        create_bottle_keep_from_line(visit.customer, line, user, location=data.get("keep_location") or "")
    return line


@transaction.atomic
def add_fee_line(store: Store, user, visit_id, kind: str, data: dict) -> OrderLine:
    """指名・同伴。料金は店舗設定（未設定なら拒否）。"""
    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    st = store_settings(store)
    emp = _employee_in_store(store, data.get("employee_id"))
    if emp is None:
        raise ApiError("validation_error", "対象の従業員を選択してください。")
    qty = D(data.get("quantity") or 1)
    if qty <= 0:
        raise ApiError("validation_error", "数量は1以上で入力してください。")
    return _create_fee_line(visit, st, user, kind, emp, qty)


def fee_setting(st, kind: str):
    """
    指名・同伴の（料金, 表示名, 明細種別）。使わない設定の種類と、料金が未設定（None）のものは ApiError（0 円扱いにしない）。
    表示名は、店舗が名前を変えていればその名前（例: 本指名 → 呼び）。明細には取引時点の名前として保存される。
    """
    from apps.core import terms

    table = {
        "nomination": (st.nomination_fee, "指名料", LineType.NOMINATION, st.nomination_enabled),
        "jounai": (st.jounai_fee, "場内指名料", LineType.JOUNAI, st.jounai_enabled),
        "yobi": (st.yobi_fee, "呼び", LineType.YOBI, st.yobi_enabled),
        "douhan": (st.douhan_fee, "同伴料", LineType.DOUHAN, st.douhan_enabled),
        "seat_move": (st.seat_move_fee, "席移動", LineType.SEAT_MOVE, st.seat_move_enabled),
        "catch": (st.catch_fee, "キャッチ", LineType.CATCH, st.catch_enabled),
    }
    if kind not in table:
        raise ApiError("validation_error", "種別が不正です。")
    fee, label, line_type, enabled = table[kind]
    renamed = terms.term_labels(st.store).get(kind)
    if renamed and renamed != terms.TERMS[kind][0]:
        label = renamed
    if not enabled:
        raise ApiError("designation_disabled", f"{label}は店舗設定で使わない設定になっています。", status=409)
    if fee is None:
        raise ApiError("fee_unset", f"{label}が店舗設定で未設定です。設定してから登録してください。", status=409)
    return fee, label, line_type


def _create_fee_line(visit: Visit, st, user, kind: str, emp: Employee, qty: Decimal = Decimal("1")) -> OrderLine:
    fee, label, line_type = fee_setting(st, kind)
    amount = D(fee) * qty
    line = OrderLine.objects.create(
        visit=visit, store=visit.store, line_type=line_type, name=f"{label}（{emp.display_name}）", unit_price=fee, quantity=qty,
        amount=amount, tax_rate=st.default_tax_rate, tax_included=st.prices_include_tax, category_kind=kind, created_by=user,
    )
    _save_targets(line, [{"employee": emp, "share_type": "percent", "share_value": Decimal("100")}])
    backs_svc.create_entries_for_line(line, user=user, business_date=visit.business_date, default_timing=st.default_back_confirm_timing)
    return line


@transaction.atomic
def add_discount(store: Store, user, visit_id, data: dict) -> OrderLine:
    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    st = store_settings(store)
    amount = D(data.get("amount") or 0)
    reason = (data.get("reason") or "").strip()
    if amount <= 0:
        raise ApiError("validation_error", "値引き額は1円以上で入力してください。")
    if not reason:
        raise ApiError("validation_error", "値引きの理由を入力してください。")
    return OrderLine.objects.create(
        visit=visit, store=store, line_type=LineType.DISCOUNT, name=f"値引き（{reason}）"[:120], unit_price=-amount, quantity=Decimal("1"),
        amount=-amount, tax_rate=st.default_tax_rate, tax_included=st.prices_include_tax, discount_reason=reason[:200], created_by=user,
    )


@transaction.atomic
def cancel_line(store: Store, user, visit_id, line_id, reason: str) -> OrderLine:
    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    line = OrderLine.objects.select_for_update().filter(id=line_id, visit=visit).first()
    if line is None:
        raise ApiError("not_found", "明細が見つかりません。", status=404)
    if line.status == LineStatus.CANCELLED:
        raise ApiError("already_cancelled", "この明細は既に取消済みです。", status=409)
    if line.checkout_id is not None:
        raise ApiError("line_checked_out", "会計済みの明細は取り消せません。会計の取消を行ってください。", status=409)
    _require_no_terminal_payment(visit, line_ids=[line.id])
    reason = (reason or "").strip()
    if not reason:
        raise ApiError("validation_error", "取消理由を入力してください。")
    # セット料金の明細の取消は「セットカット」（料金だけ。セットの枠・人数・時間は残す）。セットごと外すのは remove_course_entry
    now = timezone.now()
    line.status = LineStatus.CANCELLED
    line.cancel_reason = reason[:200]
    line.cancelled_by = user
    line.cancelled_at = now
    line.save()
    if line.line_type == LineType.PRODUCT:
        reverse_sale(line, now, user, reason=f"注文取消: {reason}")
    backs_svc.reverse_entries_for_line(line, user=user, reason=f"注文取消: {reason}")
    if line.line_type == LineType.EXTENSION and line.course_entry_id:
        entry = line.course_entry
        if entry.planned_end_at is not None and entry.extension_count > 0:
            # 延長した分数は明細に残してある（古い明細は null → セットの延長分数）
            entry.planned_end_at -= timedelta(minutes=line.extension_minutes or entry.extension_minutes or 60)
            entry.extension_count -= 1
            entry.save(update_fields=["planned_end_at", "extension_count"])
            CourseEvent.objects.create(course_entry=entry, kind="extend_cancel", performed_by=user, to_planned_end_at=entry.planned_end_at, note=reason)
    if line.line_type == LineType.COURSE_SET and line.course_entry_id:
        CourseEvent.objects.create(course_entry=line.course_entry, kind="set_cut", performed_by=user, amount=line.amount, note=reason[:200])
    return line


@transaction.atomic
def remove_course_entry(store: Store, user, visit_id, entry_id, reason: str) -> CourseEntry:
    """
    セットごと外す（途中合流などの入力ミス用）。セットの料金・延長・変更・チャージの明細を取り消し、人数からも外す。
    料金だけなくす「セットカット」は、セット料金の明細の取消（cancel_line）で行う。
    最後のセット（在席のお客様が残らない場合も）は外せない（入力ミスなら伝票の取消）。会計済みの明細があるセットも外せない。
    """
    from .models import VisitGuest

    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    entry = CourseEntry.objects.select_for_update().filter(id=entry_id, visit=visit).first()
    if entry is None:
        raise ApiError("not_found", "対象のセットが見つかりません。", status=404)
    if not entry.is_active:
        raise ApiError("entry_closed", "このセットは会計済み（または外し済み）です。", status=409)
    reason = (reason or "").strip()
    if not reason:
        raise ApiError("validation_error", "外す理由を入力してください。")
    others = list(visit.course_entries.filter(is_active=True).exclude(id=entry.id).prefetch_related("guests"))
    if sum(entry_present_count(e) for e in others) < 1:
        raise ApiError("last_entry", "最後のセットは外せません。入力ミスのときは伝票を取消してください。", status=409)
    lines = list(visit.lines.select_for_update().filter(course_entry=entry, status=LineStatus.ACTIVE))
    if any(l.checkout_id is not None for l in lines):
        raise ApiError("line_checked_out", "このセットには会計済みの明細があるため外せません。", status=409)
    _require_no_terminal_payment(visit, line_ids=[l.id for l in lines])
    now = timezone.now()
    for line in lines:
        line.status = LineStatus.CANCELLED
        line.cancel_reason = f"セットを外す: {reason}"[:200]
        line.cancelled_by = user
        line.cancelled_at = now
        line.save()
        backs_svc.reverse_entries_for_line(line, user=user, reason=f"セットを外す: {reason}")
    entry.is_active = False
    entry.ended_at = now
    entry.save(update_fields=["is_active", "ended_at", "updated_at"])
    CourseEvent.objects.create(course_entry=entry, kind="remove", performed_by=user, from_planned_end_at=entry.planned_end_at, note=reason[:200])
    # このセットのお客様の行も外す（指名・同伴の明細は「注文」に残るので、要らなければそこで取り消す）
    VisitGuest.objects.filter(visit=visit, course_entry=entry).delete()
    visit.guest_count = sum(ce.guest_count for ce in others)
    visit.save(update_fields=["guest_count", "updated_at"])
    return entry


@transaction.atomic
def set_back_targets(store: Store, user, visit_id, line_id, raw_targets) -> OrderLine:
    """担当（バック対象）の変更。既存エントリは打ち消し、新しいエントリを作る。"""
    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    line = OrderLine.objects.select_for_update().filter(id=line_id, visit=visit, status=LineStatus.ACTIVE).first()
    if line is None:
        raise ApiError("not_found", "明細が見つかりません。", status=404)
    if line.checkout_id is not None:
        raise ApiError("line_checked_out", "会計済みの明細の担当は変更できません。", status=409)
    if line.line_type not in (LineType.PRODUCT, LineType.NOMINATION, LineType.JOUNAI, LineType.DOUHAN):
        raise ApiError("validation_error", "この明細はバック対象を設定できません。")
    targets = _parse_targets(store, raw_targets, line.amount)
    backs_svc.reverse_entries_for_line(line, user=user, reason="担当変更")
    _save_targets(line, targets)
    st = store_settings(store)
    backs_svc.create_entries_for_line(line, user=user, business_date=visit.business_date, default_timing=st.default_back_confirm_timing)
    return line


@transaction.atomic
def discount_line(store: Store, user, visit_id, line_id, data: dict) -> tuple[OrderLine, dict]:
    """
    注文済みの商品の明細を、あとから値引きする（卓詳細の注文の「値引き」）。注文画面の値引きと同じく 1 つあたりの額で単価そのものを下げる。
    値引き額 0 = 値引きを外す（売値に戻す）。売値は注文した時点の値（明細の 値引き後の単価 + 値引き額）で、マスタの今の売値は使わない。
    バックは「担当の変更」と同じく、今のエントリを打ち消して値引き後の金額で付け直す（1 つにつき○円のバックは変わらない）。
    会計済みの明細・決済端末で処理中の明細は変えられない。戻り値は（明細, 変える前の値）。
    """
    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    line = OrderLine.objects.select_for_update().filter(id=line_id, visit=visit, status=LineStatus.ACTIVE).first()
    if line is None:
        raise ApiError("not_found", "明細が見つかりません。", status=404)
    if line.checkout_id is not None:
        raise ApiError("line_checked_out", "会計済みの明細は値引きできません。会計の取消を行ってください。", status=409)
    if line.line_type != LineType.PRODUCT:
        raise ApiError("validation_error", "値引きできるのは注文した商品だけです。伝票全体の値引きは「値引き」から入れてください。")
    _require_no_terminal_payment(visit, line_ids=[line.id])
    if "discount" not in data:
        raise ApiError("validation_error", "値引き額を入れてください（外すときは 0）。")
    price = D(line.unit_price) + D(line.unit_discount)
    discount, reason = _product_discount(data, price)
    before = {"unit_discount": line.unit_discount, "reason": line.discount_reason, "unit_price": line.unit_price, "amount": line.amount}
    if discount == D(line.unit_discount) and reason == line.discount_reason:
        return line, before
    unit_price = price - discount
    amount = unit_price * D(line.quantity)
    # 折半の手配分（円）の合計は、値引き後の金額まで（注文するときと同じ決まり）
    fixed_sum = sum((D(t.share_value) for t in line.back_targets.all() if t.share_type == "fixed"), ZERO)
    if amount != 0 and fixed_sum > amount:
        raise ApiError("validation_error", f"キャスト折半の手配分（合計 {fixed_sum:,.0f}円）が値引き後の金額（{amount:,.0f}円）を超えます。先に担当を直してください。")
    label = "値引き" if discount else "値引きを外す"
    backs_svc.reverse_entries_for_line(line, user=user, reason=label)
    line.unit_price = unit_price
    line.unit_discount = discount
    line.discount_reason = reason
    line.amount = amount
    line.save(update_fields=["unit_price", "unit_discount", "discount_reason", "amount", "updated_at"])
    st = store_settings(store)
    backs_svc.create_entries_for_line(line, user=user, business_date=visit.business_date, default_timing=st.default_back_confirm_timing)
    return line, before


@transaction.atomic
def move_table(store: Store, user, visit_id, table_id) -> Visit:
    from apps.catalog.models import Table

    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    table = Table.objects.filter(store=store, id=table_id, is_active=True).first()
    if table is None:
        raise ApiError("validation_error", "移動先の卓を選択してください。")
    old = visit.table
    visit.table = table
    visit.save(update_fields=["table", "updated_at"])
    for entry in visit.course_entries.filter(is_active=True):
        CourseEvent.objects.create(course_entry=entry, kind="move_table", performed_by=user, note=f"{old.name} → {table.name}")
    return visit


CHANGE_TIME_MAX_BACK_HOURS = 24


@transaction.atomic
def change_entry_time(store: Store, user, visit_id, entry_id, started_at) -> CourseEntry:
    """
    開始時刻の訂正（入店の登録が遅れた・早すぎたとき）。料金は変えない。
    - 時間制: 終了予定を同じ分だけずらす（延長した分はそのまま残る）。
    - 無制限: 開始時刻だけ変える（終了予定は無いまま）。
    - 会計済み・終了済みのセット、会計済み／取消済みの伝票は変更できない。
    - 店舗設定「途中合流の時間」が卓の時間に合わせる店舗では、同じ時間（開始・終了予定が同じ）のほかのセットも一緒にずらす
      （卓の時間を直したら、合流した人の時間も同じになるように）。
    - 開始時刻を 5 分単位などにそろえる店舗では、その単位の分だけ先の時刻（10:32 入店 → 10:35 開始）まで受け付ける。
    """
    from django.utils.dateparse import parse_datetime

    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    entry = CourseEntry.objects.select_for_update().filter(id=entry_id, visit=visit).first()
    if entry is None:
        raise ApiError("not_found", "対象のコースが見つかりません。", status=404)
    if not entry.is_active:
        raise ApiError("entry_closed", "会計済み（または終了済み）のセットの時間は変更できません。", status=409)
    new_start = parse_datetime(started_at) if isinstance(started_at, str) else started_at
    if new_start is None:
        raise ApiError("validation_error", "開始時刻を指定してください。")
    if timezone.is_naive(new_start):
        new_start = timezone.make_aware(new_start, timezone.get_current_timezone())
    new_start = new_start.replace(second=0, microsecond=0)
    now = timezone.now()
    st = store_settings(store)
    ahead = timedelta(minutes=st.set_time_unit) if st.set_time_unit > 1 else timedelta(0)
    if new_start > now + ahead:
        raise ApiError("validation_error", "開始時刻に未来の時刻は指定できません。")
    if new_start < now - timedelta(hours=CHANGE_TIME_MAX_BACK_HOURS):
        raise ApiError("validation_error", f"開始時刻は {CHANGE_TIME_MAX_BACK_HOURS} 時間前までの範囲で指定してください。")
    old_start = entry.started_at
    if new_start == old_start:
        return entry
    from_end = entry.planned_end_at
    to_end = None if from_end is None else from_end + (new_start - old_start)
    was_first = visit.opened_at == old_start
    targets = [entry]
    if st.join_time_mode == "table" and from_end is not None:
        targets += list(CourseEntry.objects.select_for_update().filter(
            visit=visit, is_active=True, is_unlimited=False, started_at=old_start, planned_end_at=from_end).exclude(id=entry.id))
    fmt = lambda d: timezone.localtime(d).strftime("%H:%M")  # noqa: E731
    for t in targets:
        t.started_at = new_start
        t.planned_end_at = to_end
        t.save(update_fields=["started_at", "planned_end_at", "updated_at"])
        CourseEvent.objects.create(course_entry=t, kind="change_time", performed_by=user, from_planned_end_at=from_end, to_planned_end_at=to_end,
                                   note=f"開始 {fmt(old_start)} → {fmt(new_start)}")
    if was_first:
        # 伝票の経過時間は入店時刻から数えるので、最初のセットの開始を直したら入店時刻もそろえる（営業日は変えない）
        visit.opened_at = new_start
        visit.save(update_fields=["opened_at", "updated_at"])
    return entry


@transaction.atomic
def cancel_visit(store: Store, user, visit_id, reason: str) -> Visit:
    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    if visit.checkouts.filter(status=CheckoutStatus.CONFIRMED).exists():
        raise ApiError("has_checkout", "会計済みの伝票は取り消せません。会計の取消を行ってください。", status=409)
    _require_no_terminal_payment(visit)
    reason = (reason or "").strip()
    if not reason:
        raise ApiError("validation_error", "取消理由を入力してください。")
    now = timezone.now()
    for line in visit.lines.filter(status=LineStatus.ACTIVE):
        line.status = LineStatus.CANCELLED
        line.cancel_reason = f"伝票取消: {reason}"[:200]
        line.cancelled_by = user
        line.cancelled_at = now
        line.save()
        if line.line_type == LineType.PRODUCT:
            reverse_sale(line, now, user, reason=f"伝票取消: {reason}")
        backs_svc.reverse_entries_for_line(line, user=user, reason=f"伝票取消: {reason}")
    visit.course_entries.filter(is_active=True).update(is_active=False, ended_at=now)
    visit.status = VisitStatus.CANCELLED
    visit.cancel_reason = reason[:200]
    visit.closed_at = now
    visit.save()
    return visit


# --- 見積（会計前の金額表示） --------------------------------------------------
def visit_no_service_charge(visit: Visit) -> bool:
    """
    サービス料をかけない伝票か。入店時に「サービス料をかけない」のセット構成だったセット（CourseEntry.no_service_charge）が、
    外したセット（入力ミスで外した: CourseEvent kind=remove）以外に 1 つでもあれば、伝票全体（商品・指名も含む）のサービス料を 0 にする。
    会計の済んだセット・退店したお客様のセットも数える（分割会計・退店のあとに残りの会計でサービス料が付かないように）。
    prefetch_related("course_entries__events") 済みならクエリを増やさない。
    """
    for e in visit.course_entries.all():
        if e.no_service_charge and not any(ev.kind == "remove" for ev in e.events.all()):
            return True
    return False


def quote(visit: Visit, line_ids=None, method: str | None = None, *, card_base=None, card_fee_waived: bool = False):
    """
    method: 料率を決める支払方法（cash / card / receivable）。None は標準の料率（支払方法が決まる前の表示）。
    card_base: 現金＋カードのカードで払う分（手数料の前）。None = 全額カード。card_fee_waived: カード払いの手数料を外す。
    支払方法で金額が変わる店では by_method に支払方法ごとの料率・サービス料・合計を入れる（会計画面のボタン・卓詳細に出す）。
    by_method のカードは全額カードのとき（外したかは card_fee_waived のとおり）。
    """
    if method not in (None, *RATE_METHODS):
        raise ApiError("validation_error", "支払方法が不正です。")
    if card_base is not None:
        try:
            card_base = D(str(card_base))
        except (InvalidOperation, ValueError):
            raise ApiError("validation_error", "カードで払う金額が正しくありません。")
        if not card_base.is_finite() or card_base < 0:
            raise ApiError("validation_error", "カードで払う金額が正しくありません。")
    st = store_settings(visit.store)
    qs = visit.lines.filter(status=LineStatus.ACTIVE, checkout__isnull=True)
    if line_ids:
        qs = qs.filter(id__in=line_ids)
    lines = list(qs)
    inputs = line_inputs_from_orderlines(lines)
    no_sc = visit_no_service_charge(visit)
    totals = compute_totals(inputs, st, method, card_base=card_base, card_fee_waived=card_fee_waived, no_service_charge=no_sc)
    if has_method_rates(st, no_sc):
        for m in RATE_METHODS:
            t = totals if m == method and card_base is None else compute_totals(inputs, st, m, card_fee_waived=card_fee_waived, no_service_charge=no_sc)
            totals.by_method[m] = {
                "rate": str(t.service_charge_rate), "service_charge": str(t.service_charge + t.service_charge_tax),
                "tax_total": str(t.tax_total), "rounding_adjustment": str(t.rounding_adjustment), "total": str(t.total),
                "card_fee_rate": str(t.card_fee_rate), "card_fee": str(t.card_fee), "amount_before_card_fee": str(t.amount_before_card_fee),
            }
    return totals, lines


def per_person_amount(total, count: int) -> Decimal:
    """
    お一人様あたりの金額（会計伝票・概算伝票に出す目安。記録も会計の計算にも使わない）。
    合計 ÷ 人数。割り切れないときは 1 円未満を切り上げる（人数ぶん集めれば合計に足りる）。人数 0 は 1 人として扱う。
    """
    return round_yen(D(total) / max(int(count or 0), 1), "ceil", 1)


def estimate_tiers(visit: Visit) -> list[dict]:
    """
    概算伝票の「いま会計したら／延長したら」の金額（会計前に見せる用。何も記録しない）。
    延長の段は、延長できるセット（時間制・在席あり）の延長候補の分数ごと（コースに登録した候補。30分・60分などは店舗の設定）。
    ある分数の段では、その分数の候補を持つセットをすべてその分だけ延長したとして、未会計の明細に延長の明細を足して
    compute_totals で計算する（画面・伝票で税やサービス料を計算しない）。候補の分数を持たないセットはその段では延長しない。
    戻り値: [{minutes(0=いま), planned_end_at, extended_entries, total, per_person, by_method}]（per_person は在席の人数で割った目安）
    """
    from .pricing import LineInput

    st = store_settings(visit.store)
    lines = list(visit.lines.filter(status=LineStatus.ACTIVE, checkout__isnull=True))
    base = line_inputs_from_orderlines(lines)
    no_sc = visit_no_service_charge(visit)
    method_rates = has_method_rates(st, no_sc)
    present = visit_present_count(visit)

    def totals_for(inputs) -> dict:
        t = compute_totals(inputs, st, None, no_service_charge=no_sc)
        by_method = {}
        if method_rates:
            for m in RATE_METHODS:
                by_method[m] = str(compute_totals(inputs, st, m, no_service_charge=no_sc).total)
        return {"total": str(t.total), "per_person": str(per_person_amount(t.total, present)), "by_method": by_method}

    entries = [
        e for e in visit.course_entries.filter(is_active=True).select_related("course").prefetch_related("guests", "course__extension_options")
        if not e.is_unlimited and e.planned_end_at is not None and entry_present_count(e) > 0
    ]
    ends = [e.planned_end_at for e in entries]
    tiers = [{"minutes": 0, "planned_end_at": timezone.localtime(max(ends)).isoformat() if ends else None, "extended_entries": [], **totals_for(base)}]

    cands = {e.id: extension_candidates(e) for e in entries}
    multi = len(entries) > 1  # セットが 1 つなら「どのセットを延長するか」は出さない
    for minutes in sorted({c["minutes"] for cs in cands.values() for c in cs}):
        extra = []
        extended = []
        new_ends = []
        for e in entries:
            cand = next((c for c in cands[e.id] if c["minutes"] == minutes), None)
            if cand is None:
                new_ends.append(e.planned_end_at)
                continue
            present = entry_present_count(e)
            extra.append(LineInput(id=None, line_type=LineType.EXTENSION, amount=course_amount(st, cand["price"], present),
                                   tax_rate=D(e.course.tax_rate), tax_included=st.prices_include_tax))
            extended.append(e.label or e.course_name)
            new_ends.append(e.planned_end_at + timedelta(minutes=minutes))
        tiers.append({"minutes": minutes, "planned_end_at": timezone.localtime(max(new_ends)).isoformat(),
                      "extended_entries": extended if multi else [], **totals_for(base + extra)})
    return tiers


# --- 会計確定 -------------------------------------------------------------------
def _back_rates(st, lines, discount_total, no_sc: bool) -> tuple[Decimal, Decimal]:
    """バックの計算に渡す（値引きの按分率, サービス料率）。lines は会計に入る明細。"""
    gross = sum((D(l.amount) for l in lines if l.line_type != LineType.DISCOUNT), ZERO)
    net = gross - D(discount_total)
    discount_ratio = (net / gross).quantize(Decimal("0.000001")) if gross > 0 else Decimal("1")
    # バックは支払方法で変えない: 支払方法別の料率があっても標準の料率で計算する（サービス料をかけない伝票は 0）
    sc_rate = D(st.service_charge_rate) if st.service_charge_enabled and not no_sc else ZERO
    return discount_ratio, sc_rate


@transaction.atomic
def confirm_checkout(store: Store, user, visit_id, data: dict, *, terminal_payment_id=None) -> Checkout:
    """
    data: {line_ids?: [..], payments: [{method, amount, tendered?, card_reference?, debtor_name?, note?}], note?, close_visit?: bool}
    terminal_payment_id: 決済端末で承認された会計を確定するときだけ（端末の処理中は手入力の会計を止める）
    """
    visit = _lock_visit(visit_id, store)
    _require_open(visit)
    _require_no_terminal_payment(visit, exclude_id=terminal_payment_id)
    st = store_settings(store)
    line_ids = data.get("line_ids")
    remaining = list(visit.lines.select_for_update().filter(status=LineStatus.ACTIVE, checkout__isnull=True))
    if line_ids:
        wanted = {int(x) for x in line_ids}
        lines = [l for l in remaining if l.id in wanted]
        if len(lines) != len(wanted):
            raise ApiError("validation_error", "選択した明細の一部が既に会計済みか取消済みです。画面を更新してください。", status=409)
        # 値引き明細だけの会計は不可
        if all(l.line_type == LineType.DISCOUNT for l in lines):
            raise ApiError("validation_error", "値引きのみの会計はできません。")
    else:
        lines = remaining
    if not lines:
        raise ApiError("validation_error", "会計対象の明細がありません。")
    is_full = len(lines) == len(remaining) and not visit.checkouts.filter(status=CheckoutStatus.CONFIRMED).exists()

    payments_in = data.get("payments") or []
    if not payments_in:
        raise ApiError("validation_error", "支払方法を入力してください。")
    paid_sum = ZERO
    cash_count = 0
    for p in payments_in:
        method = p.get("method")
        if method not in PaymentMethod.values:
            raise ApiError("validation_error", "支払方法が不正です。")
        amt = D(p.get("amount") or 0)
        if amt <= 0:
            raise ApiError("validation_error", "支払金額は1円以上で入力してください。")
        if method == PaymentMethod.RECEIVABLE and not st.receivable_allowed:
            raise ApiError("receivable_not_allowed", "この店舗ではツケ・未収は利用できません（店舗設定）。", status=409)
        if method == PaymentMethod.CASH:
            cash_count += 1
            tendered = p.get("tendered")
            if tendered is not None and D(tendered) < amt:
                raise ApiError("validation_error", "現金の預り額が充当額より少なくなっています。")
        paid_sum += amt
    # サービス料率は支払方法で決まる（カードを含めばカードの料率。pricing.rate_method_for_payments）
    rate_method = rate_method_for_payments(p.get("method") for p in payments_in)
    inputs = line_inputs_from_orderlines(lines)
    waived = data.get("card_fee_waived") is True
    no_sc = visit_no_service_charge(visit)
    if rate_method == "card":
        # カード払いの手数料はカードで払う分だけ: 手数料の前の請求額 − カード以外で払う分
        before_fee = compute_totals(inputs, st, rate_method, card_fee_waived=True, no_service_charge=no_sc).total
        other = sum((D(p.get("amount") or 0) for p in payments_in if p.get("method") != PaymentMethod.CARD), ZERO)
        if before_fee - other <= 0 and before_fee > 0:
            raise ApiError("payment_mismatch", "カードで払う分がありません。支払方法を見直してください。",
                           details={"paid": str(paid_sum), "total": str(before_fee), "method": rate_method})
        totals = compute_totals(inputs, st, rate_method, card_base=before_fee - other, card_fee_waived=waived, no_service_charge=no_sc)
    else:
        totals = compute_totals(inputs, st, rate_method, no_service_charge=no_sc)
    if totals.total < 0:
        raise ApiError("validation_error", "値引きが明細合計を超えています。値引きを見直してください。")
    if paid_sum != totals.total:
        raise ApiError(
            "payment_mismatch",
            f"支払合計 {paid_sum:,.0f}円 が請求金額 {totals.total:,.0f}円 と一致しません。",
            details={"paid": str(paid_sum), "total": str(totals.total), "method": rate_method},
        )
    if cash_count > 1:
        raise ApiError("validation_error", "現金の支払いは1件にまとめてください。")

    day = require_open_business_day(store)
    now = timezone.now()
    checkout = Checkout.objects.create(
        store=store, visit=visit, number=allocate_number(store, "next_checkout_number"), kind="full" if is_full else "partial",
        business_date=day.date, confirmed_at=now, confirmed_by=user,
        subtotal=totals.subtotal, discount_total=totals.discount_total, service_charge=totals.service_charge + totals.service_charge_tax,
        tax_total=totals.tax_total, tax_breakdown=totals.tax_breakdown, total_before_rounding=totals.total_before_rounding,
        rounding_adjustment=totals.rounding_adjustment, total=totals.total, total_excl_tax=totals.total_excl_tax, card_fee=totals.card_fee,
        breakdown={k: str(v) for k, v in totals.breakdown.items()}, settings_snapshot=totals.settings_snapshot,
        note=(data.get("note") or "")[:200],
    )
    OrderLine.objects.filter(id__in=[l.id for l in lines]).update(checkout=checkout)
    has_receivable = False
    for p in payments_in:
        method = p["method"]
        amt = D(p["amount"])
        tendered = D(p["tendered"]) if p.get("tendered") is not None else None
        change = (tendered - amt) if (method == PaymentMethod.CASH and tendered is not None) else ZERO
        payment = Payment.objects.create(
            checkout=checkout, store=store, business_date=day.date, method=method, amount=amt, tendered=tendered,
            change_amount=change, paid_at=now, recorded_by=user, card_reference=(p.get("card_reference") or "")[:60],
            note=(p.get("note") or "")[:200],
        )
        if method == PaymentMethod.RECEIVABLE:
            has_receivable = True
            Receivable.objects.create(
                store=store, checkout=checkout, payment=payment, customer=visit.customer, debtor_name=(p.get("debtor_name") or visit.customer_name or "")[:80],
                amount=amt, business_date=day.date, note=(p.get("note") or "")[:200],
            )

    # バック確定（値引き按分率・サービス料率を渡す）
    discount_ratio, sc_rate = _back_rates(st, lines, totals.discount_total, no_sc)
    backs_svc.settle_entries_for_checkout(checkout, lines, user=user, discount_ratio=discount_ratio, service_charge_rate=sc_rate, has_receivable=has_receivable, now=now)

    # コース終了（セット明細が会計されたら時間制アラームの対象から外す）。セット料金は 1 人 1 行なので、
    # 分割会計で一部の人の分だけ会計したときは、そのセットの未会計のセット明細が残っていれば続ける
    entry_ids = {l.course_entry_id for l in lines if l.line_type == LineType.COURSE_SET and l.course_entry_id}
    if entry_ids:
        entry_ids -= set(visit.lines.filter(course_entry_id__in=entry_ids, line_type=LineType.COURSE_SET, status=LineStatus.ACTIVE,
                                            checkout__isnull=True).values_list("course_entry_id", flat=True))
    if entry_ids:
        CourseEntry.objects.filter(id__in=entry_ids, is_active=True).update(is_active=False, ended_at=now)
        for e in CourseEntry.objects.filter(id__in=entry_ids):
            CourseEvent.objects.create(course_entry=e, kind="end", performed_by=user, note=f"会計 {format_public_id(checkout.public_id)}")

    still_remaining = visit.lines.filter(status=LineStatus.ACTIVE, checkout__isnull=True).exists()
    close_visit = data.get("close_visit", True)
    if not still_remaining and close_visit:
        visit.status = VisitStatus.CLOSED
        visit.closed_at = now
        visit.save(update_fields=["status", "closed_at", "updated_at"])
        visit.course_entries.filter(is_active=True).update(is_active=False, ended_at=now)
    return checkout


# --- 会計のあとに呼び・同伴などを付ける（付け忘れ用） --------------------------------------
def _checkout_for_late_fee(store: Store, checkout_id) -> Checkout:
    """会計のあとに呼び・同伴などを付け外しできる会計（確定済みで、営業日がまだ締まっていないもの）。行をロックして返す。"""
    from apps.cash.models import BusinessDay

    checkout = Checkout.objects.select_for_update().filter(id=checkout_id, store=store).first()
    if checkout is None:
        raise ApiError("not_found", "会計が見つかりません（取り消されたかもしれません）。", status=404)
    if checkout.status != CheckoutStatus.CONFIRMED:
        raise ApiError("already_voided", "取消済みの会計には付けられません。", status=409)
    if not BusinessDay.objects.filter(store=store, date=checkout.business_date, status="open").exists():
        raise ApiError("day_closed", "締めた営業日の会計には付けられません。「開店・日締め・現金」でその営業日を再開してから付けてください。", status=409)
    return checkout


def _late_fee_context(checkout: Checkout) -> tuple[list, bool]:
    """（この会計の有効な明細, 未回収のツケがあるか）"""
    lines = list(checkout.lines.filter(status=LineStatus.ACTIVE).prefetch_related("back_targets__employee"))
    return lines, Receivable.objects.filter(checkout=checkout, status="open").exists()


@transaction.atomic
def add_fee_after_checkout(store: Store, user, checkout_id, kind: str, data: dict) -> tuple[OrderLine, list]:
    """
    会計のあとに、付け忘れた呼び・同伴・指名などを付ける（その営業日を締めるまで）。
    お客様の会計（請求額・支払い・税・レジ・売上）は変えない: 明細は 0 円で足し、そのときの料金は uncharged_fee に残す。
    キャストのバックと、集計の本数・キャスト別の売上には、会計の前に付けたときと同じように入る。
    料金もお客様からいただくときは、会計を取り消して（打ち間違い）会計し直す。
    戻り値: (明細, バックの変わった従業員)
    """
    checkout = _checkout_for_late_fee(store, checkout_id)
    visit = Visit.objects.select_for_update().get(pk=checkout.visit_id)
    st = store_settings(store)
    emp = _employee_in_store(store, data.get("employee_id"))
    if emp is None:
        raise ApiError("validation_error", "対象の従業員を選択してください。")
    fee, label, line_type = fee_setting(st, kind)
    line = OrderLine.objects.create(
        visit=visit, store=store, line_type=line_type, name=f"{label}（{emp.display_name}）", unit_price=ZERO, quantity=Decimal("1"),
        amount=ZERO, uncharged_fee=fee, tax_rate=st.default_tax_rate, tax_included=st.prices_include_tax, category_kind=kind,
        checkout=checkout, created_by=user,
    )
    _save_targets(line, [{"employee": emp, "share_type": "percent", "share_value": Decimal("100")}])
    backs_svc.create_entries_for_line(line, user=user, business_date=checkout.business_date, default_timing=st.default_back_confirm_timing)
    lines, has_receivable = _late_fee_context(checkout)
    discount_ratio, sc_rate = _back_rates(st, lines, checkout.discount_total, visit_no_service_charge(visit))
    changed = backs_svc.add_line_after_checkout(checkout, line, lines, user=user, discount_ratio=discount_ratio, service_charge_rate=sc_rate,
                                                has_receivable=has_receivable)
    return line, changed


@transaction.atomic
def remove_fee_after_checkout(store: Store, user, checkout_id, line_id) -> tuple[OrderLine, list]:
    """
    会計のあとに付けた呼び・同伴などを外す（押し間違い用。その営業日を締めるまで）。
    お客様に請求していない明細（uncharged_fee）だけ。会計のときに付いていた明細は、会計の金額に入っているので外せない。
    """
    checkout = _checkout_for_late_fee(store, checkout_id)
    line = OrderLine.objects.select_for_update().filter(id=line_id, checkout=checkout, status=LineStatus.ACTIVE).first()
    if line is None:
        raise ApiError("not_found", "明細が見つかりません（すでに外したかもしれません）。", status=404)
    if line.uncharged_fee is None:
        raise ApiError("line_checked_out", "お会計のときに付いていた明細は外せません。会計を取り消して（打ち間違い）直してください。", status=409)
    line.status = LineStatus.CANCELLED
    line.cancel_reason = "会計のあとの追加を取り消し"
    line.cancelled_by = user
    line.cancelled_at = timezone.now()
    line.checkout = None
    line.save()
    lines, has_receivable = _late_fee_context(checkout)
    changed = backs_svc.remove_line_after_checkout(checkout, line, lines, user=user, has_receivable=has_receivable)
    return line, changed


def late_fee_payload(store: Store, checkout: Checkout) -> dict:
    """「会計のあとに付ける」の画面に出すもの: この会計に付いている指名・同伴などと、まだ付けられるか（営業日が開いているか）。"""
    from apps.cash.models import BusinessDay

    day_open = BusinessDay.objects.filter(store=store, date=checkout.business_date, status="open").exists()
    lines = checkout.lines.filter(status=LineStatus.ACTIVE, line_type__in=FEE_LINE_TYPES).prefetch_related("back_targets__employee").order_by("id")
    return {
        "checkout_id": checkout.id, "public_id": checkout.public_id, "table_name": checkout.visit.table.name, "total": str(checkout.total),
        "business_date": checkout.business_date.isoformat(), "editable": day_open and checkout.status == CheckoutStatus.CONFIRMED,
        "lines": [{
            "id": l.id, "kind": l.line_type, "name": l.name, "casts": [t.employee.display_name for t in l.back_targets.all()],
            "after_checkout": l.uncharged_fee is not None,
        } for l in lines],
    }


# --- 取消・返金 -----------------------------------------------------------------
@transaction.atomic
def _closed_day_for_cancel(store: Store, checkout: Checkout, allow_closed: bool):
    """
    会計の取消の前に営業日を確かめる。締めた営業日の会計は、会社オーナーのアカウント（allow_closed）だけ取り消せる。
    締めた年度の会計は、オーナーでも取り消せない（帳簿・申告の数字が変わるため。先に年度を再開する）。
    戻り値: 取消のあとに集計を計算し直す、締め済みの営業日（営業中の日・営業日の記録が無い日は None）
    """
    from apps.accounting import books
    from apps.accounting.compensation import taxpayer_for
    from apps.cash.models import BusinessDay

    day = BusinessDay.objects.filter(store=store, date=checkout.business_date).first()
    if day is not None and day.status == "open":
        return None
    if not allow_closed:
        raise ApiError("day_closed", "締めた営業日の会計は、会社オーナーのアカウントで取り消してください"
                       "（または「開店・日締め・現金」でその営業日を再開してから取り消してください）。", status=409)
    tp = taxpayer_for(store)
    if tp is not None and books.locked_year(tp, checkout.business_date) is not None:
        raise ApiError("year_locked", "締めた年度の会計は取り消せません。年度を再開してから取り消してください。", status=409)
    return day


def _recalc_after_cancel(closed_day, user, summary: dict) -> None:
    """締めた営業日の会計を取り消したあと、その日の集計（売上・理論現金・差額）を計算し直す。"""
    if closed_day is None:
        return
    from apps.cash.services import recalc_closed_day

    recalc_closed_day(closed_day, user, f"締めたあとに会計を取り消したため、計算し直しました（会計 {int(D(summary['total'])):,}円）")
    summary["day_recalculated"] = True


@transaction.atomic
def cancel_checkout_full(store: Store, user, checkout_id, *, keep_history: bool = False, allow_closed: bool = False) -> dict:
    """
    会計の取消（お客様に全額返す）。理由は聞かない。会計・支払い・ツケの記録を消し、伝票の明細も取り消して伝票を閉じる。
    売上・レジの理論現金からこの会計は消える。女の子のバック（指名・同伴を含む）は確定のまま残し、給与に入る（お店の負担）。
    一部返金を記録した会計・ツケを回収済みの会計は取り消せない。締めた営業日の会計は allow_closed（会社オーナーのアカウント）だけ取り消せ、
    その日の締めの集計を計算し直す（_closed_day_for_cancel）。
    keep_history: 取消になった伝票を取消済みの一覧・削除履歴に出す（void_policy.keeps_history: オーナーの PC と、残さない会社のタブレット以外）。
    """
    from apps.cash.models import BusinessDay

    checkout = Checkout.objects.select_for_update().filter(id=checkout_id, store=store).first()
    if checkout is None:
        raise ApiError("not_found", "会計が見つかりません（すでに取り消されたかもしれません）。", status=404)
    if checkout.status != CheckoutStatus.CONFIRMED:
        raise ApiError("already_voided", "この会計はすでに取消済みです。", status=409)
    closed_day = _closed_day_for_cancel(store, checkout, allow_closed)
    if checkout.refunds.exists():
        raise ApiError("has_refunds", "一部返金を記録した会計は取り消せません。", status=409)
    receivables = Receivable.objects.filter(checkout=checkout)
    if ReceivableCollection.objects.filter(receivable__in=receivables).exists():
        raise ApiError("receivable_collected", "ツケを回収済みの会計は取り消せません。", status=409)
    now = timezone.now()
    payments = list(checkout.payments.all())
    live = BackEntry.objects.filter(checkout=checkout, status__in=[BackEntryStatus.PENDING, BackEntryStatus.CONFIRMED],
                                    reversal_of__isnull=True, reversals__isnull=True)
    kept_backs = sum((e.amount for e in live), ZERO)
    summary = {
        "checkout_id": checkout.id, "public_id": checkout.public_id, "number": checkout.number, "business_date": checkout.business_date.isoformat(),
        "total": str(checkout.total), "visit_id": checkout.visit_id, "mode": "refund", "kept_backs": str(kept_backs),
        "payments": [{"method": p.method, "amount": str(p.amount)} for p in payments],
        "card": any(p.method == PaymentMethod.CARD for p in payments),
    }
    # バックは給与に残す: 未確定のものも確定にし、会計との結び付きだけ外す
    live.filter(status=BackEntryStatus.PENDING).update(status=BackEntryStatus.CONFIRMED, confirmed_at=now)
    BackEntry.objects.filter(checkout=checkout).update(checkout=None)
    receivables.delete()
    OrderLine.objects.filter(checkout=checkout).update(status=LineStatus.CANCELLED, checkout=None, cancelled_by=user, cancelled_at=now)
    visit = Visit.objects.select_for_update().get(pk=checkout.visit_id)
    checkout.delete()
    # ほかに有効な会計・未会計の明細が無ければ、伝票ごと取消にする。
    # 会計の取消は履歴に残さない方針なので、この伝票は取消済みの一覧・削除履歴にも出さない（残す会社のタブレットからの取消は出す）
    if not visit.checkouts.filter(status=CheckoutStatus.CONFIRMED).exists() and not visit.lines.filter(status=LineStatus.ACTIVE).exists():
        visit.status = VisitStatus.CANCELLED
        visit.closed_at = now
        visit.hide_from_history = not keep_history
        if keep_history:
            visit.cancel_reason = f"会計 {format_public_id(summary['public_id'])} の取消（お客様に全額返す）"[:200]
        visit.save(update_fields=["status", "closed_at", "hide_from_history", "cancel_reason", "updated_at"])
        visit.course_entries.filter(is_active=True).update(is_active=False, ended_at=now)
    _recalc_after_cancel(closed_day, user, summary)
    return summary


@transaction.atomic
def delete_checkout(store: Store, user, checkout_id, *, allow_closed: bool = False) -> dict:
    """
    会計の取消（記録ごと削除）。理由は聞かない。会計・支払い・ツケの記録を消し、明細を伝票に戻す（伝票は会計前に戻る）。
    バックは会計前の状態に戻す。売上・レジの理論現金・帳簿からもこの会計は消える。
    一部返金を記録した会計・ツケを回収済みの会計は消せない。締めた営業日の会計は allow_closed（会社オーナーのアカウント）だけ消せ、
    その日の締めの集計を計算し直す。戻った伝票を会計し直すと、会計し直した日（今の営業日）の売上になる。
    戻り値は消した会計の要約（操作履歴に残す）。
    """
    from apps.cash.models import BusinessDay

    checkout = Checkout.objects.select_for_update().filter(id=checkout_id, store=store).first()
    if checkout is None:
        raise ApiError("not_found", "会計が見つかりません（すでに取り消されたかもしれません）。", status=404)
    if checkout.status != CheckoutStatus.CONFIRMED:
        raise ApiError("already_voided", "この会計はすでに取消済みです。", status=409)
    closed_day = _closed_day_for_cancel(store, checkout, allow_closed)
    if checkout.refunds.exists():
        raise ApiError("has_refunds", "一部返金を記録した会計は取り消せません。", status=409)
    receivables = Receivable.objects.filter(checkout=checkout)
    if ReceivableCollection.objects.filter(receivable__in=receivables).exists():
        raise ApiError("receivable_collected", "ツケを回収済みの会計は取り消せません。", status=409)
    payments = list(checkout.payments.all())
    summary = {
        "checkout_id": checkout.id, "public_id": checkout.public_id, "number": checkout.number, "business_date": checkout.business_date.isoformat(),
        "total": str(checkout.total), "visit_id": checkout.visit_id, "mode": "redo",
        "payments": [{"method": p.method, "amount": str(p.amount)} for p in payments],
        "card": any(p.method == PaymentMethod.CARD for p in payments),
    }
    backs_svc.undo_entries_for_checkout(checkout)
    receivables.delete()
    OrderLine.objects.filter(checkout=checkout).update(checkout=None)
    visit = Visit.objects.select_for_update().get(pk=checkout.visit_id)
    if visit.status == VisitStatus.CLOSED:
        visit.status = VisitStatus.OPEN
        visit.closed_at = None
        visit.save(update_fields=["status", "closed_at", "updated_at"])
    checkout.delete()  # 支払いは一緒に消える（決済端末の記録は残り、会計との結び付きだけ外れる）
    _recalc_after_cancel(closed_day, user, summary)
    return summary


@transaction.atomic
def void_checkout(store: Store, user, checkout_id, reason: str, terminal_refund_done: bool = False) -> Checkout:
    """会計取消。支払いごとに返金記録を作り、明細を伝票に戻す（伝票は営業中へ戻す）。"""
    checkout = Checkout.objects.select_for_update().filter(id=checkout_id, store=store).first()
    if checkout is None:
        raise ApiError("not_found", "会計が見つかりません。", status=404)
    if checkout.status == CheckoutStatus.VOIDED:
        raise ApiError("already_voided", "この会計は既に取消済みです。", status=409)
    reason = (reason or "").strip()
    if not reason:
        raise ApiError("validation_error", "取消理由を入力してください。")
    now = timezone.now()
    day = require_open_business_day(store)
    for payment in checkout.payments.filter(status="valid"):
        if payment.method == PaymentMethod.RECEIVABLE:
            Receivable.objects.filter(payment=payment).update(status="cancelled")
        else:
            Refund.objects.create(
                checkout=checkout, store=store, payment=payment, business_date=day.date, method=payment.method, amount=payment.amount,
                reason=f"会計取消: {reason}"[:200], refunded_at=now, recorded_by=user,
                terminal_refund_done=bool(terminal_refund_done) if payment.method == PaymentMethod.CARD else True,
            )
        payment.status = "refunded"
        payment.save(update_fields=["status"])
    backs_svc.reverse_entries_for_checkout(checkout, user=user, reason=f"会計取消: {reason}")
    checkout.status = CheckoutStatus.VOIDED
    checkout.void_reason = reason[:200]
    checkout.voided_at = now
    checkout.voided_by = user
    checkout.save()
    # 明細を伝票に戻す（金額は変えない）。伝票が会計済みなら営業中へ戻す。
    OrderLine.objects.filter(checkout=checkout).update(checkout=None)
    visit = Visit.objects.select_for_update().get(pk=checkout.visit_id)
    if visit.status == VisitStatus.CLOSED:
        visit.status = VisitStatus.OPEN
        visit.closed_at = None
        visit.save(update_fields=["status", "closed_at", "updated_at"])
    return checkout


@transaction.atomic
def refund_checkout(store: Store, user, checkout_id, data: dict) -> Refund:
    """一部返金（会計は有効のまま）。金額は返金済み合計を超えられない。"""
    checkout = Checkout.objects.select_for_update().filter(id=checkout_id, store=store).first()
    if checkout is None:
        raise ApiError("not_found", "会計が見つかりません。", status=404)
    if checkout.status != CheckoutStatus.CONFIRMED:
        raise ApiError("invalid_state", "取消済みの会計には返金できません。", status=409)
    amount = D(data.get("amount") or 0)
    method = data.get("method")
    reason = (data.get("reason") or "").strip()
    if amount <= 0:
        raise ApiError("validation_error", "返金額は1円以上で入力してください。")
    if method not in (PaymentMethod.CASH, PaymentMethod.CARD):
        raise ApiError("validation_error", "返金方法は現金またはカードを指定してください。")
    if not reason:
        raise ApiError("validation_error", "返金理由を入力してください。")
    paid = sum((p.amount for p in checkout.payments.filter(status="valid", method__in=["cash", "card"])), ZERO)
    refunded = sum((r.amount for r in checkout.refunds.all()), ZERO)
    if refunded + amount > paid:
        raise ApiError("validation_error", f"返金額が支払額を超えます（支払 {paid:,.0f}円、返金済 {refunded:,.0f}円）。")
    payment = None
    if data.get("payment_id"):
        payment = checkout.payments.filter(id=data["payment_id"]).first()
    day = require_open_business_day(store)
    return Refund.objects.create(
        checkout=checkout, store=store, payment=payment, business_date=day.date, method=method, amount=amount, reason=reason[:200],
        refunded_at=timezone.now(), recorded_by=user, terminal_refund_done=bool(data.get("terminal_refund_done")) if method == "card" else True,
        note=(data.get("note") or "")[:200],
    )


@transaction.atomic
def collect_receivable(store: Store, user, receivable_id, data: dict) -> ReceivableCollection:
    rec = Receivable.objects.select_for_update().filter(id=receivable_id, store=store).first()
    if rec is None:
        raise ApiError("not_found", "未収が見つかりません。", status=404)
    if rec.status != "open":
        raise ApiError("invalid_state", "この未収は回収済みか取消済みです。", status=409)
    amount = D(data.get("amount") or 0)
    method = data.get("method") or "cash"
    if amount <= 0:
        raise ApiError("validation_error", "回収額は1円以上で入力してください。")
    if method not in ("cash", "card"):
        raise ApiError("validation_error", "回収方法は現金またはカードを指定してください。")
    remaining = rec.amount - rec.collected_amount
    if amount > remaining:
        raise ApiError("validation_error", f"回収額が残額 {remaining:,.0f}円 を超えています。")
    day = require_open_business_day(store)
    coll = ReceivableCollection.objects.create(
        receivable=rec, store=store, business_date=day.date, method=method, amount=amount, collected_at=timezone.now(), recorded_by=user,
        note=(data.get("note") or "")[:200],
    )
    rec.collected_amount += amount
    if rec.collected_amount >= rec.amount:
        rec.status = "collected"
        # この会計に他の未回収がなければ、入金完了時確定のバックを確定する
        if not Receivable.objects.filter(checkout=rec.checkout, status="open").exclude(id=rec.id).exists():
            backs_svc.confirm_payment_timing_entries(rec.checkout)
    rec.save()
    return coll
