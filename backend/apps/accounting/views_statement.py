"""月次の損益計算書（前日までの概算）と、そこに入れる家賃の設定の API。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.db import transaction
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.audit import audit
from apps.core.business_date import business_date_now
from apps.core.exceptions import ApiError
from apps.core.idempotency import idempotent
from apps.core.models import Store
from apps.core.permissions import CAP_ACCOUNTING_VIEW, CAP_SETTINGS_EDIT, CAP_SETTINGS_VIEW, StoreCaps

from . import compensation, statement
from .models import StoreRent
from .views import get_taxpayer, parse_month

MAX_RENT = Decimal("99999999")


class StatementView(APIView):
    """GET ?month=YYYY-MM[&store=ID]。month が無ければ今月。store が無ければ事業者の全店。何も書き込まない。"""

    def get_permissions(self):
        return [StoreCaps(CAP_ACCOUNTING_VIEW)]

    def get(self, request):
        tp = get_taxpayer(request)
        p = request.query_params
        month = parse_month(p["month"]) if p.get("month") else business_date_now(request.store).replace(day=1)
        store = None
        if p.get("store"):
            store = Store.objects.filter(id=p["store"], company=request.store.company).first() if p["store"].isdigit() else None
            if store is None or compensation.taxpayer_for(store) != tp:
                raise ApiError("not_found", "店舗が見つかりません。", status=404)
        return Response(statement.monthly_statement(tp, month, store=store))


class RentsView(APIView):
    """この店舗の家賃（月額・何月分から）。金額は損益と同じく経理を見られる人だけに出す。"""

    def get_permissions(self):
        return [StoreCaps(CAP_SETTINGS_VIEW, CAP_ACCOUNTING_VIEW, write_caps=(CAP_SETTINGS_EDIT,))]

    def get(self, request):
        return Response(statement.rent_payload(request.store))

    @idempotent
    @transaction.atomic
    def post(self, request):
        """{"from_month": "YYYY-MM", "amount": "300000"}。同じ月の行があれば金額を直す。"""
        month = parse_month(request.data.get("from_month"))
        try:
            amount = Decimal(str(request.data.get("amount", "")).strip())
            valid = amount.is_finite() and amount == amount.to_integral_value() and 0 <= amount <= MAX_RENT
        except InvalidOperation:
            valid = False
        if not valid:
            raise ApiError("validation_error", "家賃は 0円以上の円単位で入力してください。", details={"amount": "0円以上の整数"})
        old = StoreRent.objects.select_for_update().filter(store=request.store, from_month=month).first()
        before = old.amount if old is not None else None
        StoreRent.objects.update_or_create(store=request.store, from_month=month, defaults={"amount": amount, "updated_by": request.user})
        audit(request, "settings.update", target=request.store, changes={f"家賃（{month.year}年{month.month}月分から・月額）": {"before": before, "after": amount}})
        return Response(statement.rent_payload(request.store))


class RentDetailView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_SETTINGS_VIEW, CAP_ACCOUNTING_VIEW, write_caps=(CAP_SETTINGS_EDIT,))]

    @transaction.atomic
    def delete(self, request, rent_id):
        rent = StoreRent.objects.select_for_update().filter(id=rent_id, store=request.store).first()
        if rent is None:
            raise ApiError("not_found", "家賃の設定が見つかりません。", status=404)
        m = rent.from_month
        audit(request, "settings.update", target=request.store, changes={f"家賃（{m.year}年{m.month}月分から・月額）": {"before": rent.amount, "after": None}})
        rent.delete()
        return Response(statement.rent_payload(request.store))
