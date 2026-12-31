from __future__ import annotations

from datetime import date

from django.db import transaction
from django.db.models import Prefetch, Sum
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.cash.services import current_open_day
from apps.catalog.models import Table
from apps.core.audit import audit
from apps.core.business_date import business_date_now, current_business_date
from apps.core.exceptions import ApiError
from apps.core.idempotency import idempotent
from apps.core.ids import format_public_id
from apps.core.money import D, ZERO
from apps.core import void_pin
from apps.core.permissions import CAP_FLOOR, CAP_SALES_VIEW, CAP_SALES_VOID, StoreCaps

from . import receipts, services, void_policy
from .alarms import alarm_state, left_behind_ids
from apps.catalog.views import _CatalogViewSet

from .models import FEE_LINE_TYPES, Checkout, CourseEntry, OrderLine, ReceiptIssue, Receivable, Tag, Visit
from .pricing import compute_totals, line_inputs_from_orderlines
from .serializers import (
    CheckoutSerializer, CourseEntrySerializer, OrderLineSerializer, ReceiptIssueSerializer, ReceivableCollectionSerializer, ReceivableSerializer,
    RefundSerializer, TagSerializer, VisitBriefSerializer, VisitSerializer,
)


def _settings(store):
    return services.store_settings(store)


def _alarms_for(entries, now, mode) -> dict:
    out = {}
    skip = left_behind_ids(entries)  # ほかのセットだけ延長して置いていかれたセット（帰った人）は通知しない
    for e in entries:
        if e.id in skip:
            continue
        st = alarm_state(e, now, mode)
        if st:
            out[e.id] = {**st, "planned_end_at": st["planned_end_at"].isoformat()}
    return out


def _visit_qs(store):
    return Visit.objects.filter(store=store).select_related("table", "customer", "primary_employee").prefetch_related(
        Prefetch("course_entries", queryset=CourseEntry.objects.select_related("employee", "course").prefetch_related("events", "guests", "course__extension_options")),
        Prefetch("lines", queryset=OrderLine.objects.select_related("cancelled_by").prefetch_related("back_targets__employee")),
        "checkouts__payments", "guests__employee", "visit_tags__tag",
    )


