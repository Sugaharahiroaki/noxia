"""
従業員管理の画面: 人・役割・時給・支払い方・個人のバックを 1 回で登録・変更する API（処理は employee_setup）。

  GET  staff/employee-setup            一覧に出す「時給」「支払い方」（見る権限のある部分だけ）
  POST staff/employee-setup            新しく登録（人＋役割＋時給＋支払い方＋バック）
  PUT  staff/employee-setup/<id>       1 人分をまとめて変更（送ってきた部分だけ）
見る = employees.view、変える = employees.edit。時給・支払い方・バックの部分は、それぞれの権限も要る。
"""
from __future__ import annotations

from django.db import transaction
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.idempotency import idempotent
from apps.core.permissions import CAP_EMPLOYEES_EDIT, CAP_EMPLOYEES_VIEW, StoreCaps

from . import employee_setup
from .serializers import EmployeeSerializer
from .views import _employee_qs, _get_employee


def _result(request, emp) -> dict:
    fresh = _employee_qs(request.store, True).get(pk=emp.pk)
    setup = employee_setup.summary(request.store, request.store_access.caps, [emp.id])
    return {"employee": EmployeeSerializer(fresh, context={"store": request.store}).data, "setup": setup["rows"][0]}


class EmployeeSetupView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_EMPLOYEES_VIEW, write_caps=(CAP_EMPLOYEES_EDIT,))]

    def get(self, request):
        include_all = request.query_params.get("company") == "1" and request.store_access.role in ("owner", "admin", "operator")
        ids = _employee_qs(request.store, include_all_company=include_all).values_list("id", flat=True)
        return Response(employee_setup.summary(request.store, request.store_access.caps, ids))

    @idempotent
    @transaction.atomic
    def post(self, request):
        emp = employee_setup.save(request, None, request.data)
        return Response(_result(request, emp), status=201)


class EmployeeSetupDetailView(APIView):
    def get_permissions(self):
        return [StoreCaps(CAP_EMPLOYEES_VIEW, write_caps=(CAP_EMPLOYEES_EDIT,))]

    @idempotent
    @transaction.atomic
    def put(self, request, employee_id):
        # 別の会社の人は 404、この店舗に配属のない人は会社オーナー（管理者・運営者）だけ
        emp = employee_setup.save(request, _get_employee(request, employee_id), request.data)
        return Response(_result(request, emp))
