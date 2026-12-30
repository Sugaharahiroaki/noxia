"""
レシートプリンターの API。

- 設定: 店舗のメンバーなら読める（印刷ボタンを出すかどうかに使う）。変更は店舗設定の権限＋パスワード再確認。
- 伝票: 画面のプレビュー（slip）と、プリンターに渡すデータ（epos_xml）を返す。印刷そのものは iPad のエプソンのアプリが行う。
  プリンターを使わない店でも、概算伝票などは画面で見せられる（printable=false）。
- 会計の前（営業中の伝票）に出すのは 会計伝票（かんたん）・精算伝票（明細つき）・概算伝票（いま／延長したら）の 3 種類。
  どれも見るだけで、何も記録しない。金額は sales.services の見積（quote / estimate_tiers / per_person_amount）そのまま。
"""
from __future__ import annotations

from django.db.models import Prefetch, prefetch_related_objects
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core import terms
from apps.core.audit import audit
from apps.core.exceptions import ApiError
from apps.core.idempotency import idempotent
from apps.core.permissions import CAP_CLOSING, CAP_FLOOR, CAP_SETTINGS_EDIT, StoreCaps
from apps.sales import receipts
from apps.sales.models import ReceiptIssue, ReceiptIssueMethod

from . import documents
from .models import PrinterConfig
from .serializers import PrinterConfigSerializer
from .slip import Slip, to_epos_xml

DOC_FLAGS = {
    "bill": "print_bill", "statement": "print_statement", "estimate": "print_estimate",
    "receipt": "print_receipt", "ryoshusho": "print_ryoshusho", "closing": "print_closing", "test": None,
}


def config_for(store) -> PrinterConfig:
    cfg, _ = PrinterConfig.objects.get_or_create(store=store)
    return cfg


def printable(cfg: PrinterConfig, kind: str) -> bool:
    flag = DOC_FLAGS.get(kind)
    return bool(cfg.enabled and (flag is None or getattr(cfg, flag)))


def slip_response(cfg: PrinterConfig, slip: Slip, **extra) -> Response:
    return Response({
        "slip": slip.as_dict(),
        # 絵として印字する伝票（横型の領収書）は、ブラウザが slip.canvas を描いて画像の XML にする（ここでは作らない）
        "epos_xml": "" if slip.canvas else to_epos_xml(slip),
        "printable": printable(cfg, slip.kind),
        "paper_width": cfg.paper_width,
        **extra,
    })