class FloorStateView(APIView):
    """営業・卓一覧。保存された終了予定時刻と現在時刻からアラームを再計算して返す。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def get(self, request):
        store = request.store
        st = _settings(store)
        now = timezone.now()
        visits = list(_visit_qs(store).filter(status="open"))
        entries = [e for v in visits for e in v.course_entries.all()]
        alarms = _alarms_for(entries, now, st.alarm_mode)
        running = {}
        for v in visits:
            active = [l for l in v.lines.all() if l.status == "active" and l.checkout_id is None]
            running[v.id] = str(compute_totals(line_inputs_from_orderlines(active), st, no_service_charge=services.visit_no_service_charge(v)).total)
        ctx = {"alarms": alarms, "running_totals": running}
        by_table: dict[int, list] = {}
        for v in visits:
            by_table.setdefault(v.table_id, []).append(VisitBriefSerializer(v, context=ctx).data)
        tables = [
            {"id": t.id, "name": t.name, "capacity": t.capacity, "color": t.color, "kind": t.kind, "visits": by_table.get(t.id, [])}
            for t in Table.objects.filter(store=store, is_active=True)
        ]
        # 当営業日の集計（ヘッダー用）。未精算 = 営業中伝票の見積合計、精算済 = 確定済み会計の合計（cash.day_summary の sales_total と同じ定義）
        business_date = current_business_date(store)
        unpaid_total = sum((D(x) for x in running.values()), ZERO)
        paid_total = Checkout.objects.filter(store=store, business_date=business_date, status="confirmed").aggregate(s=Sum("total"))["s"] or ZERO
        # 営業中の伝票に付いている従業員（担当・セットの担当・指名や同伴の対象）。待機キャストの判定に使う
        engaged: set[int] = set()
        for v in visits:
            if v.primary_employee_id:
                engaged.add(v.primary_employee_id)
            for e in v.course_entries.all():
                if e.is_active and e.employee_id:
                    engaged.add(e.employee_id)
            engaged.update(g.employee_id for g in v.guests.all() if g.employee_id and g.status == "present")
            for l in v.lines.all():
                if l.status == "active" and l.line_type != "product":
                    engaged.update(bt.employee_id for bt in l.back_targets.all())
        alarm_list = []
        for v in visits:
            for e in v.course_entries.all():
                a = alarms.get(e.id)
                if a:
                    alarm_list.append({
                        "visit_id": v.id, "slip_number": v.slip_number, "visit_public_id": v.public_id, "table_name": v.table.name, "entry_id": e.id,
                        "course_name": e.course_name, **a,
                        "label": e.label or f"{e.guest_count}名",  # 対象（人・グループ名）。表示文言は message
                    })
        alarm_list.sort(key=lambda a: a["remaining_seconds"])
        day = current_open_day(store)
        return Response({
            "server_now": now.isoformat(),
            "business_date": business_date.isoformat(),
            "business_day": {"id": day.id, "date": day.date.isoformat(), "status": day.status, "opening_float": str(day.opening_float)} if day else None,
            "alarm_mode": st.alarm_mode,
            "tables": tables,
            "alarms": alarm_list,
            "open_visit_count": len(visits),
            "unpaid_total": str(unpaid_total),
            "paid_total": str(paid_total),
            "sales_total": str(unpaid_total + paid_total),
            "engaged_employee_ids": sorted(engaged),
        })


class VisitListView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def get(self, request):
        store = request.store
        qs = _visit_qs(store)
        status_q = request.query_params.get("status")
        if status_q:
            qs = qs.filter(status=status_q)
        d = request.query_params.get("date")
        if d:
            qs = qs.filter(business_date=parse_date(d))
        st = _settings(store)
        now = timezone.now()
        visits = list(qs[:200])
        entries = [e for v in visits for e in v.course_entries.all()]
        return Response(VisitBriefSerializer(visits, many=True, context={"alarms": _alarms_for(entries, now, st.alarm_mode)}).data)

    @idempotent
    def post(self, request):
        visit = services.open_visit(request.store, request.user, request.data)
        audit(request, "visit.open", target=visit, changes={"table": visit.table.name, "guest_count": visit.guest_count})
        return _visit_response(request, visit.id, status=201)


class TagViewSet(_CatalogViewSet):
    """伝票タグのマスタ（store/tags）。権限の作法は商品・コース・卓と同じ（読む: settings.view、書く: catalog.edit。削除は停止）。"""

    model = Tag
    serializer_class = TagSerializer
    audit_prefix = "sales.tag"


class VisitPreviewView(APIView):
    """入店ウィザードの金額表示（保存しない）。セット・指名・同伴を open_visit と同じ規則で見積もる。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def post(self, request):
        return Response(services.preview_visit(request.store, request.data))


class VisitDetailView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def get(self, request, visit_id):
        visit = _visit_qs(request.store).filter(id=visit_id).first()
        if visit is None:
            raise ApiError("not_found", "伝票が見つかりません。", status=404)
        st = _settings(request.store)
        alarms = _alarms_for(list(visit.course_entries.all()), timezone.now(), st.alarm_mode)
        data = VisitSerializer(visit, context={"alarms": alarms}).data
        totals, _ = services.quote(visit)
        data["quote"] = totals.as_dict()
        data["server_now"] = timezone.now().isoformat()
        return Response(data)


def _visit_response(request, visit_id, status=200):
    visit = _visit_qs(request.store).get(pk=visit_id)
    st = _settings(request.store)
    alarms = _alarms_for(list(visit.course_entries.all()), timezone.now(), st.alarm_mode)
    data = VisitSerializer(visit, context={"alarms": alarms}).data
    totals, _ = services.quote(visit)
    data["quote"] = totals.as_dict()
    return Response(data, status=status)


class VisitCourseEntriesView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id):
        entry = services.add_course_entry(request.store, request.user, visit_id, request.data)
        audit(request, "visit.add_course", target=entry.visit, changes={"course": entry.course_name, "guest_count": entry.guest_count})
        return _visit_response(request, visit_id, status=201)


class ExtendView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id, entry_id):
        entry, line = services.extend_entry(request.store, request.user, visit_id, entry_id, request.data.get("option_id"),
                                            guest_count=request.data.get("guest_count"), minutes=request.data.get("minutes"), price=request.data.get("price"))
        audit(request, "visit.extend", target=entry.visit, changes={"entry_id": entry.id, "planned_end_at": entry.planned_end_at, "amount": line.amount,
                                                                    "minutes": line.extension_minutes, "unit_price": line.unit_price})
        resp = _visit_response(request, visit_id)
        resp.data["created_line_id"] = line.id
        return resp


class ExtendPreviewView(APIView):
    """延長したときの料金と新しい終了予定時刻（確認画面用）。minutes・price を渡すと、その時間・単価にしたときの見込み。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def get(self, request, visit_id, entry_id):
        from datetime import timedelta

        entry = CourseEntry.objects.filter(id=entry_id, visit_id=visit_id, store=request.store, is_active=True).select_related("visit__table").first()
        if entry is None:
            raise ApiError("not_found", "対象のコースが見つかりません。", status=404)
        if entry.is_unlimited or entry.planned_end_at is None:
            raise ApiError("not_extendable", "時間無制限のコースは延長できません。", status=409)
        st = _settings(request.store)
        qp = request.query_params
        cand = services.resolve_extension(entry, qp.get("option_id"), qp.get("minutes"), qp.get("price"))
        return Response(_extension_row(st, entry, cand, qp.get("guest_count")))


def _extension_row(st, entry, cand: dict, guest_count=None) -> dict:
    """
    延長 1 候補の見込み（料金・新しい終了予定）。guest_count = 延長する人数（指定が無ければ前の延長と同じ人数・初めては在席の全員）、
    max_guest_count = 選べる上限（在席人数。1 組あたりの料金の店舗は人数を選ばないので guest_count と同じ）。
    base_minutes・base_unit_price = 候補のままの時間・単価、price_step・minutes_step = 確認画面で横にスワイプして選ぶ刻み（入店時と同じ店舗設定）。
    """
    from datetime import timedelta

    minutes = cand["minutes"]
    present, max_count = services.extension_count_choice(st, entry, guest_count)
    return {
        # 人数を選べるか（1 人あたりの料金で、在席が 2 名以上のとき）
        "can_choose_count": st.price_basis == "per_person" and max_count > 1,
        "option_id": cand["option_id"],
        "amount": str(services.course_amount(st, cand["price"], present)),
        "unit_price": str(cand["price"]),
        "minutes": minutes,
        "base_unit_price": str(cand.get("base_price", cand["price"])),
        "base_minutes": cand.get("base_minutes", minutes),
        "per_person": st.price_basis == "per_person",
        "price_step": st.entry_price_step,
        "minutes_step": st.entry_minutes_step,
        "from_planned_end_at": timezone.localtime(entry.planned_end_at).isoformat(),
        "to_planned_end_at": timezone.localtime(entry.planned_end_at + timedelta(minutes=minutes)).isoformat(),
        "guest_count": present,
        "max_guest_count": max_count,
        "table_name": entry.visit.table.name,
        "label": entry.label,
    }


class ExtendOptionsView(APIView):
    """延長の候補ごとの見込み金額（卓詳細の右列）。候補が無いコースは従来の 1 件を返す。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def get(self, request, visit_id, entry_id):
        entry = CourseEntry.objects.filter(id=entry_id, visit_id=visit_id, store=request.store, is_active=True).select_related("visit__table", "course").first()
        if entry is None:
            raise ApiError("not_found", "対象のコースが見つかりません。", status=404)
        if entry.is_unlimited or entry.planned_end_at is None:
            return Response({"options": []})
        st = _settings(request.store)
        n = request.query_params.get("guest_count")
        return Response({"options": [_extension_row(st, entry, c, n) for c in services.extension_candidates(entry)]})


class GuestLeaveView(APIView):
    """客を 1 人退店にする（料金は変えない）。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id, guest_id):
        guest = services.leave_guest(request.store, request.user, visit_id, guest_id)
        audit(request, "visit.guest_leave", target=guest.visit, changes={"guest_id": guest.id, "seq": guest.seq})
        return _visit_response(request, visit_id)


class VisitTagsView(APIView):
    """伝票のタグの入れ替え。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def put(self, request, visit_id):
        visit = services.set_visit_tags(request.store, request.user, visit_id, request.data.get("tag_ids"))
        audit(request, "visit.tags", target=visit, changes={"tag_ids": sorted(visit.visit_tags.values_list("tag_id", flat=True))})
        return _visit_response(request, visit_id)