class PrinterConfigView(APIView):
    def get_permissions(self):
        return [StoreCaps(write_caps=(CAP_SETTINGS_EDIT,))]

    def get(self, request):
        return Response(PrinterConfigSerializer(config_for(request.store)).data)

    def put(self, request):
        cfg = config_for(request.store)
        ser = PrinterConfigSerializer(cfg, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        audit(request, "printing.config.update", target=cfg, changes={k: v for k, v in ser.validated_data.items()})
        return Response(PrinterConfigSerializer(cfg).data)


class TestPrintView(APIView):
    def get_permissions(self):
        return [StoreCaps()]

    def get(self, request):
        cfg = config_for(request.store)
        return slip_response(cfg, documents.test_slip(cfg))


def _open_visit(request, visit_id):
    """この店舗の営業中の伝票（別の店舗の ID は 404、会計済み・取消済みは 409）。"""
    from apps.sales.models import CourseEntry, Visit

    visit = (Visit.objects.filter(id=visit_id, store=request.store).select_related("table", "store__settings")
             .prefetch_related(Prefetch("course_entries", queryset=CourseEntry.objects.filter(is_active=True)), "guests", "visit_tags__tag").first())
    if visit is None:
        raise ApiError("not_found", "伝票が見つかりません。", status=404)
    if visit.status != "open":
        raise ApiError("visit_closed", "この伝票は会計済みです。", status=409)
    return visit


def _unpaid(visit):
    """未会計の明細の見積（標準の料率。卓詳細・明細の画面と同じ金額）と、その明細（付けたキャストつき）、会計済みの明細があるか。"""
    from apps.sales import services as sales_services

    totals, lines = sales_services.quote(visit)
    prefetch_related_objects(lines, "back_targets__employee")
    has_paid = visit.lines.filter(status="active", checkout__isnull=False).exists()
    return totals, lines, has_paid


class BillPrintView(APIView):
    """会計伝票（会計の前）: セット・指名・注文の合計と、小計〜合計・お一人様の金額だけのかんたんな伝票。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def get(self, request, visit_id):
        from apps.sales import services as sales_services

        visit = _open_visit(request, visit_id)
        totals, lines, has_paid = _unpaid(visit)
        present = sales_services.visit_present_count(visit)
        cfg = config_for(request.store)
        slip = documents.bill_slip(cfg, visit, totals, lines, present, sales_services.per_person_amount(totals.total, present),
                                   labels=terms.term_labels(request.store), has_paid=has_paid)
        return slip_response(cfg, slip)


class StatementPrintView(APIView):
    """精算伝票（会計の前）: 明細を 1 つずつ（商品は付けたキャストごとの数量・金額まで）出す伝票。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def get(self, request, visit_id):
        from apps.sales import services as sales_services

        visit = _open_visit(request, visit_id)
        totals, lines, has_paid = _unpaid(visit)
        cfg = config_for(request.store)
        slip = documents.statement_slip(cfg, visit, totals, lines, sales_services.visit_present_count(visit),
                                        labels=terms.term_labels(request.store), has_paid=has_paid)
        return slip_response(cfg, slip)


class EstimatePrintView(APIView):
    """概算伝票: いま会計したら／延長したら（延長の候補ごと）の金額。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def get(self, request, visit_id):
        from apps.sales import services as sales_services

        visit = _open_visit(request, visit_id)
        tiers = sales_services.estimate_tiers(visit)
        _totals, lines, _has_paid = _unpaid(visit)
        cfg = config_for(request.store)
        slip = documents.estimate_slip(cfg, visit, tiers, sales_services.visit_present_count(visit),
                                       lines=lines, labels=terms.term_labels(request.store))
        return slip_response(cfg, slip, tiers=tiers)


def _get_checkout(request, checkout_id):
    from apps.sales.models import Checkout

    from apps.sales.models import OrderLine

    lines = OrderLine.objects.select_related("course_entry").prefetch_related("back_targets__employee")
    c = (Checkout.objects.filter(id=checkout_id, store=request.store).select_related("visit__table")
         .prefetch_related(Prefetch("lines", queryset=lines), "payments", "visit__guests").first())
    if c is None:
        raise ApiError("not_found", "会計が見つかりません。", status=404)
    return c


class ReceiptPrintView(APIView):
    """会計のあとの精算伝票（これまでの「レシート」）。会計の前の精算伝票の形に入金内訳を足し、会計で確定した金額をそのまま印字する。"""

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def get(self, request, checkout_id):
        from apps.sales import services as sales_services

        checkout = _get_checkout(request, checkout_id)
        cfg = config_for(request.store)
        slip = documents.receipt_slip(cfg, checkout, sales_services.visit_present_count(checkout.visit), labels=terms.term_labels(request.store))
        return slip_response(cfg, slip)


def _ryoshusho_issued(store, checkout) -> bool:
    """もう渡したか（印刷・手書きのどちらでも。取り消した記録は数えない）。売上・会計履歴の「発行済」と同じ記録を見る。"""
    return ReceiptIssue.objects.filter(store=store, checkout=checkout, cancelled_at__isnull=True).exists()


class RyoshushoPrintView(APIView):
    """
    領収書（横型。収入印紙を貼る枠つき）。GET は宛名なしの下見（記録しない）、POST で発行（宛名・但し書きを入れる。発行の記録を残し、
    2 回目からは「再発行」と印字）。領収額 = 現金＋カード（未収は含めない）。取消済みの会計・領収額 0 円は出さない。
    no_date: 日付を印字しない（手書き用に空ける）。split: 何枚に分けるか（人数で割るなど。1 = 分けない）。
    応答の slips は 1 枚ごとの領収書（分けないときは 1 つ）、amounts はその金額、people は「人数で割る」の人数（在席）。
    """

    def get_permissions(self):
        return [StoreCaps(CAP_FLOOR)]

    def _check(self, checkout):
        if checkout.status != "confirmed":
            raise ApiError("checkout_voided", "取消済みの会計の領収書は出せません。", status=409)
        if documents.ryoshusho_amounts(checkout)["amount"] <= 0:
            raise ApiError("validation_error", "領収する金額がありません（全額が後日のお支払いです）。")

    def _respond(self, request, cfg, checkout, *, addressee: str, proviso: str, reissue: bool, no_date: bool, split: int):
        from apps.sales import services as sales_services

        parts = documents.ryoshusho_parts(checkout, split)
        slips = [documents.ryoshusho_slip(cfg, checkout, addressee=addressee, proviso=proviso, reissue=reissue, no_date=no_date, part=p) for p in parts]
        return slip_response(cfg, slips[0], slips=[s.as_dict() for s in slips], amounts=[str(p["amount"]) for p in parts],
                             people=sales_services.visit_present_count(checkout.visit), no_date=no_date,
                             issued_before=reissue, proviso_default=cfg.ryoshusho_proviso)

    def get(self, request, checkout_id):
        checkout = _get_checkout(request, checkout_id)
        self._check(checkout)
        cfg = config_for(request.store)
        q = request.query_params
        split = receipts.parse_split(q.get("split"), documents.ryoshusho_amounts(checkout)["amount"])
        return self._respond(request, cfg, checkout, addressee=q.get("addressee", ""), proviso=q.get("proviso", ""),
                             reissue=_ryoshusho_issued(request.store, checkout), no_date=q.get("no_date") == "1", split=split)

    @idempotent
    def post(self, request, checkout_id):
        checkout = _get_checkout(request, checkout_id)
        self._check(checkout)
        addressee = str(request.data.get("addressee") or "").strip()[:40]
        proviso = str(request.data.get("proviso") or "").strip()[:40]
        no_date = request.data.get("no_date") is True
        split = receipts.parse_split(request.data.get("split"), documents.ryoshusho_amounts(checkout)["amount"])
        cfg = config_for(request.store)
        # 発行の記録（売上・会計履歴の「発行済」に出る）。再発行かどうかも記録と同時に決める
        issue = receipts.record_issue(request.store, request.user, checkout.id, addressee=addressee,
                                      proviso=proviso or cfg.ryoshusho_proviso, method=ReceiptIssueMethod.PRINTED,
                                      split_count=split, date_blank=no_date)
        issued = issue.reissue
        audit(request, "print.ryoshusho", target=checkout, changes={
            "number": checkout.number, "addressee": addressee, "proviso": proviso or cfg.ryoshusho_proviso,
            "amount": documents.ryoshusho_amounts(checkout)["amount"], "reissue": issued, "split_count": split, "date_blank": no_date,
        })
        return self._respond(request, cfg, checkout, addressee=addressee, proviso=proviso, reissue=issued, no_date=no_date, split=split)


class ClosingPrintView(APIView):
    """レジ締め伝票（営業日の集計。締め前に出すと「締め前」と印字）。"""

    def get_permissions(self):
        return [StoreCaps(CAP_CLOSING)]

    def get(self, request, day_id):
        from apps.cash import services as cash_services
        from apps.cash.models import BusinessDay

        day = BusinessDay.objects.filter(id=day_id, store=request.store).select_related("closed_by").first()
        if day is None:
            raise ApiError("not_found", "営業日が見つかりません。", status=404)
        cfg = config_for(request.store)
        return slip_response(cfg, documents.closing_slip(cfg, day, cash_services.day_summary(day)))