class ChangeUnlimitedView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id, entry_id):
        entry, line = services.change_to_unlimited(request.store, request.user, visit_id, entry_id)
        audit(request, "visit.change_unlimited", target=entry.visit, changes={"entry_id": entry.id, "amount": line.amount})
        resp = _visit_response(request, visit_id)
        resp.data["created_line_id"] = line.id
        return resp


class UnlimitedPreviewView(APIView):
    """無制限へ変更したときの料金を事前表示する（未設定ならエラー内容を返す）。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def get(self, request, visit_id, entry_id):
        entry = CourseEntry.objects.filter(id=entry_id, visit_id=visit_id, store=request.store).first()
        if entry is None:
            raise ApiError("not_found", "対象のコースが見つかりません。", status=404)
        st = _settings(request.store)
        unit, label = services.unlimited_change_price(st, entry)
        return Response({"unit_price": str(unit), "amount": str(services.course_amount(st, unit, entry.guest_count)), "label": label,
                         "target_course": st.default_unlimited_course.name})


class VisitLinesView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id):
        kind = request.data.get("kind") or "product"
        if kind == "product":
            line = services.add_product_line(request.store, request.user, visit_id, request.data)
        elif kind in FEE_LINE_TYPES:
            line = services.add_fee_line(request.store, request.user, visit_id, kind, request.data)
        elif kind == "discount":
            line = services.add_discount(request.store, request.user, visit_id, request.data)
        else:
            raise ApiError("validation_error", "明細の種別が不正です。")
        audit(request, f"line.add.{kind}", target=line.visit, changes={"line_id": line.id, "name": line.name, "amount": line.amount, **_discount_log([line])})
        return _visit_response(request, visit_id, status=201)


def _discount_log(lines) -> dict:
    """値引きした商品の明細（1 つあたりの額・理由）を操作履歴に残す。値引きが無ければ何も足さない。"""
    rows = [{"line_id": l.id, "name": l.name, "unit_discount": l.unit_discount, "reason": l.discount_reason} for l in lines if l.unit_discount]
    return {"product_discounts": rows} if rows else {}


MAX_BATCH_ITEMS = 50


def _add_line(request, visit_id, item: dict):
    kind = item.get("kind") or "product"
    if kind == "product":
        return services.add_product_line(request.store, request.user, visit_id, item)
    if kind in FEE_LINE_TYPES:
        return services.add_fee_line(request.store, request.user, visit_id, kind, item)
    if kind == "discount":
        return services.add_discount(request.store, request.user, visit_id, item)
    raise ApiError("validation_error", "明細の種別が不正です。")


class VisitLinesBatchView(APIView):
    """
    複数の注文（カート）をまとめて登録する。1件でもエラーなら全部登録しない（原子性）。
    {items: [{kind, product_id, quantity, back_targets, employee_id, ...}]}
    """

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id):
        items = request.data.get("items") or []
        if not isinstance(items, list) or not items:
            raise ApiError("validation_error", "注文する商品を選んでください。")
        if len(items) > MAX_BATCH_ITEMS:
            raise ApiError("validation_error", f"一度に注文できるのは {MAX_BATCH_ITEMS} 件までです。")
        with transaction.atomic():
            created = [_add_line(request, visit_id, item) for item in items]
        audit(request, "line.add.batch", target=created[0].visit,
              changes={"line_ids": [l.id for l in created], "names": [l.name for l in created], "total": sum((l.amount for l in created), ZERO),
                       **_discount_log(created)})
        resp = _visit_response(request, visit_id, status=201)
        resp.data["created_line_ids"] = [l.id for l in created]
        return resp


class LinesCancelBatchView(APIView):
    """直前の注文の取り消し（複数明細をまとめて取消。理由と操作者を記録）。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id):
        line_ids = request.data.get("line_ids") or []
        reason = (request.data.get("reason") or "").strip()
        if not isinstance(line_ids, list) or not line_ids:
            raise ApiError("validation_error", "取り消す明細を指定してください。")
        if len(line_ids) > MAX_BATCH_ITEMS:
            raise ApiError("validation_error", f"一度に取り消せるのは {MAX_BATCH_ITEMS} 件までです。")
        with transaction.atomic():
            lines = [services.cancel_line(request.store, request.user, visit_id, lid, reason) for lid in line_ids]
        audit(request, "line.cancel.batch", target=lines[0].visit, changes={"line_ids": [l.id for l in lines], "reason": reason})
        return _visit_response(request, visit_id)


class LineCancelView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id, line_id):
        line = services.cancel_line(request.store, request.user, visit_id, line_id, request.data.get("reason", ""))
        audit(request, "line.cancel", target=line.visit, changes={"line_id": line.id, "name": line.name, "reason": line.cancel_reason})
        return _visit_response(request, visit_id)


class LineDiscountView(APIView):
    """注文済みの商品の明細をあとから値引きする（0 = 値引きを外す）。{discount, discount_reason}"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id, line_id):
        line, before = services.discount_line(request.store, request.user, visit_id, line_id, request.data)
        audit(request, "line.discount", target=line.visit, changes={
            "line_id": line.id, "name": line.name, "quantity": line.quantity,
            "before": before,
            "after": {"unit_discount": line.unit_discount, "reason": line.discount_reason, "unit_price": line.unit_price, "amount": line.amount},
        })
        return _visit_response(request, visit_id)


class LineBackTargetsView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def put(self, request, visit_id, line_id):
        line = services.set_back_targets(request.store, request.user, visit_id, line_id, request.data.get("back_targets") or [])
        audit(request, "line.back_targets", target=line.visit, changes={"line_id": line.id})
        return _visit_response(request, visit_id)


class MoveTableView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id):
        visit = services.move_table(request.store, request.user, visit_id, request.data.get("table_id"))
        audit(request, "visit.move_table", target=visit, changes={"table": visit.table.name})
        return _visit_response(request, visit_id)


class ChangeEntryTimeView(APIView):
    """開始時刻の訂正（終了予定も同じ分だけずれる。料金は変わらない）。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id, entry_id):
        entry = services.change_entry_time(request.store, request.user, visit_id, entry_id, request.data.get("started_at"))
        audit(request, "visit.change_time", target=entry.visit, changes={"entry_id": entry.id, "started_at": entry.started_at, "planned_end_at": entry.planned_end_at})
        return _visit_response(request, visit_id)


class RemoveCourseEntryView(APIView):
    """セットごと外す（入力ミス用。人数からも外す）。料金だけなくすセットカットは明細の取消。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id, entry_id):
        entry = services.remove_course_entry(request.store, request.user, visit_id, entry_id, request.data.get("reason", ""))
        audit(request, "visit.remove_entry", target=entry.visit, changes={"entry_id": entry.id, "name": entry.course_name,
                                                                         "guest_count": entry.guest_count, "reason": (request.data.get("reason") or "").strip()})
        return _visit_response(request, visit_id)


class VisitCancelView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id):
        visit = services.cancel_visit(request.store, request.user, visit_id, request.data.get("reason", ""))
        audit(request, "visit.cancel", target=visit, changes={"reason": visit.cancel_reason})
        return _visit_response(request, visit_id)


class VisitQuoteView(APIView):
    """会計前の金額見積（明細の一部を選ぶと分割・個別会計の金額）。method（cash / card / receivable）でその支払方法の料率になる。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def post(self, request, visit_id):
        visit = Visit.objects.filter(id=visit_id, store=request.store).first()
        if visit is None:
            raise ApiError("not_found", "伝票が見つかりません。", status=404)
        card_base = request.data.get("card_base")
        totals, lines = services.quote(visit, request.data.get("line_ids"), request.data.get("method") or None,
                                       card_base=None if card_base in (None, "") else card_base,
                                       card_fee_waived=request.data.get("card_fee_waived") is True)
        data = totals.as_dict()
        data["line_ids"] = [l.id for l in lines]
        return Response(data)


class VisitCheckoutsView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, visit_id):
        checkout = services.confirm_checkout(request.store, request.user, visit_id, request.data)
        audit(request, "checkout.confirm", target=checkout, changes={"total": checkout.total, "kind": checkout.kind,
                                                                     "payments": [{"method": p.method, "amount": str(p.amount)} for p in checkout.payments.all()]})
        return Response(CheckoutSerializer(_checkout_qs(request.store).get(pk=checkout.pk)).data, status=201)


def _checkout_qs(store):
    return Checkout.objects.filter(store=store).select_related("visit__table", "confirmed_by", "voided_by").prefetch_related(
        "payments", "refunds", Prefetch("lines", queryset=OrderLine.objects.prefetch_related("back_targets__employee")),
        Prefetch("receipt_issues", queryset=ReceiptIssue.objects.select_related("issued_by", "cancelled_by").order_by("issued_at", "id")),
    )


class CheckoutDetailView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_SALES_VIEW)]

    def get(self, request, checkout_id):
        checkout = _checkout_qs(request.store).filter(id=checkout_id).first()
        if checkout is None:
            raise ApiError("not_found", "会計が見つかりません。", status=404)
        return Response(CheckoutSerializer(checkout).data)


class CheckoutFeeLinesView(APIView):
    """
    会計のあとに、付け忘れた呼び・同伴・指名などを付ける（その営業日を締めるまで。お客様の会計は変えない）。
    GET: この会計に付いている指名・同伴など。POST {kind, employee_id}: 付ける。
    already_paid: バックが変わった人のうち、その営業日のお渡しがもう済んでいる人（追加のお渡しが要るかもしれない。金額は出さない）
    """

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def get(self, request, checkout_id):
        checkout = Checkout.objects.filter(id=checkout_id, store=request.store).select_related("visit__table").first()
        if checkout is None:
            raise ApiError("not_found", "会計が見つかりません。", status=404)
        return Response(services.late_fee_payload(request.store, checkout))

    @idempotent
    def post(self, request, checkout_id):
        kind = request.data.get("kind")
        if kind not in FEE_LINE_TYPES:
            raise ApiError("validation_error", "種別が不正です。")
        line, changed = services.add_fee_after_checkout(request.store, request.user, checkout_id, kind, request.data)
        return _late_fee_response(request, "checkout.fee.add", line, line.checkout, changed, status=201)


class CheckoutFeeLineCancelView(APIView):
    """会計のあとに付けた呼び・同伴などを外す（押し間違い用。会計のときに付いていた明細は外せない）。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, checkout_id, line_id):
        line, changed = services.remove_fee_after_checkout(request.store, request.user, checkout_id, line_id)
        checkout = Checkout.objects.select_related("visit__table").get(pk=checkout_id, store=request.store)
        return _late_fee_response(request, "checkout.fee.cancel", line, checkout, changed)


def _late_fee_response(request, action: str, line, checkout, changed: list, status: int = 200) -> Response:
    from apps.staff.models import EmployeePayment

    audit(request, action, target=checkout, changes={
        "number": checkout.number, "line_id": line.id, "kind": line.line_type, "name": line.name, "uncharged_fee": line.uncharged_fee,
        "back_changed": [e.display_name for e in changed],
    })
    paid = set(EmployeePayment.objects.filter(store=request.store, employee__in=changed, work_date=checkout.business_date, is_voided=False)
               .values_list("employee_id", flat=True))
    return Response({**services.late_fee_payload(request.store, checkout), "line_id": line.id,
                     "already_paid": [e.display_name for e in changed if e.id in paid]}, status=status)


class CheckoutHandwriteView(APIView):
    """
    手書き領収書への転記用。会計で確定した金額をそのまま返す（再計算しない）。
    分割会計の場合は、この会計が伝票全体のうちどの範囲かを明示する。
    """

    def get_permissions(self):
        return [StoreCaps(CAP_SALES_VIEW)]

    def get(self, request, checkout_id):
        checkout = _checkout_qs(request.store).filter(id=checkout_id).first()
        if checkout is None:
            raise ApiError("not_found", "会計が見つかりません。", status=404)
        payments = [p for p in checkout.payments.all() if p.status in ("valid", "refunded")]
        cash = sum((p.amount for p in payments if p.method == "cash"), ZERO)
        card = sum((p.amount for p in payments if p.method == "card"), ZERO)
        receivable = sum((p.amount for p in payments if p.method == "receivable"), ZERO)
        tendered = sum((p.tendered or ZERO for p in payments if p.method == "cash"), ZERO)
        change = sum((p.change_amount for p in payments if p.method == "cash"), ZERO)
        siblings = Checkout.objects.filter(visit=checkout.visit, status="confirmed").exclude(id=checkout.id)
        # 会計のあとに付けた呼び・同伴など（お客様に請求していない明細）は、お客様の会計の明細に数えない
        lines = [l for l in checkout.lines.all() if l.uncharged_fee is None]
        visit_total = sum((c.total for c in siblings), ZERO) + (checkout.total if checkout.status == "confirmed" else ZERO)
        return Response({
            "checkout_id": checkout.id,
            "checkout_number": checkout.number,
            "checkout_public_id": checkout.public_id,
            "status": checkout.status,
            "slip_number": checkout.visit.slip_number,
            "visit_public_id": checkout.visit.public_id,
            "table_name": checkout.visit.table.name,
            "business_date": checkout.business_date,
            "confirmed_at": checkout.confirmed_at,
            "kind": checkout.kind,
            "scope_note": "伝票全体の会計です。" if checkout.kind == "full" and not siblings.exists()
            else f"分割会計です。この会計は伝票 {format_public_id(checkout.visit.public_id)} の一部（{len(lines)}明細）です。税額はこの会計分だけです。",
            "total": str(checkout.total),
            "total_excl_tax": str(checkout.total_excl_tax),
            "tax_total": str(checkout.tax_total),
            "tax_breakdown": checkout.tax_breakdown,
            "service_charge": str(checkout.service_charge),
            "discount_total": str(checkout.discount_total),
            "rounding_adjustment": str(checkout.rounding_adjustment),
            "card_fee": str(checkout.card_fee),
            "cash_paid": str(cash),
            "card_paid": str(card),
            "receivable_amount": str(receivable),
            "cash_tendered": str(tendered),
            "cash_change": str(change),
            "visit_total_all_checkouts": str(visit_total),
            "other_checkouts": [{"id": c.id, "number": c.number, "public_id": c.public_id, "total": str(c.total)} for c in siblings],
            "lines": [{"name": l.name, "amount": str(l.amount), "line_type": l.line_type} for l in lines],
            # 領収書を渡した記録（2 回目からは「再発行」と書く）
            "receipt_amount": str(receipts.receipt_amount(checkout)),
            "receipt_issues": ReceiptIssueSerializer(checkout.receipt_issues.all(), many=True).data,
        })


class CheckoutReceiptIssuesView(APIView):
    """領収書を渡した記録を付ける（手書き）。2 回目からは再発行として記録する。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, checkout_id):
        issue = receipts.record_issue(request.store, request.user, checkout_id,
                                      addressee=request.data.get("addressee") or "", proviso=request.data.get("proviso") or "")
        audit(request, "receipt.issue", target=issue.checkout, changes={
            "number": issue.checkout.number, "issued_via": issue.method, "amount": issue.amount, "addressee": issue.addressee,
            "proviso": issue.proviso, "reissue": issue.reissue,
        })
        return Response(ReceiptIssueSerializer(issue).data, status=201)


class ReceiptIssueCancelView(APIView):
    """打ち間違えた領収書の記録を取り消す（行は残す）。会計の取消と同じ権限。"""

    def get_permissions(self):
        return [StoreCaps(CAP_SALES_VOID)]

    @idempotent
    def post(self, request, issue_id):
        issue = receipts.cancel_issue(request.store, request.user, issue_id)
        audit(request, "receipt.issue.cancel", target=issue.checkout, changes={
            "number": issue.checkout.number, "issued_via": issue.method, "amount": issue.amount, "reissue": issue.reissue,
        })
        return Response(ReceiptIssueSerializer(issue).data)


class CheckoutDeleteView(APIView):
    """会計の取消（記録ごと削除）。理由は不要、店舗の 4 桁の暗証番号が必要。"""

    def get_permissions(self):
        return [StoreCaps(CAP_SALES_VOID)]

    @idempotent
    def post(self, request, checkout_id):
        void_pin.verify(request.store, str(request.data.get("pin") or ""))
        # 会社オーナーの PC からの取消は残さない。タブレットは会社の一覧どおり（pixis は残さない）、店長・スタッフなどの PC は残す（sales.void_policy）
        access = getattr(request, "store_access", None)
        keep = void_policy.keeps_history(access)
        # mode=refund: お客様に全額返す（伝票も取消・女の子のバックは給与に残す）／redo: 打ち間違い（伝票を会計前に戻す）
        # 締めた営業日の会計は、会社オーナーのアカウントだけ取り消せる（2026-12-31 の依頼。タブレット用・店長・スタッフは今までどおり不可）
        closed_ok = void_policy.can_cancel_closed_day(access)
        if request.data.get("mode") == "refund":
            summary = services.cancel_checkout_full(request.store, request.user, checkout_id, keep_history=keep, allow_closed=closed_ok)
        else:
            summary = services.delete_checkout(request.store, request.user, checkout_id, allow_closed=closed_ok)
        if keep:
            # 会計は消えているので、対象は ID で書く（削除履歴は要約の伝票 ID から伝票をたどる）
            audit(request, void_policy.TABLET_DELETE_ACTION, target_type="Checkout", target_id=str(summary["checkout_id"]), changes=summary)
        # 残さないときは、消した会計の要約を応答として返すだけで、どこにも保存しない
        return Response({"deleted": summary})


class CheckoutVoidView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_SALES_VOID)]

    @idempotent
    def post(self, request, checkout_id):
        if void_pin.is_set(request.store):
            void_pin.verify(request.store, str(request.data.get("pin") or ""))
        checkout = services.void_checkout(request.store, request.user, checkout_id, request.data.get("reason", ""),
                                          terminal_refund_done=bool(request.data.get("terminal_refund_done")))
        audit(request, "checkout.void", target=checkout, changes={"reason": checkout.void_reason, "total": checkout.total})
        return Response(CheckoutSerializer(_checkout_qs(request.store).get(pk=checkout.pk)).data)


class CheckoutRefundsView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_SALES_VOID)]

    @idempotent
    def post(self, request, checkout_id):
        refund = services.refund_checkout(request.store, request.user, checkout_id, request.data)
        audit(request, "checkout.refund", target=refund.checkout, changes={"amount": refund.amount, "method": refund.method, "reason": refund.reason})
        return Response(RefundSerializer(refund).data, status=201)


class ReceivableListView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_SALES_VIEW)]

    def get(self, request):
        qs = Receivable.objects.filter(store=request.store).select_related("checkout", "customer").prefetch_related("collections")
        status_q = request.query_params.get("status")
        if status_q:
            qs = qs.filter(status=status_q)
        return Response(ReceivableSerializer(qs[:300], many=True).data)


class ReceivableCollectView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    @idempotent
    def post(self, request, receivable_id):
        coll = services.collect_receivable(request.store, request.user, receivable_id, request.data)
        audit(request, "receivable.collect", target=coll.receivable, changes={"amount": coll.amount, "method": coll.method})
        return Response(ReceivableSerializer(Receivable.objects.prefetch_related("collections").get(pk=coll.receivable_id)).data, status=201)


def _parse_range(request) -> tuple[date, date]:
    store = request.store
    today = current_business_date(store)
    d = request.query_params.get("date")
    if d:
        p = parse_date(d)
        if p is None:
            raise ApiError("validation_error", "日付の形式が正しくありません。")
        return p, p
    f = parse_date(request.query_params.get("from") or "") or today
    t = parse_date(request.query_params.get("to") or "") or f
    if t < f:
        f, t = t, f
    return f, t


class SalesHistoryView(APIView):
    """売上・会計履歴（営業日単位）。"""

    def get_permissions(self):
        return [StoreCaps(CAP_SALES_VIEW)]

    def get(self, request):
        f, t = _parse_range(request)
        qs = _checkout_qs(request.store).filter(business_date__gte=f, business_date__lte=t).order_by("-confirmed_at")
        checkouts = list(qs[:500])
        confirmed = [c for c in checkouts if c.status == "confirmed"]
        pay = {"cash": ZERO, "card": ZERO, "receivable": ZERO}
        for c in confirmed:
            for p in c.payments.all():
                if p.status == "valid":
                    pay[p.method] += p.amount
        refunds = sum((r.amount for c in confirmed for r in c.refunds.all()), ZERO)
        guest_count = Visit.objects.filter(store=request.store, business_date__gte=f, business_date__lte=t).exclude(status="cancelled").aggregate(s=Sum("guest_count"))["s"] or 0
        total = sum((c.total for c in confirmed), ZERO)
        return Response({
            "from": f, "to": t,
            "summary": {
                "checkout_count": len(confirmed), "voided_count": len(checkouts) - len(confirmed), "total": str(total),
                "cash": str(pay["cash"]), "card": str(pay["card"]), "receivable": str(pay["receivable"]), "refunds": str(refunds),
                "guest_count": guest_count, "avg_per_guest": str((total / guest_count).quantize(D("1"))) if guest_count else None,
            },
            "checkouts": CheckoutSerializer(checkouts, many=True).data,
        })
