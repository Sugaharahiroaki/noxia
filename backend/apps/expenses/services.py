"""
領収書ワークフローの業務ロジック（登録 → AI 読取 → 確認 → 承認 → 会計への反映）、買掛金、仕訳の差し込み。
views は薄く、判断はここに置く。
"""
from __future__ import annotations

import io
import logging
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.dateparse import parse_date

from apps.accounting import books, journals
from apps.accounting.books import TAX_CATEGORIES
from apps.accounting.compensation import taxpayer_for
from apps.accounting.models import Account, Evidence, Expense, Journal
from apps.accounting.serializers import validate_tax_breakdown
from apps.core import jobs
from apps.core.exceptions import ApiError
from apps.core.models import CompanySettings
from apps.core.money import D, ZERO

from . import account_lines, duplicates
from .models import ExpenseReceipt, ExpenseReceiptEvent, OcrStatus, Payable, PayablePayment, ReceiptPaymentMethod, ReceiptStatus
from .ocr.providers import PROMPT_VERSION, get_provider, server_provider_name
from .ocr.schema import OcrResult, normalize_invoice_number

log = logging.getLogger("yorumiru.expenses")

EDITABLE_STATUSES = (ReceiptStatus.DRAFT, ReceiptStatus.PENDING, ReceiptStatus.RETURNED)
# 税率の内訳が無いときに、税区分から決める税率（purchase_10 は内訳なし＝10%）
NO_BREAKDOWN_RATE = {"purchase_8": "8", "non_taxable": "0", "out_of_scope": "0"}
# AI に選ばせない科目（決算整理・人件費・現金過不足など、領収書 1 枚からは決まらないもの）
AI_EXCLUDED_ACCOUNT_KEYS = {"opening_inventory", "closing_inventory", "salary", "cast_fee", "depreciation", "bad_debt", "cash_shortage", "opening_cost_amort",
                            "card_fee", "interest"}
APPROVABLE_STATUSES = (ReceiptStatus.PENDING,)
# 帳簿に入れないと決めた状態。もう一度登録する（restore）・一覧から消す（delete_receipt）ができる
CLOSED_STATUSES = (ReceiptStatus.REJECTED, ReceiptStatus.VOIDED)
EXPENSE_PAID_FROM = {"owner_personal": "owner_personal", "bank": "bank", "card": "card"}
# AI が科目を決められなかったレシートを入れる科目（お店で使う消耗品として。あとから PC の「経費・領収書管理」で直せる）
FALLBACK_ACCOUNT = "supplies"


# --- 共通 ---------------------------------------------------------------------------------
def snapshot(r: ExpenseReceipt) -> dict:
    return {
        "status": r.status, "payment_method": r.payment_method, "receipt_date": r.receipt_date.isoformat() if r.receipt_date else None, "vendor": r.vendor,
        "total_amount": str(r.total_amount) if r.total_amount is not None else None, "tax_breakdown": r.tax_breakdown, "invoice_number": r.invoice_number,
        "summary": r.summary, "memo": r.memo, "approved_date": r.approved_date.isoformat() if r.approved_date else None, "approved_vendor": r.approved_vendor,
        "approved_amount": str(r.approved_amount) if r.approved_amount is not None else None, "account": r.account.key if r.account_id else None,
        "approved_tax_category": r.approved_tax_category, "approved_store": r.approved_store_id, "approved_payment_method": r.approved_payment_method,
        "approved_tax_breakdown": r.approved_tax_breakdown, "auto_approved": r.auto_approved,
    }


def event(r: ExpenseReceipt, action: str, actor, *, before: dict | None = None, after: dict | None = None, reason: str = "") -> ExpenseReceiptEvent:
    return ExpenseReceiptEvent.objects.create(receipt=r, action=action, actor=actor if getattr(actor, "is_authenticated", False) else None,
                                              before=before or {}, after=after or {}, reason=(reason or "")[:300])


def _diff(before: dict, after: dict) -> tuple[dict, dict]:
    b = {k: v for k, v in before.items() if after.get(k) != v}
    a = {k: v for k, v in after.items() if before.get(k) != v}
    return b, a


def account_candidates(receipt: ExpenseReceipt) -> list[dict]:
    """AI に渡す勘定科目の候補（費用・売上原価の有効な科目。名前と key だけ。個人情報は含まない）。"""
    tp = receipt.taxpayer or taxpayer_for(receipt.store)
    if tp is None:
        return [{"key": a[0], "name": a[2]} for a in books.STANDARD_ACCOUNTS if a[4] in ("expense", "cogs") and a[0] not in AI_EXCLUDED_ACCOUNT_KEYS]
    accounts = books.ensure_accounts(tp)
    return [{"key": a.key, "name": a.name} for a in accounts.values()
            if a.category in ("expense", "cogs") and a.is_active and a.key not in AI_EXCLUDED_ACCOUNT_KEYS]


def image_for_ai(data: bytes, content_type: str) -> bytes:
    """AI へ送る画像: 長辺を縮小し JPEG に再エンコード（EXIF を落とす）。PDF はそのまま。"""
    if content_type == "application/pdf":
        return data
    try:
        from PIL import Image, ImageOps

        if content_type in ("image/heic", "image/heif"):
            try:
                import pillow_heif

                pillow_heif.register_heif_opener()
            except ImportError:
                return data
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
        max_edge = int(getattr(settings, "RECEIPT_AI_MAX_EDGE", 2000))
        long_ = max(img.width, img.height)
        if long_ > max_edge:
            scale = max_edge / long_
            img = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=85, optimize=True)
        return out.getvalue()
    except Exception:  # noqa: BLE001
        return data


def ai_month_spent(company) -> Decimal:
    today = timezone.localdate()
    return ExpenseReceipt.objects.filter(company=company, created_at__year=today.year, created_at__month=today.month).aggregate(s=Sum("ocr_cost_jpy"))["s"] or ZERO


def ai_availability(company) -> dict:
    cs = CompanySettings.objects.filter(company=company).first()
    server = server_provider_name()
    spent = ai_month_spent(company)
    budget = cs.ai_monthly_budget_jpy if cs else Decimal("3000")
    enabled = bool(cs and cs.ai_enabled)
    provider = (cs.ai_provider if cs and cs.ai_provider else server) if enabled else ""
    reason = ""
    if not enabled:
        reason = "会社設定で AI 読取がオフです（手入力）"
    elif provider in ("none", "off", "") or (provider == "mock" and not getattr(settings, "RECEIPT_AI_ALLOW_MOCK", True)):
        # 本番では模擬の読取（mock）を使わない。サーバーに Anthropic のキーを入れる（deploy/set-ai-key.sh）まで手入力
        reason = "サーバーに AI の接続設定がありません（手入力）"
    elif provider == "anthropic" and (not getattr(settings, "ANTHROPIC_API_KEY", "") or server != "anthropic"):
        reason = "サーバーに AI の API キーが設定されていません（手入力）"
    elif budget and budget > 0 and spent >= budget:
        reason = "今月の AI の予算を使い切りました（手入力）"
    return {"enabled": enabled, "provider": provider, "server_provider": server, "available": enabled and not reason, "reason": reason,
            "budget_jpy": str(budget), "spent_jpy": str(spent), "model": getattr(settings, "RECEIPT_AI_MODEL", ""),
            "auto_confirm": bool(cs.ai_auto_confirm) if cs else True}


# --- 登録 ---------------------------------------------------------------------------------
@transaction.atomic
def create_receipt(request, *, file, payment_method: str, memo: str = "", origin: str = "", captured_at=None, values: dict | None = None,
                   store=None, client_key: str = "", auto_submit: bool = False) -> ExpenseReceipt:
    from apps.accounting.uploads import inspect_upload
    from apps.accounting.views import create_evidence

    store = store or request.store
    if payment_method not in ReceiptPaymentMethod.values:
        raise ApiError("validation_error", "支払方法を選んでください。")
    st = getattr(store, "settings", None)
    if st is not None and not getattr(st, "receipt_capture_enabled", True):
        raise ApiError("disabled", "この店舗では領収書の登録を使えません（店舗設定）。", status=409)
    info = inspect_upload(file)
    file.seek(0)
    tp = taxpayer_for(store)
    values = values or {}
    rdate = parse_date(values.get("receipt_date") or "") if values.get("receipt_date") else None
    amount = D(values["total_amount"]) if values.get("total_amount") not in (None, "") else None
    ev = create_evidence(request, file, info, kind="receipt", taxpayer=tp, transaction_date=rdate or timezone.localdate(), amount=amount,
                         counterparty=values.get("vendor") or "", description=(memo or "")[:200], origin=origin, captured_at=captured_at, store=store)
    r = ExpenseReceipt.objects.create(
        company=store.company, store=store, taxpayer=tp, evidence=ev, status=ReceiptStatus.DRAFT, payment_method=payment_method,
        submitted_by=request.user, memo=(memo or "")[:200], receipt_date=rdate, vendor=(values.get("vendor") or "")[:100], total_amount=amount,
        summary=(values.get("summary") or "")[:100], client_key=client_key or "",
    )
    r.duplicate_candidates = duplicates.find_candidates(r)
    r.save(update_fields=["duplicate_candidates", "updated_at"])
    event(r, "create", request.user, after=snapshot(r))
    start_ocr(r, request.user, auto_submit=auto_submit)
    return r


def start_ocr(r: ExpenseReceipt, user, *, auto_submit: bool = False) -> None:
    """AI 読取を始める。auto_submit なら、読み取れたときにそのまま登録する（読み取れなければ下書きに残す）。"""
    avail = ai_availability(r.company)
    if not avail["available"]:
        mark_ocr_skipped(r, avail["reason"])
        return
    job = jobs.enqueue("expenses.ocr", {"receipt_id": r.id, "auto_submit": auto_submit}, company=r.company, created_by=user if getattr(user, "is_authenticated", False) else None)
    r.ocr_status = OcrStatus.RUNNING
    r.status = ReceiptStatus.OCR_RUNNING
    r.ocr_job = job
    r.ocr_error = ""
    r.save(update_fields=["ocr_status", "status", "ocr_job", "ocr_error", "updated_at"])


def mark_ocr_skipped(r: ExpenseReceipt, reason: str) -> None:
    r.ocr_status = OcrStatus.SKIPPED
    r.ocr_error = (reason or "")[:300]
    if r.status in (ReceiptStatus.DRAFT, ReceiptStatus.OCR_RUNNING):
        r.status = ReceiptStatus.PENDING if r.submitted_at else ReceiptStatus.DRAFT
    r.save(update_fields=["ocr_status", "ocr_error", "status", "updated_at"])
    event(r, "ocr_skipped", None, reason=reason)


def mark_ocr_failed(r: ExpenseReceipt, reason: str) -> None:
    r.ocr_status = OcrStatus.FAILED
    r.ocr_error = (reason or "")[:300]
    if r.status == ReceiptStatus.OCR_RUNNING:
        r.status = ReceiptStatus.PENDING if r.submitted_at else ReceiptStatus.DRAFT
    r.save(update_fields=["ocr_status", "ocr_error", "status", "updated_at"])
    event(r, "ocr_failed", None, reason=reason)


def apply_ocr_result(r: ExpenseReceipt, res: OcrResult, *, auto_submit: bool = False) -> None:
    r.ocr_status = OcrStatus.DONE
    r.ocr_provider, r.ocr_model, r.ocr_prompt_version = res.provider, res.model, res.prompt_version or PROMPT_VERSION
    r.ocr_raw = res.raw
    r.ocr_date = parse_date(res.date) if res.date else None
    r.ocr_vendor = res.vendor[:100]
    r.ocr_total = res.total
    r.ocr_tax_breakdown = res.tax_breakdown
    r.ocr_invoice_number = res.invoice_number
    r.ocr_summary = res.summary[:100]
    r.ocr_suggested_account_key = res.suggested_accounts[0]["key"] if res.suggested_accounts else ""
    r.ocr_account_lines = res.account_lines
    r.ocr_confidence = {"missing_fields": res.missing_fields, "warnings": res.warnings, "suggested_accounts": res.suggested_accounts, "is_receipt": res.is_receipt,
                        "receipt_count": res.receipt_count}
    r.ocr_cost_jpy = res.cost_jpy
    r.ocr_error = ""
    # スタッフの確認値が空のところだけ AI の値を入れる（人が直してから登録する）
    if r.receipt_date is None and r.ocr_date:
        r.receipt_date = r.ocr_date
    if not r.vendor and r.ocr_vendor:
        r.vendor = r.ocr_vendor
    if r.total_amount is None and r.ocr_total is not None:
        r.total_amount = r.ocr_total
    if not r.tax_breakdown and r.ocr_tax_breakdown:
        r.tax_breakdown = r.ocr_tax_breakdown
    if not r.invoice_number and r.ocr_invoice_number:
        r.invoice_number = r.ocr_invoice_number
    if not r.summary and r.ocr_summary:
        r.summary = r.ocr_summary
    if r.status == ReceiptStatus.OCR_RUNNING:
        r.status = ReceiptStatus.PENDING if r.submitted_at else ReceiptStatus.DRAFT
    r.auto_note = ""
    r.duplicate_candidates = duplicates.find_candidates(r)
    # 読取の前に登録まで済んでいた店舗現金は、金額がわかったここでレジから引く
    sync_register_cash(r, None)
    r.save()
    _sync_evidence(r)
    event(r, "ocr_done", None, after={"provider": res.provider, "model": res.model, "total": str(res.total) if res.total is not None else None,
                                      "warnings": res.warnings})
    # 読取が終わる前に「登録」まで済んでいたものは、ここで AI の仕分けのまま確定する
    if r.submitted_at:
        auto_confirm(r)
    elif auto_submit and r.status == ReceiptStatus.DRAFT:
        _submit_if_readable(r, res)


# 支払方法の食い違い: レシートに印字された払い方（AI の読取）と、選んだ支払方法が両立しない組み合わせ
_CASHLESS = ("card", "emoney", "qr", "transfer")


def _hold_reason(r: ExpenseReceipt, res: OcrResult) -> str:
    """読み取ったまま登録してよいか。人に確認してもらうときはその理由（スタッフにも見せるので、科目のことは書かない）。"""
    if not res.is_receipt:
        return "領収書・レシートではない可能性があります。"
    if res.receipt_count > 1:
        return "1 枚の写真に複数の領収書が写っています。1 枚ずつ撮ってください。"
    # お店の名前は無くても帳簿に入れられるので止めない（金額・日付が無いものだけ止める）
    missing = [label for label, v in (("金額", r.total_amount), ("日付", r.receipt_date)) if not v]
    if missing:
        return f"{'・'.join(missing)}を読み取れませんでした。"
    if r.receipt_date > timezone.localdate():
        return "日付が先の日になっています。"
    if r.tax_breakdown and sum(D(x.get("taxable_incl") or 0) for x in r.tax_breakdown) != r.total_amount:
        return "税率ごとの内訳の合計が金額と合いません。金額を確かめてください。"
    if r.duplicate_candidates:
        return "同じ領収書がもう登録されている可能性があります。"
    if r.payment_method == ReceiptPaymentMethod.STORE_CASH and res.payment_method in _CASHLESS:
        return "現金ではない支払いのようです。何で払ったかを選んでください。"
    if r.payment_method in (ReceiptPaymentMethod.CARD, ReceiptPaymentMethod.BANK) and res.payment_method == "cash":
        return "現金で払ったレシートのようです。何で払ったかを選んでください。"
    return ""


def _submit_if_readable(r: ExpenseReceipt, res: OcrResult) -> None:
    """撮ったらそのまま登録: 読み取れたものは登録（→ 自動確定）まで進め、読み取れないもの・疑わしいものは下書きに残して理由を付ける。"""
    reason = _hold_reason(r, res)
    if not reason:
        try:
            submit(r, r.submitted_by, reason="読み取れたので自動で登録")
            return
        except ApiError as e:
            reason = e.message
    r.auto_note = reason[:200]
    r.save(update_fields=["auto_note", "updated_at"])
    event(r, "auto_hold", None, reason=reason)


def retry_ocr(r: ExpenseReceipt, user) -> None:
    if r.status not in (*EDITABLE_STATUSES, ReceiptStatus.OCR_RUNNING):
        raise ApiError("invalid_status", "この状態では読み直せません。", status=409)
    avail = ai_availability(r.company)
    if not avail["available"]:
        raise ApiError("ai_unavailable", avail["reason"] or "AI 読取は使えません。", status=409)
    start_ocr(r, user)


def _sync_evidence(r: ExpenseReceipt) -> None:
    """電子帳簿保存法の検索項目（取引日・金額・取引先）を証憑に写す。"""
    ev = r.evidence
    changed = []
    d, a, v = r.effective_date, r.effective_amount, r.effective_vendor
    if d and ev.transaction_date != d:
        ev.transaction_date = d
        changed.append("transaction_date")
    if a is not None and ev.amount != a:
        ev.amount = a
        changed.append("amount")
    if v and ev.counterparty != v[:100]:
        ev.counterparty = v[:100]
        changed.append("counterparty")
    if r.taxpayer_id and ev.taxpayer_id != r.taxpayer_id:
        ev.taxpayer_id = r.taxpayer_id
        changed.append("taxpayer")
    if changed:
        ev.save(update_fields=changed + ["updated_at"])


def _check_version(r: ExpenseReceipt, version) -> None:
    if version is not None and str(version) != str(r.version):
        raise ApiError("version_conflict", "ほかの人が先に変更しました。画面を更新してやり直してください。", status=409)


@transaction.atomic
def update_values(r: ExpenseReceipt, user, data: dict, *, version=None) -> ExpenseReceipt:
    r = ExpenseReceipt.objects.select_for_update().get(pk=r.pk)
    # 読取中に変えられるのは、読取に関係しない支払方法・メモだけ（待っているあいだに選べるように）
    while_reading = r.status == ReceiptStatus.OCR_RUNNING and set(data) <= {"payment_method", "memo", "version"}
    if r.status not in EDITABLE_STATUSES and not while_reading:
        raise ApiError("invalid_status", "この状態では編集できません。", status=409)
    _check_version(r, version)
    before = snapshot(r)
    if "receipt_date" in data:
        d = parse_date(data["receipt_date"] or "") if data["receipt_date"] else None
        if data["receipt_date"] and d is None:
            raise ApiError("validation_error", "日付の形式が正しくありません。", details={"receipt_date": "YYYY-MM-DD"})
        if d and d > timezone.localdate():
            raise ApiError("validation_error", "未来の日付は登録できません。", details={"receipt_date": "未来日"})
        r.receipt_date = d
    if "vendor" in data:
        r.vendor = str(data["vendor"] or "")[:100]
    if "total_amount" in data:
        if data["total_amount"] in (None, ""):
            r.total_amount = None
        else:
            amt = D(data["total_amount"])
            if amt <= 0:
                raise ApiError("validation_error", "金額は1円以上で入力してください。", details={"total_amount": "1円以上"})
            r.total_amount = amt
    if "tax_breakdown" in data:
        from rest_framework import serializers as drf

        try:
            r.tax_breakdown = validate_tax_breakdown(data["tax_breakdown"])
        except drf.ValidationError as e:
            raise ApiError("validation_error", "税率内訳が正しくありません。", details={"tax_breakdown": e.detail})
    if "invoice_number" in data:
        raw = data["invoice_number"] or ""
        norm = normalize_invoice_number(raw)
        if raw and not norm:
            raise ApiError("validation_error", "登録番号は T＋13桁の数字です。", details={"invoice_number": "T+13桁"})
        r.invoice_number = norm
    if "summary" in data:
        r.summary = str(data["summary"] or "")[:100]
    if "memo" in data:
        r.memo = str(data["memo"] or "")[:200]
    if "payment_method" in data:
        if data["payment_method"] not in ReceiptPaymentMethod.values:
            raise ApiError("validation_error", "支払方法を選んでください。", details={"payment_method": "選択"})
        r.payment_method = data["payment_method"]
    r.version += 1
    r.duplicate_candidates = duplicates.find_candidates(r)
    # 登録済みの店舗現金は、金額・支払方法の変更をレジの出金にも合わせる
    sync_register_cash(r, user)
    r.save()
    _sync_evidence(r)
    b, a = _diff(before, snapshot(r))
    event(r, "edit", user, before=b, after=a)
    return r


@transaction.atomic
def submit(r: ExpenseReceipt, user, *, version=None, reason: str = "") -> ExpenseReceipt:
    r = ExpenseReceipt.objects.select_for_update().get(pk=r.pk)
    if r.status == ReceiptStatus.PENDING:
        raise ApiError("invalid_status", "もう登録済みです（確認待ち）。帳簿に入れるのは「経費・領収書管理」での承認です。", status=409)
    if r.status not in (ReceiptStatus.DRAFT, ReceiptStatus.RETURNED, ReceiptStatus.OCR_RUNNING):
        raise ApiError("invalid_status", "この状態では登録できません。", status=409)
    _check_version(r, version)
    if r.total_amount is None and r.ocr_status != OcrStatus.RUNNING:
        raise ApiError("validation_error", "金額を入力してください。", details={"total_amount": "必須"})
    if r.receipt_date is None and r.ocr_status != OcrStatus.RUNNING:
        raise ApiError("validation_error", "日付を入力してください。", details={"receipt_date": "必須"})
    was_returned = r.status == ReceiptStatus.RETURNED
    r.submitted_at = timezone.now()
    r.submitted_by = user
    r.auto_note = ""
    if r.status != ReceiptStatus.OCR_RUNNING:
        r.status = ReceiptStatus.PENDING
    r.version += 1
    r.duplicate_candidates = duplicates.find_candidates(r)
    # 店舗現金なら、ここでレジから引く（金額が未定＝AI 読取中なら、読み終わったとき）
    sync_register_cash(r, user)
    r.save()
    _sync_evidence(r)
    event(r, "resubmit" if was_returned else "submit", user, after=snapshot(r), reason=reason)
    # 差戻しからの再提出は、差し戻した人がもう一度見るので自動では確定しない
    if not was_returned:
        r = auto_confirm(r)
    return r


@transaction.atomic
def void(r: ExpenseReceipt, user, *, reason: str = "") -> ExpenseReceipt:
    """取り消す。帳簿に入れた後（承認済み・AI の自動確定）は、レジ出金・経費・買掛金への反映も取り消す（理由必須）。"""
    r = ExpenseReceipt.objects.select_for_update(of=("self",)).select_related("expense", "cash_movement", "payable").get(pk=r.pk)
    if r.status == ReceiptStatus.APPROVED:
        if not (reason or "").strip():
            raise ApiError("validation_error", "取消の理由を入力してください。", details={"reason": "必須"})
        tp = r.taxpayer
        if r.approved_date and books.locked_year(tp, r.approved_date) is not None:
            raise ApiError("year_locked", "締め済み年度の領収書は取り消せません。", status=409)
        old_dates = _reverse_posting(r, user, f"領収書の取消: {reason}")
        r.status = ReceiptStatus.VOIDED
        r.own_journal = False
        r.version += 1
        r.save()
        event(r, "void", user, reason=reason)
        _rebuild_journals(tp, r.approved_date, *old_dates)
        return r
    if r.status not in (*EDITABLE_STATUSES, ReceiptStatus.OCR_RUNNING):
        raise ApiError("invalid_status", "この状態では取り消せません。", status=409)
    # 登録時にレジから引いた分も取り消す
    _release_register_cash(r, user, f"領収書の取消: {reason}".strip(": "))
    r.status = ReceiptStatus.VOIDED
    r.version += 1
    r.save(update_fields=["status", "version", "cash_movement", "cash_reserved", "updated_at"])
    event(r, "void", user, reason=reason)
    return r


def _reverse_posting(r: ExpenseReceipt, user, reason: str) -> list:
    """承認で作った会計への反映（レジ出金・経費・買掛金）を取り消し、結び付きを外す。仕訳を作り直す日付を返す。"""
    old_dates = []
    if r.cash_movement_id:
        mv = r.cash_movement
        if mv.business_day.status != "open":
            raise ApiError("day_closed", "レジ締め済みの営業日の出金は取り消せません。営業日を再開してからやり直してください。", status=409)
        mv.is_voided, mv.void_reason, mv.voided_by = True, reason[:200], user
        mv.save()
        old_dates.append(mv.business_day.date)
        r.cash_movement = None
        r.cash_reserved = False
    if r.expense_id:
        old_expense = r.expense
        old_expense.is_voided, old_expense.void_reason = True, reason[:200]
        old_expense.save(update_fields=["is_voided", "void_reason", "updated_at"])
        old_dates.append(old_expense.date)
        r.expense = None
    if r.payable_id:
        p = r.payable
        if p.payments.filter(is_voided=False).exists():
            raise ApiError("payable_paid", "支払い済みの買掛金に結び付いています。先に支払いを取り消してください。", status=409)
        p.is_voided, p.void_reason = True, reason[:200]
        p.refresh_status()
        p.save()
        old_dates.append(p.invoice_date)
        r.payable = None
    return old_dates


# --- 店舗現金: 登録した時点でレジから引く ---------------------------------------------------------
# 登録済みで、まだ帳簿に入れていない（承認前の）状態。この間もレジの出金は残す（差戻しでも、お金はレジから出ている）
RESERVE_STATUSES = (ReceiptStatus.OCR_RUNNING, ReceiptStatus.PENDING, ReceiptStatus.RETURNED)


def _wants_register_cash(r: ExpenseReceipt) -> bool:
    return (bool(r.submitted_at) and r.status in RESERVE_STATUSES and r.payment_method == ReceiptPaymentMethod.STORE_CASH
            and r.total_amount is not None and r.total_amount > 0 and r.receipt_date is not None)


def _in_register_day(r: ExpenseReceipt, day) -> bool:
    """レシートの日付が、開いている営業日のもの（深夜 0 時を過ぎたレシートは日付が翌日）か。古いレシートをいまのレジから引かない"""
    return _register_window_start(day) <= r.receipt_date <= day.date + timedelta(days=1)


def _register_window_start(day):
    """この営業日のレジから払ったとみなす、いちばん古いレシートの日付: 前の営業日の翌日（休みの日・開店前の買い物を含める）。前の営業日が無ければ当日。"""
    from apps.cash.models import BusinessDay

    prev = BusinessDay.objects.filter(store=day.store, date__lt=day.date).order_by("-date").values_list("date", flat=True).first()
    return prev + timedelta(days=1) if prev else day.date


def waits_for_open(r: ExpenseReceipt) -> bool:
    """登録済みの店舗現金で、レジが開いていないのでまだ引いていない（次に開店したときに引く）。"""
    from apps.cash.models import BusinessDay
    from apps.cash.services import current_open_day

    if r.cash_movement_id or not _wants_register_cash(r) or current_open_day(r.store) is not None:
        return False
    last = BusinessDay.objects.filter(store=r.store).order_by("-date").values_list("date", flat=True).first()
    return last is None or r.receipt_date > last


def take_waiting_register_cash(day) -> int:
    """
    開店したとき: 開店の前に登録された店舗現金の領収書（開店前の買い物・休みの日の買い物）を、開いたレジから出金し、
    AI の仕分けのまま帳簿に入れられるものは入れる。1 件の失敗で開店を止めない。戻り値は出金にした件数。
    """
    ids = list(ExpenseReceipt.objects.filter(
        store=day.store, status__in=(ReceiptStatus.PENDING, ReceiptStatus.RETURNED), payment_method=ReceiptPaymentMethod.STORE_CASH,
        cash_movement__isnull=True, submitted_at__isnull=False, total_amount__gt=0,
        receipt_date__gte=_register_window_start(day), receipt_date__lte=day.date + timedelta(days=1),
    ).order_by("id").values_list("id", flat=True))
    taken = 0
    for rid in ids:
        try:
            with transaction.atomic():
                r = ExpenseReceipt.objects.select_for_update().get(pk=rid)
                sync_register_cash(r, None)
                if not r.cash_movement_id:
                    continue
                r.save(update_fields=["cash_movement", "cash_reserved", "updated_at"])
                event(r, "register_take", None, reason=f"開店（{day.date.isoformat()}）のレジから出金")
                taken += 1
                # 人が一度見て差し戻したものは、これまでどおり人が承認する
                if r.status == ReceiptStatus.PENDING and r.reviewed_by_id is None:
                    auto_confirm(r)
        except Exception:  # noqa: BLE001
            log.exception("could not take receipt %s from the register on open", rid)
    return taken


def _register_cash_reason(r: ExpenseReceipt) -> str:
    return " ".join(x for x in ("領収書", r.vendor, r.summary) if x)[:200]


def _release_register_cash(r: ExpenseReceipt, user, reason: str) -> None:
    """登録時に作ったレジ出金を取り消す（レジで先に入れた出金に結び付けただけなら外すだけ）。保存は呼び出し側。"""
    mv = r.cash_movement
    if mv is None:
        return
    if r.cash_reserved:
        if mv.business_day.status != "open":
            raise ApiError("day_closed", "レジ締め済みの営業日の出金は取り消せません。営業日を再開してからやり直してください。", status=409)
        mv.is_voided, mv.void_reason, mv.voided_by = True, reason[:200], user if getattr(user, "is_authenticated", False) else None
        mv.save(update_fields=["is_voided", "void_reason", "voided_by", "updated_at"])
    r.cash_movement = None
    r.cash_reserved = False


def sync_register_cash(r: ExpenseReceipt, user) -> None:
    """
    店舗現金の領収書は、登録した時点（金額がわかった時点）で、いま開いているレジから出金する。
    出金はレジ締めの理論現金と「手残り」から引かれる（承認の前でも）。承認ではこの出金をそのまま使う。
    - 金額・支払方法を直したら出金も合わせる（店舗現金でなくなったら取り消す）。取消・却下では出金も取り消す。
    - レジで先に同じ金額の出金（領収書なし）を入れてあれば、それに結び付ける（二重に引かない）。
    - レジが開いていないとき（締めた後など）は何もしない。承認のときに、これまでどおり営業日を決める。
    保存は呼び出し側（cash_movement・cash_reserved を変える）。
    """
    from apps.cash.models import CashMovement
    from apps.cash.services import current_open_day

    if r.status == ReceiptStatus.APPROVED:
        return
    if not _wants_register_cash(r):
        if r.cash_movement_id:
            _release_register_cash(r, user, "領収書の支払方法・状態の変更（店舗現金でなくなった）")
        return
    mv = r.cash_movement
    if mv is not None:
        if r.cash_reserved and mv.business_day.status == "open" and not _in_register_day(r, mv.business_day):
            # 日付を直して、開いている営業日のレシートでなくなった → いまのレジからは引かない
            _release_register_cash(r, user, "領収書の日付の変更（いまの営業日のものではなくなった）")
        elif mv.amount != r.total_amount:
            if r.cash_reserved and mv.business_day.status == "open":
                mv.amount, mv.reason = r.total_amount, _register_cash_reason(r)
                mv.save(update_fields=["amount", "reason", "updated_at"])
            elif not r.cash_reserved:
                # 結び付けた出金と金額が合わなくなったら外して、改めて出金を作る
                _release_register_cash(r, user, "")
                sync_register_cash(r, user)
        return
    day = current_open_day(r.store)
    if day is None or not _in_register_day(r, day):
        return
    same = CashMovement.objects.filter(store=r.store, business_day=day, kind="expense", is_voided=False, amount=r.total_amount,
                                       expense_receipt__isnull=True, payable_payment__isnull=True).order_by("occurred_at").first()
    if same is not None:
        r.cash_movement, r.cash_reserved = same, False
        return
    actor = user if getattr(user, "is_authenticated", False) else r.submitted_by
    r.cash_movement = CashMovement.objects.create(store=r.store, business_day=day, kind="expense", amount=r.total_amount,
                                                  reason=_register_cash_reason(r), occurred_at=timezone.now(), performed_by=actor)
    r.cash_reserved = True


# --- AI の仕分けでの自動確定 --------------------------------------------------------------------
def auto_confirm_enabled(company) -> bool:
    cs = CompanySettings.objects.filter(company=company).first()
    return bool(cs and cs.ai_enabled and cs.ai_auto_confirm)


def _auto_plan(r: ExpenseReceipt) -> tuple[dict | None, str]:
    """AI の仕分けのまま確定するときの承認データ。決められないときは (None, 理由)。"""
    conf = r.ocr_confidence or {}
    # 却下・取消から、承認できる人が金額・日付を確かめて登録し直したものは、AI の「領収書ではない」「複数枚」では止めない
    checked = _checked_by_approver(r)
    if not checked and not conf.get("is_receipt", True):
        return None, "領収書・レシートではない可能性があります。"
    if not checked and int(conf.get("receipt_count") or 1) > 1:
        return None, "1 枚の写真に複数の領収書が写っています。"
    if r.payment_method == ReceiptPaymentMethod.OTHER:
        return None, "支払方法が「その他」のため、どこから払ったかを決めてください。"
    if r.total_amount is None or r.receipt_date is None:
        return None, "金額か日付が読み取れていません。"
    tp = r.taxpayer or taxpayer_for(r.store)
    if tp is None:
        return None, "この店舗の事業者が未設定です。"
    accounts = {k: a for k, a in books.ensure_accounts(tp).items() if a.is_active and a.category in ("expense", "cogs")}
    breakdown = list(r.tax_breakdown or [])
    data: dict = {}
    if checked:
        breakdown = data["tax_breakdown"] = _fit_breakdown(breakdown, r.total_amount)
    if breakdown and sum(D(x.get("taxable_incl") or 0) for x in breakdown) != r.total_amount:
        return None, "税率ごとの内訳の合計が金額と合いません。"
    if r.account_id:
        # 前に帳簿に入れていて、取消から登録し直したもの: 前に決めた科目のまま
        lines = account_lines.normalize(r.approved_account_lines, total=r.total_amount, breakdown=breakdown, account_keys=set(accounts))
        key = account_lines.primary_account(lines) or r.account.key
    else:
        # 品目ごとに科目を分ける（科目が 1 つなら空）。代表の科目は金額のいちばん大きい行
        lines = account_lines.normalize(r.ocr_account_lines, total=r.total_amount, breakdown=breakdown, account_keys=set(accounts))
        key = account_lines.primary_account(lines) or r.ocr_suggested_account_key
    if key not in accounts:
        # AI が科目を決められなかった・使えない科目を選んだ: お店で使う消耗品として入れる（あとから PC で直せる）
        key = FALLBACK_ACCOUNT if FALLBACK_ACCOUNT in accounts else "misc_expense"
        if key not in accounts:
            return None, "AI が勘定科目を決められませんでした。"
        data["note"] = f"AI が科目を決められなかったので{accounts[key].name}にしました"
    data["account"] = accounts[key].id
    data["account_lines"] = lines
    if r.payment_method == ReceiptPaymentMethod.STORE_CASH:
        from apps.cash.models import CashMovement
        from apps.cash.services import current_open_day

        # 登録したときにレジから引いてあれば、その出金のまま
        if r.cash_movement_id:
            data["cash_movement_id"] = r.cash_movement_id
            return data, ""
        # レジで先に出金を入れてあれば、同じ金額の出金（領収書なし）に結び付ける
        same = [c for c in duplicates.cash_movement_candidates(r) if c["amount_match"]]
        if same:
            data["cash_movement_id"] = same[0]["cash_movement_id"]
            return data, ""
        day = current_open_day(r.store)
        # いま開いている営業日のレジから払ったものとして出金にする（深夜 0 時を過ぎたレシートは日付が翌日になる）
        if day is None and waits_for_open(r):
            return None, "レジが開いていません。開店したときに、そのレジから引いて帳簿に入れます。"
        if day is None or not _in_register_day(r, day):
            # レシートの日付の営業日のレジがもう締め済み・開店記録が無い（何日も前のレシートをあとから撮った）:
            # 締め済みのレジは変えず、レジ以外の手許現金で払った経費として入れる（承認画面の「手許現金払いの経費として登録」と同じ）
            data["closed_day_mode"] = "office_cash"
            data["note"] = (data.get("note", "") + "・レシートの日のレジが締め済みのため手許現金（レジ以外）").strip("・")
            return data, ""
        mv = CashMovement.objects.filter(store=r.store, business_day=day, kind="expense", is_voided=False, amount=r.total_amount,
                                         expense_receipt__isnull=True).order_by("occurred_at").first()
        if mv is not None:
            data["cash_movement_id"] = mv.id
        else:
            data["business_day_id"] = day.id
    return data, ""


def auto_confirm(r: ExpenseReceipt) -> ExpenseReceipt:
    """
    AI が決めた勘定科目・税率のまま帳簿に入れる（会社設定 ai_auto_confirm）。
    登録済み・AI 読取済みの「確認待ち」だけが対象。重複の疑い・締め済みなどで入れられないものは確認待ちのまま理由（auto_note）を残し、人が承認する。
    """
    if r.status != ReceiptStatus.PENDING or not r.submitted_at or not auto_confirm_enabled(r.company):
        return r
    # AI が読んでいないものは確認待ち。ただし、前に帳簿に入れたときの科目がわかっている（取消から承認できる人が登録し直した）ものは、その科目で入れる
    if r.ocr_status != OcrStatus.DONE and not (r.account_id and _checked_by_approver(r)):
        return r
    data, reason = _auto_plan(r)
    if data is not None:
        try:
            with transaction.atomic():
                return approve(r, r.submitted_by, data, auto=True)
        except ApiError as e:
            reason = e.message
    r.auto_note = (reason or "")[:200]
    r.save(update_fields=["auto_note", "updated_at"])
    event(r, "auto_skip", None, reason=reason)
    return r


# --- 承認 ---------------------------------------------------------------------------------
def _rebuild_journals(tp, *dates) -> None:
    """承認・訂正・支払いの直後に、その日の仕訳を作り直す。
    帳簿は仕訳行から集計するので、「仕訳を作る」を押さなくても帳簿に出るようここで同期する（build は何度実行しても同じ結果）。"""
    for d in sorted({x for x in dates if x}):
        journals.build(tp, d, d)


def _account(tp, data: dict) -> Account:
    books.ensure_accounts(tp)
    acc = None
    if data.get("account") not in (None, ""):
        v = data["account"]
        acc = Account.objects.filter(taxpayer=tp, id=v).first() if str(v).isdigit() else Account.objects.filter(taxpayer=tp, key=v).first()
    elif data.get("account_key"):
        acc = Account.objects.filter(taxpayer=tp, key=data["account_key"]).first()
    if acc is None:
        raise ApiError("validation_error", "勘定科目を選んでください。", details={"account": "必須"})
    if acc.category not in ("expense", "cogs"):
        raise ApiError("validation_error", "経費・仕入の科目を選んでください。", details={"account": "費用・売上原価の科目"})
    if not acc.is_active:
        raise ApiError("validation_error", "無効な科目です。", details={"account": "無効"})
    return acc


def _store_of_taxpayer(tp, request_store, store_id):
    from apps.core.models import Store

    if store_id in (None, ""):
        return request_store
    s = Store.objects.filter(id=store_id, company=tp.company).first()
    if s is None or taxpayer_for(s) != tp:
        raise ApiError("validation_error", "この事業者の店舗を選んでください。", details={"store": "事業者の店舗"})
    return s


def _main_rate(breakdown: list[dict], fallback: Decimal = Decimal(10)) -> Decimal:
    if not breakdown:
        return fallback
    top = max(breakdown, key=lambda x: D(x.get("taxable_incl") or 0))
    return D(top.get("rate") or fallback)


@transaction.atomic
def approve(r: ExpenseReceipt, user, data: dict, *, request_store=None, auto: bool = False) -> ExpenseReceipt:
    """承認して帳簿に入れる。auto=True は AI の仕分けでの自動確定（user は登録した人。承認者は付けない）。"""
    r = ExpenseReceipt.objects.select_for_update().select_related("evidence", "store").get(pk=r.pk)
    if r.status not in APPROVABLE_STATUSES:
        raise ApiError("invalid_status", "確認待ちの領収書だけ承認できます。", status=409)
    _check_version(r, data.get("version"))
    tp = r.taxpayer or taxpayer_for(r.store)
    if tp is None:
        raise ApiError("taxpayer_required", "この店舗の事業者が未設定です。「会計設定」で事業者を設定してください。", status=409)
    books.ensure_accounts(tp)
    before = snapshot(r)
    d = parse_date(data.get("date") or "") if data.get("date") else (r.receipt_date or r.ocr_date)
    if d is None:
        raise ApiError("validation_error", "日付を入力してください。", details={"date": "必須"})
    if d > timezone.localdate():
        raise ApiError("validation_error", "未来の日付は承認できません。", details={"date": "未来日"})
    amount = D(data["amount"]) if data.get("amount") not in (None, "") else r.effective_amount
    if amount is None or amount <= 0:
        raise ApiError("validation_error", "金額を入力してください。", details={"amount": "1円以上"})
    vendor = str(data.get("vendor") if data.get("vendor") is not None else r.effective_vendor or "")[:100]
    pm = data.get("payment_method") or r.payment_method
    if pm not in ReceiptPaymentMethod.values or pm == ReceiptPaymentMethod.OTHER:
        raise ApiError("validation_error", "支払方法を「店舗現金／オーナー個人資金／銀行振込／クレジットカード」のどれかに決めてください。", details={"payment_method": "その他は承認不可"})
    store = _store_of_taxpayer(tp, r.store, data.get("store"))
    from rest_framework import serializers as drf

    try:
        breakdown = validate_tax_breakdown(data["tax_breakdown"]) if "tax_breakdown" in data else list(r.tax_breakdown or [])
    except drf.ValidationError as e:
        raise ApiError("validation_error", "税率内訳が正しくありません。", details={"tax_breakdown": e.detail})
    if breakdown and sum(D(x["taxable_incl"]) for x in breakdown) > amount:
        raise ApiError("validation_error", "税率内訳の合計が金額を超えています。", details={"tax_breakdown": "合計超過"})
    # 品目ごとに科目を分ける行（送られなければ分けない）。代表の科目（acc）は金額のいちばん大きい行の科目にする
    lines = account_lines.validate(data.get("account_lines"), accounts=books.ensure_accounts(tp), amount=amount, breakdown=breakdown)
    acc = _account(tp, {"account_key": account_lines.primary_account(lines)} if lines else data)
    tax_category = data.get("tax_category") or acc.default_tax or "purchase_10"
    if tax_category not in TAX_CATEGORIES:
        raise ApiError("validation_error", "税区分が不正です。", details={"tax_category": "不正"})
    if not breakdown and tax_category in NO_BREAKDOWN_RATE:
        # 税率の内訳が無いときは、税区分（科目の既定。8%・非課税・対象外）を 1 行の内訳にして仕訳に反映する（無ければ 10% として計上される）
        breakdown = [{"rate": NO_BREAKDOWN_RATE[tax_category], "taxable_incl": str(amount.quantize(Decimal(1))), "tax": None}]
    if books.locked_year(tp, d) is not None:
        raise ApiError("year_locked", f"{books.year_of(tp, d)}年度は締め済みです。再開してから承認してください。", status=409)
    # 重複候補があるときは理由なしに承認しない
    r.duplicate_candidates = duplicates.find_candidates(r)
    override = (data.get("duplicate_override_reason") or "").strip()
    if r.duplicate_candidates and not override:
        raise ApiError("duplicate_suspected", "同じ領収書の可能性があります。別の取引なら理由を入れて承認してください。", status=409,
                       details={"candidates": r.duplicate_candidates})
    invoice = normalize_invoice_number(data.get("invoice_number")) if data.get("invoice_number") is not None else r.invoice_number
    if data.get("summary") is not None:
        r.summary = str(data["summary"]).strip()[:100]  # 承認する人が直した内容（「○月分」もここで決まる）
    description = (r.summary or r.memo or "")[:200]

    if pm != ReceiptPaymentMethod.STORE_CASH and r.cash_movement_id:
        # 登録時にレジから引いたが、承認で店舗現金以外に決めた → レジの出金は取り消す
        _release_register_cash(r, user, "領収書の承認で支払方法を店舗現金以外にした")
    if pm == ReceiptPaymentMethod.STORE_CASH:
        _approve_store_cash(r, user, store=store, acc=acc, amount=amount, d=d, vendor=vendor, description=description, data=data, tp=tp,
                            breakdown=breakdown, tax_category=tax_category, invoice=invoice)
    elif data.get("as_payable"):
        p = create_payable(tp, user, {"store": store.id, "counterparty": vendor, "invoice_date": d.isoformat(), "due_date": data.get("due_date"),
                                      "amount": str(amount), "tax_breakdown": breakdown, "account": acc.id, "description": description,
                                      "evidence": r.evidence_id, "source": "receipt"})
        r.payable = p
    else:
        exp = Expense.objects.create(
            company=tp.company, taxpayer=tp, store=store, date=d, amount=amount, tax_rate=_main_rate(breakdown), account_key=acc.key, account=acc,
            tax_breakdown=breakdown, counterparty=vendor, invoice_number=invoice, description=description, paid_from=EXPENSE_PAID_FROM[pm],
            evidence=r.evidence, created_by=user, corrected_from=data.get("_corrected_from"),
        )
        r.expense = exp
    r.approved_date, r.approved_vendor, r.approved_amount = d, vendor, amount
    r.approved_tax_breakdown, r.account, r.approved_tax_category = breakdown, acc, tax_category
    r.approved_account_lines = lines
    r.approved_store, r.approved_payment_method = store, pm
    r.approved_note = (data.get("note") or "")[:200]
    r.duplicate_override_reason = override[:200]
    r.invoice_number = invoice
    r.taxpayer = tp
    r.status = ReceiptStatus.APPROVED
    r.reviewed_by, r.reviewed_at = (None if auto else user), timezone.now()
    r.auto_approved, r.auto_note = auto, ""
    # レジ現金の領収書は 1 枚 1 仕訳（税率ごとの行）にする。日次仕訳にはこの出金を入れない（build_hook と journals.daily_store_lines）
    r.own_journal = bool(r.cash_movement_id)
    r.version += 1
    r.save()
    _sync_evidence(r)
    b, a = _diff(before, snapshot(r))
    event(r, "auto_approve" if auto else (data.get("_event") or "approve"), None if auto else user, before=b, after=a, reason=override)
    _rebuild_journals(tp, d, r.cash_movement.business_day.date if r.cash_movement_id else None)
    return r


def _approve_store_cash(r, user, *, store, acc, amount, d, vendor, description, data, tp, breakdown, tax_category, invoice):
    from apps.cash.models import BusinessDay, CashMovement

    mv_id = data.get("cash_movement_id")
    chosen_day = None
    if data.get("business_day_id"):
        # 営業日を指定（深夜 0 時を過ぎたレシートを、開いている営業日のレジ出金にするとき）。別店舗の営業日は受け付けない
        chosen_day = BusinessDay.objects.filter(id=data["business_day_id"], store=store).first()
        if chosen_day is None:
            raise ApiError("validation_error", "レジの営業日が見つかりません。", details={"business_day_id": "見つからない"})
    if r.cash_movement_id and mv_id and str(mv_id) != str(r.cash_movement_id):
        # 承認する人が別のレジ出金（レジで先に入れたもの）を選んだ → 登録時に引いた分は取り消してそちらに結び付ける
        _release_register_cash(r, user, "領収書を別のレジ出金に結び付けた")
    elif r.cash_movement_id and r.cash_movement.store_id != store.id:
        # 承認で店舗を変えた → 登録時に引いた（元の店舗の）出金は取り消し、承認する店舗で決め直す
        _release_register_cash(r, user, "領収書の店舗を変えた")
    elif r.cash_movement_id and not mv_id and chosen_day is not None and r.cash_movement.business_day_id != chosen_day.id:
        # 承認する人が別の営業日を選んだ → 登録時に引いた分は取り消して、その営業日で出金する
        _release_register_cash(r, user, "領収書の営業日を変えた")
    mv_id = mv_id or r.cash_movement_id
    if mv_id:
        mv = CashMovement.objects.select_for_update().filter(id=mv_id, store=store, kind="expense", is_voided=False).first()
        if mv is None:
            raise ApiError("validation_error", "結び付けるレジ出金が見つかりません。", details={"cash_movement_id": "見つからない"})
        if getattr(mv, "expense_receipt", None) is not None and mv.expense_receipt.id != r.id:
            raise ApiError("validation_error", "そのレジ出金には別の領収書が結び付いています。", details={"cash_movement_id": "使用済み"})
        if mv.amount != amount and r.cash_reserved and mv.id == r.cash_movement_id and mv.business_day.status == "open":
            # 登録時に引いた出金は、承認の金額に合わせる（レジがまだ開いているあいだ）
            mv.amount = amount
            mv.save(update_fields=["amount", "updated_at"])
        if mv.amount != amount:
            raise ApiError("validation_error", f"レジ出金の金額 {mv.amount:,.0f}円 と承認金額が違います。", details={"amount": str(mv.amount)})
        mv.account = acc
        mv.save(update_fields=["account", "updated_at"])
        r.cash_movement = mv
        return
    if chosen_day is not None:
        day = chosen_day
    else:
        day = BusinessDay.objects.filter(store=store, date=d).first()
    if day is None or day.status != "open":
        mode = data.get("closed_day_mode")
        if mode == "office_cash":
            exp = Expense.objects.create(
                company=tp.company, taxpayer=tp, store=store, date=d, amount=amount, tax_rate=_main_rate(breakdown), account_key=acc.key, account=acc,
                tax_breakdown=breakdown, counterparty=vendor, invoice_number=invoice, description=description, paid_from="office_cash", evidence=r.evidence,
                created_by=user, corrected_from=data.get("_corrected_from"),
            )
            r.expense = exp
            return
        raise ApiError(
            "business_day_closed" if day is not None else "business_day_missing",
            f"{d.isoformat()} の営業日は{'締め済み' if day is not None else '開店記録がありません'}。「締め後の修正」として営業日を再開してレジ出金を登録するか、"
            "レジ以外の手許現金払いの経費として登録してください。",
            status=409,
            details={"date": d.isoformat(), "business_day_status": day.status if day else None, "options": ["office_cash", "reopen_day"]},
        )
    mv = CashMovement.objects.create(
        store=store, business_day=day, kind="expense", amount=amount, reason=(f"{vendor} {description}".strip() or "領収書")[:200],
        occurred_at=timezone.now(), performed_by=user, account=acc,
    )
    r.cash_movement = mv


@transaction.atomic
def return_receipt(r: ExpenseReceipt, user, *, reason: str, version=None) -> ExpenseReceipt:
    r = ExpenseReceipt.objects.select_for_update().get(pk=r.pk)
    if r.status not in APPROVABLE_STATUSES:
        raise ApiError("invalid_status", "確認待ちの領収書だけ差し戻せます。", status=409)
    _check_version(r, version)
    if not (reason or "").strip():
        raise ApiError("validation_error", "差戻しの理由を入力してください。", details={"reason": "必須"})
    r.status = ReceiptStatus.RETURNED
    r.return_reason = reason[:200]
    r.reviewed_by, r.reviewed_at = user, timezone.now()
    r.version += 1
    r.save()
    event(r, "return", user, reason=reason)
    return r


@transaction.atomic
def reject(r: ExpenseReceipt, user, *, reason: str, version=None) -> ExpenseReceipt:
    r = ExpenseReceipt.objects.select_for_update().get(pk=r.pk)
    if r.status not in (ReceiptStatus.PENDING, ReceiptStatus.RETURNED, ReceiptStatus.DRAFT):
        raise ApiError("invalid_status", "この状態では却下できません。", status=409)
    _check_version(r, version)
    if not (reason or "").strip():
        raise ApiError("validation_error", "却下の理由を入力してください。", details={"reason": "必須"})
    # 登録時にレジから引いた分も取り消す（経費にしないので。お金が実際に出ていたら、レジの出金として入れ直す）
    _release_register_cash(r, user, f"領収書の却下: {reason}")
    r.status = ReceiptStatus.REJECTED
    r.reject_reason = reason[:200]
    r.reviewed_by, r.reviewed_at = user, timezone.now()
    r.version += 1
    r.save()
    event(r, "reject", user, reason=reason)
    return r


# --- 却下・取消のあと: もう一度登録する／一覧から消す --------------------------------------------
def _fit_breakdown(breakdown: list[dict], total) -> list[dict]:
    """人が金額を直したとき、税率が 1 つだけの内訳はその金額に合わせる（税率はそのまま）。税率が 2 つ以上なら分け方を決められないので変えない。"""
    rows = list(breakdown or [])
    if len(rows) != 1 or total is None or D(rows[0].get("taxable_incl") or 0) == total:
        return rows
    return [{**rows[0], "taxable_incl": str(D(total).quantize(Decimal(1))), "tax": None}]


def _checked_by_approver(r: ExpenseReceipt) -> bool:
    """却下・取消から、承認できる人が登録し直した領収書か（履歴 restore の approver）。"""
    return r.events.filter(action="restore", after__approver=True).exists()


# 登録し直すときに受け取る値: 登録値の名前（/receipts の画面）と、承認の名前（経費・領収書管理の画面）のどちらでもよい
_RESTORE_VALUES = (("receipt_date", "date"), ("total_amount", "amount"), ("vendor", "vendor"), ("payment_method", "payment_method"), ("memo", "memo"),
                   ("tax_breakdown", "tax_breakdown"))


@transaction.atomic
def restore(r: ExpenseReceipt, user, data: dict, *, approver: bool) -> ExpenseReceipt:
    """
    却下・取消にした領収書を、金額・日付・支払方法などを入れ直してもう一度登録する（撮り直さない）。
    - 承認できる人が勘定科目も決めて送ったとき（data["account"]）: そのまま承認して帳簿に入れる。入れられないとき（重複の疑いなど）はエラーで、却下・取消のまま。
    - 科目を送らないとき: 前に決めた科目 → AI の案の順で帳簿に入れる。AI がまだ読んでいない・科目を決めていなければ、もう一度読み取ってから入れる
      （人が入れた金額・日付はそのまま）。決められないものは確認待ちに残る。
    - 却下されたものを、承認できない人が登録し直したとき: 差戻しのあとの再登録と同じで、自動では入れず確認待ちにする。
    """
    r = ExpenseReceipt.objects.select_for_update().get(pk=r.pk)
    if r.status not in CLOSED_STATUSES or r.deleted_at is not None:
        raise ApiError("invalid_status", "却下・取消の領収書だけ、もう一度登録できます。", status=409)
    _check_version(r, data.get("version"))
    before = snapshot(r)
    needs_review = r.status == ReceiptStatus.REJECTED and not approver
    # 帳簿に入れてから取り消したものは、確定していた値を登録値に戻し、確定値を空にする（科目は残して、次に入れるときに使う）
    r.receipt_date = r.approved_date or r.receipt_date
    r.vendor = r.approved_vendor or r.vendor
    r.total_amount = r.approved_amount if r.approved_amount is not None else r.total_amount
    r.tax_breakdown = r.approved_tax_breakdown or r.tax_breakdown
    r.payment_method = r.approved_payment_method or r.payment_method
    r.approved_date, r.approved_vendor, r.approved_amount, r.approved_tax_breakdown = None, "", None, []
    r.approved_tax_category, r.approved_store, r.approved_payment_method, r.approved_note = "", None, "", ""
    r.auto_approved, r.auto_note, r.reject_reason, r.duplicate_override_reason = False, "", "", ""
    if not needs_review:
        r.reviewed_by, r.reviewed_at = None, None
    r.status = ReceiptStatus.RETURNED if needs_review else ReceiptStatus.DRAFT
    r.save()
    event(r, "restore", user, before={"status": before["status"]}, after={"approver": approver})
    values = {}
    for name, alias in _RESTORE_VALUES:
        if name in data or alias in data:
            values[name] = data[name] if name in data else data[alias]
    r = update_values(r, user, values)
    for name, label, v in (("total_amount", "金額", r.total_amount), ("receipt_date", "日付", r.receipt_date)):
        if v is None:
            raise ApiError("validation_error", f"{label}を入力してください。", details={name: "必須"})
    if "tax_breakdown" not in values:
        r.tax_breakdown = _fit_breakdown(r.tax_breakdown, r.total_amount)
        r.save(update_fields=["tax_breakdown", "updated_at"])
    if approver and data.get("account") not in (None, ""):
        r.status, r.submitted_at = ReceiptStatus.PENDING, timezone.now()
        if not data.get("cash_movement_id") and not data.get("business_day_id"):
            # 店舗現金なら、確認待ちのときと同じようにいま開いているレジから引いておく（承認でこの出金を使う）
            sync_register_cash(r, user)
        r.save()
        # 金額・日付などは、上で確かめて入れた値だけを使う（同じ項目を別の名前で送られても食い違わない）
        return approve(r, user, {**data, "version": r.version, "amount": str(r.total_amount), "date": r.receipt_date.isoformat(), "vendor": r.vendor,
                                 "payment_method": r.payment_method})
    if not needs_review and not r.account_id and not (r.ocr_status == OcrStatus.DONE and r.ocr_suggested_account_key) and ai_availability(r.company)["available"]:
        start_ocr(r, user)  # 読み終わったところで、入れ直した金額・日付のまま帳簿に入れる（apply_ocr_result は空の項目だけ埋める）
    return submit(r, user)


def _was_booked(r: ExpenseReceipt) -> bool:
    """一度でも帳簿に入れたことがあるか（あれば、取り消していても写真と記録を残す）。"""
    return (r.events.filter(action__in=("approve", "auto_approve", "correct")).exists()
            or Journal.objects.filter(source_type="receipt_cash", source_id=str(r.id), taxpayer_id=r.taxpayer_id).exists())


def _evidence_used_elsewhere(ev: Evidence) -> bool:
    """領収書のほかに、この写真を証憑にしている記録（経費・買掛金・決算の資料など）があるか。"""
    return any(rel.related_model.objects.filter(**{rel.field.name: ev}).exists() for rel in Evidence._meta.get_fields(include_hidden=True)
               if rel.auto_created and not rel.concrete and (rel.one_to_many or rel.one_to_one) and rel.related_model is not ExpenseReceipt)


@transaction.atomic
def delete_receipt(r: ExpenseReceipt, user) -> bool:
    """
    却下・取消の領収書を一覧から消す。戻り値は、写真ごと消したか。
    - 帳簿に一度も入れていないもの: 領収書・履歴・写真を消す（元に戻せない）。操作履歴（AuditLog）は view が残す。
    - 帳簿に入れてから取り消したもの: 一覧から消すだけ。写真と取消の記録は証憑に残す（保存義務と、freee に出した後の取消のお知らせのため）。
    """
    r = ExpenseReceipt.objects.select_for_update(of=("self",)).select_related("evidence").get(pk=r.pk)
    if r.status not in CLOSED_STATUSES or r.deleted_at is not None:
        raise ApiError("invalid_status", "却下・取消の領収書だけ削除できます。先に却下か取消をしてください。", status=409)
    ev = r.evidence
    if _was_booked(r) or _evidence_used_elsewhere(ev):
        now = timezone.now()
        r.deleted_at, r.deleted_by = now, user
        r.version += 1
        r.save(update_fields=["deleted_at", "deleted_by", "version", "updated_at"])
        if not ev.is_deleted:
            ev.is_deleted, ev.deleted_reason, ev.deleted_at, ev.deleted_by = True, "却下・取消の領収書の削除", now, user
            ev.save(update_fields=["is_deleted", "deleted_reason", "deleted_at", "deleted_by", "updated_at"])
        event(r, "delete", user)
        return False
    storage, name = ev.file.storage, ev.file.name
    r.delete()
    ev.delete()
    if name:
        transaction.on_commit(lambda: storage.delete(name))
    return True


@transaction.atomic
def correct(r: ExpenseReceipt, user, data: dict) -> ExpenseReceipt:
    """承認後の訂正: 会計への反映を取り消してから、新しい内容で承認し直す（履歴は events と Expense.corrected_from に残る）。"""
    r = ExpenseReceipt.objects.select_for_update(of=("self",)).select_related("expense", "cash_movement", "payable").get(pk=r.pk)
    if r.status != ReceiptStatus.APPROVED:
        raise ApiError("invalid_status", "承認済みの領収書だけ訂正できます。", status=409)
    _check_version(r, data.get("version"))
    reason = (data.get("reason") or "").strip()
    if not reason:
        raise ApiError("validation_error", "訂正の理由を入力してください。", details={"reason": "必須"})
    tp = r.taxpayer
    if r.approved_date and books.locked_year(tp, r.approved_date) is not None:
        raise ApiError("year_locked", "締め済み年度の承認は訂正できません。", status=409)
    old_expense = r.expense if r.expense_id else None
    old_dates = _reverse_posting(r, user, f"領収書の訂正: {reason}")
    before = snapshot(r)
    r.status = ReceiptStatus.PENDING
    r.save()
    payload = {**data, "version": r.version, "_event": "correct", "_corrected_from": old_expense}
    payload.setdefault("duplicate_override_reason", r.duplicate_override_reason or "訂正")
    r2 = approve(r, user, payload)
    _rebuild_journals(tp, *old_dates)
    ev = r2.events.order_by("-id").first()
    if ev is not None:
        ev.before = before
        ev.reason = reason[:300]
        ev.save(update_fields=["before", "reason"])
    return r2


# --- 買掛金 ---------------------------------------------------------------------------------
def _liability_key(acc: Account | None) -> str:
    return "accounts_payable" if acc is not None and acc.category == "cogs" else "accrued_card"


@transaction.atomic
def create_payable(tp, user, data: dict) -> Payable:
    from apps.core.models import Store

    amount = D(data.get("amount") or 0)
    if amount <= 0:
        raise ApiError("validation_error", "金額は1円以上で入力してください。", details={"amount": "1円以上"})
    d = parse_date(data.get("invoice_date") or "")
    if d is None:
        raise ApiError("validation_error", "請求日（取引日）を入力してください。", details={"invoice_date": "必須"})
    acc = _account(tp, data)
    store = None
    if data.get("store"):
        store = Store.objects.filter(id=data["store"], company=tp.company).first()
        if store is None:
            raise ApiError("validation_error", "店舗が見つかりません。", details={"store": "不正"})
    supplier = None
    if data.get("supplier"):
        from apps.inventory.models import Supplier

        supplier = Supplier.objects.filter(id=data["supplier"], store__company=tp.company).first()
    from rest_framework import serializers as drf

    try:
        breakdown = validate_tax_breakdown(data.get("tax_breakdown"))
    except drf.ValidationError as e:
        raise ApiError("validation_error", "税率内訳が正しくありません。", details={"tax_breakdown": e.detail})
    evidence = Evidence.objects.filter(id=data["evidence"], company=tp.company).first() if data.get("evidence") else None
    p = Payable.objects.create(
        company=tp.company, taxpayer=tp, store=store, supplier=supplier, counterparty=(data.get("counterparty") or (supplier.name if supplier else ""))[:100],
        invoice_date=d, due_date=parse_date(data.get("due_date") or "") if data.get("due_date") else None, amount=amount, tax_rate=_main_rate(breakdown),
        tax_breakdown=breakdown, account=acc, description=(data.get("description") or "")[:200], evidence=evidence, source=data.get("source") or "manual",
        created_by=user,
    )
    return p


@transaction.atomic
def add_payment(p: Payable, user, data: dict, *, request_store=None) -> PayablePayment:
    p = Payable.objects.select_for_update().get(pk=p.pk)
    if p.is_voided:
        raise ApiError("voided", "取消済みの買掛金です。", status=409)
    amount = D(data.get("amount") or 0)
    if amount <= 0:
        raise ApiError("validation_error", "支払額は1円以上で入力してください。", details={"amount": "1円以上"})
    if amount > p.balance:
        raise ApiError("validation_error", f"残高 {p.balance:,.0f}円 を超えています。", details={"amount": str(p.balance)})
    d = parse_date(data.get("date") or "")
    if d is None:
        raise ApiError("validation_error", "支払日を入力してください。", details={"date": "必須"})
    method = data.get("method") or "bank"
    if method not in ("bank", "cash_register", "owner_personal", "card"):
        raise ApiError("validation_error", "支払方法を選んでください。", details={"method": "不正"})
    if books.locked_year(p.taxpayer, d) is not None:
        raise ApiError("year_locked", "締め済み年度には支払いを登録できません。", status=409)
    mv = None
    if method == "cash_register":
        from apps.cash.models import CashMovement
        from apps.cash.services import require_open_business_day

        store = p.store or request_store
        if store is None or taxpayer_for(store) != p.taxpayer:
            raise ApiError("validation_error", "この事業者の店舗のレジを選んでください。", details={"store": "事業者の店舗"})
        day = require_open_business_day(store)
        liab = books.account_for(p.taxpayer, _liability_key(p.account))
        mv = CashMovement.objects.create(store=store, business_day=day, kind="expense", amount=amount, reason=f"買掛金の支払い {p.counterparty}"[:200],
                                         occurred_at=timezone.now(), performed_by=user, account=liab)
    pay = PayablePayment.objects.create(payable=p, date=d, amount=amount, method=method, cash_movement=mv, note=(data.get("note") or "")[:200], created_by=user)
    p.paid_amount += amount
    p.refresh_status()
    p.save(update_fields=["paid_amount", "status", "updated_at"])
    _rebuild_journals(p.taxpayer, d, mv.business_day.date if mv is not None else None)
    return pay


@transaction.atomic
def void_payment(pay: PayablePayment, user, *, reason: str) -> PayablePayment:
    pay = PayablePayment.objects.select_for_update(of=("self",)).select_related("payable", "cash_movement").get(pk=pay.pk)
    if pay.is_voided:
        raise ApiError("voided", "すでに取消済みです。", status=409)
    if not (reason or "").strip():
        raise ApiError("validation_error", "取消理由を入力してください。", details={"reason": "必須"})
    if pay.cash_movement_id:
        mv = pay.cash_movement
        if mv.business_day.status != "open":
            raise ApiError("day_closed", "レジ締め済みの営業日の出金は取り消せません。", status=409)
        mv.is_voided, mv.void_reason, mv.voided_by = True, reason[:200], user
        mv.save()
    pay.is_voided, pay.void_reason = True, reason[:200]
    pay.save(update_fields=["is_voided", "void_reason", "updated_at"])
    p = pay.payable
    p.paid_amount -= pay.amount
    p.refresh_status()
    p.save(update_fields=["paid_amount", "status", "updated_at"])
    _rebuild_journals(p.taxpayer, pay.date, pay.cash_movement.business_day.date if pay.cash_movement_id else None)
    return pay


@transaction.atomic
def void_payable(p: Payable, user, *, reason: str) -> Payable:
    p = Payable.objects.select_for_update().get(pk=p.pk)
    if p.is_voided:
        raise ApiError("voided", "すでに取消済みです。", status=409)
    if not (reason or "").strip():
        raise ApiError("validation_error", "取消理由を入力してください。", details={"reason": "必須"})
    if p.payments.filter(is_voided=False).exists():
        raise ApiError("payable_paid", "支払いが登録されています。先に支払いを取り消してください。", status=409)
    p.is_voided, p.void_reason = True, reason[:200]
    p.refresh_status()
    p.save()
    _rebuild_journals(p.taxpayer, p.invoice_date)
    return p


def payable_debit_lines(taxpayer, p: Payable) -> list[dict]:
    """買掛金の発生の借方行（科目・税率ごと）。仕訳（build_hook）と月次の損益計算書（accounting.statement）で使う。"""
    key = p.account.key if p.account_id else "misc_expense"
    split = next((x.approved_account_lines for x in p.receipts.all() if x.status == ReceiptStatus.APPROVED and x.approved_account_lines), None)
    if split and sum(D(x["amount"]) for x in split) == p.amount:
        # 領収書を品目ごとに科目で分けて買掛金にしたもの
        return journals.split_debit_lines(taxpayer, split, memo=p.description, counterparty=p.counterparty, total=p.amount, fallback_key=key,
                                          fallback_tax=journals._purchase_tax(p.tax_rate))
    lines = []
    allocated = ZERO
    for row in p.tax_breakdown or []:
        amt = D(row.get("taxable_incl") or 0)
        if amt > 0:
            lines.append(journals._line("debit", key, amt, journals._purchase_tax(row.get("rate")), p.description, counterparty=p.counterparty))
            allocated += amt
    if p.amount - allocated:
        lines.append(journals._line("debit", key, p.amount - allocated, journals._purchase_tax(p.tax_rate), p.description, counterparty=p.counterparty))
    return lines


def build_hook(taxpayer, start: date, end: date) -> int:
    """journals.build からの差し込み: 買掛金の発生と支払い（レジ現金以外）を仕訳にする。"""
    count = 0
    for p in Payable.objects.filter(taxpayer=taxpayer, invoice_date__gte=start, invoice_date__lte=end).select_related("account", "store").prefetch_related("receipts"):
        liab = _liability_key(p.account)
        lines = payable_debit_lines(taxpayer, p)
        lines.append(journals._line("credit", liab, p.amount, memo=f"{p.counterparty} 未払", counterparty=p.counterparty))
        journals.upsert(taxpayer, store=p.store, source_type="payable", source_id=p.id, issue_date=p.invoice_date,
                        description=f"{'買掛金' if liab == 'accounts_payable' else '未払金'} {p.counterparty} {p.description}".strip(), lines=lines, void=p.is_voided)
        count += 1
    pays = PayablePayment.objects.filter(payable__taxpayer=taxpayer, date__gte=start, date__lte=end, cash_movement__isnull=True).select_related("payable__account", "payable__store")
    credit_map = {"bank": "bank", "owner_personal": "owner_in", "card": "accrued_card"}
    for pay in pays:
        p = pay.payable
        liab = _liability_key(p.account)
        lines = [journals._line("debit", liab, pay.amount, memo=f"{p.counterparty} 支払", counterparty=p.counterparty),
                 journals._line("credit", credit_map.get(pay.method, "bank"), pay.amount, counterparty=p.counterparty)]
        journals.upsert(taxpayer, store=p.store, source_type="payable_payment", source_id=pay.id, issue_date=pay.date,
                        description=f"{p.counterparty} への支払い", lines=lines, void=pay.is_voided or p.is_voided)
        count += 1
    count += _build_receipt_cash_journals(taxpayer, start, end)
    return count


def receipt_cash_lines(r: ExpenseReceipt, mv) -> list[dict]:
    """レジ現金で払った領収書の仕訳行: 借方は科目を税率ごとに分け、貸方は現金。"""
    key = r.account.key if r.account_id else "misc_expense"
    vendor = r.approved_vendor
    memo = f"{vendor} {r.summary or r.memo}".strip() or mv.reason
    base_tax = r.approved_tax_category if r.approved_tax_category in TAX_CATEGORIES else "purchase_10"
    if r.approved_account_lines:
        # 品目ごとに科目を分けた行（合計がレジ出金と合わない分は代表の科目に寄せる）
        lines = journals.split_debit_lines(r.taxpayer, r.approved_account_lines, memo=memo, counterparty=vendor, total=mv.amount, fallback_key=key,
                                           fallback_tax=base_tax)
        lines.append(journals._line("credit", "cash", mv.amount, memo=f"現金経費 {memo}".strip()))
        return lines
    lines, allocated = [], ZERO
    for row in r.approved_tax_breakdown or []:
        amt = D(row.get("taxable_incl") or 0)
        if amt <= 0:
            continue
        rate = D(row.get("rate") or 0)
        # 0% の行は、科目の税区分が非課税・対象外ならそれに合わせる
        tax = (base_tax if base_tax in ("non_taxable", "out_of_scope") else "out_of_scope") if rate == 0 else journals._purchase_tax(rate)
        lines.append(journals._line("debit", key, amt, tax, memo, counterparty=vendor))
        allocated += amt
    rest = mv.amount - allocated
    if rest:
        lines.append(journals._line("debit", key, rest, base_tax, memo, counterparty=vendor))
    lines.append(journals._line("credit", "cash", mv.amount, memo=f"現金経費 {memo}".strip()))
    return lines


def _build_receipt_cash_journals(taxpayer, start: date, end: date) -> int:
    """
    レジ現金で払った領収書（own_journal）を 1 枚 1 仕訳にする。日次仕訳（journals.daily_store_lines）はこの出金を入れない。
    訂正・取消で対象から外れた領収書の仕訳は取消にする。
    """
    built: set[str] = set()
    qs = ExpenseReceipt.objects.filter(taxpayer=taxpayer, own_journal=True, cash_movement__isnull=False, cash_movement__business_day__date__gte=start,
                                       cash_movement__business_day__date__lte=end).select_related("cash_movement__business_day", "cash_movement__store", "account",
                                                                                                  "taxpayer")
    for r in qs:
        mv = r.cash_movement
        journals.upsert(taxpayer, store=mv.store, source_type="receipt_cash", source_id=r.id, issue_date=mv.business_day.date,
                        description=f"現金経費 {r.approved_vendor} {r.summary or r.memo}".strip(), lines=receipt_cash_lines(r, mv),
                        void=mv.is_voided or r.status != ReceiptStatus.APPROVED)
        built.add(str(r.id))
    for j in Journal.objects.filter(taxpayer=taxpayer, source_type="receipt_cash", is_void=False, issue_date__gte=start, issue_date__lte=end):
        if j.source_id not in built:
            journals.upsert(taxpayer, store=j.store, source_type="receipt_cash", source_id=j.source_id, issue_date=j.issue_date, description=j.description,
                            lines=j.lines, void=True)
    return len(built)


# --- 領収書と仕訳（freee 取込用 CSV） -------------------------------------------------------------
def receipt_journal_q(taxpayer):
    """領収書から作った仕訳だけに絞る条件（freee 取込用 CSV の「レシート分だけ」）。訂正で取り消した古い経費の仕訳も含む。"""
    from django.db.models import CharField, Q
    from django.db.models.functions import Cast

    exp = Expense.objects.filter(taxpayer=taxpayer, evidence__receipt__isnull=False).annotate(sid=Cast("id", CharField())).values("sid")
    pay = Payable.objects.filter(taxpayer=taxpayer, source="receipt").annotate(sid=Cast("id", CharField())).values("sid")
    return Q(source_type="receipt_cash") | Q(source_type="expense", source_id__in=exp) | Q(source_type="payable", source_id__in=pay)


def journal_sync_key(r: ExpenseReceipt) -> str | None:
    """帳簿に入れた領収書の仕訳（Journal.sync_key）。own_journal でないレジ現金の分は、その営業日の日次仕訳。"""
    if r.status != ReceiptStatus.APPROVED or not r.taxpayer_id:
        return None
    if r.expense_id:
        return f"{r.taxpayer_id}:expense:{r.expense_id}"
    if r.payable_id:
        return f"{r.taxpayer_id}:payable:{r.payable_id}"
    if r.cash_movement_id:
        return f"{r.taxpayer_id}:receipt_cash:{r.id}" if r.own_journal else f"{r.taxpayer_id}:daily:{r.cash_movement.business_day_id}"
    return None


def journal_export_map(receipts) -> dict[int, dict]:
    """領収書 ID → 仕訳の番号と freee 取込用 CSV の出力状況（一覧に「出力済み」を出すため。1 回の問い合わせで引く）。"""
    keys = {r.id: journal_sync_key(r) for r in receipts}
    rows = {j["sync_key"]: j for j in Journal.objects.filter(sync_key__in=[k for k in keys.values() if k], is_void=False)
            .values("id", "sync_key", "revision", "freee_csv_exported_at", "freee_csv_exported_revision")}
    out = {}
    for rid, k in keys.items():
        j = rows.get(k) if k else None
        if j is not None:
            out[rid] = {"journal_id": j["id"], "exported_at": j["freee_csv_exported_at"],
                        "changed": bool(j["freee_csv_exported_at"]) and j["freee_csv_exported_revision"] != j["revision"]}
    return out


def is_exported(r: ExpenseReceipt) -> bool:
    return bool(journal_export_map([r]).get(r.id, {}).get("exported_at"))


# --- 一覧の絞り込み ------------------------------------------------------------------------------
def visible_receipts(request, *, approver: bool):
    """承認者・経理は事業者の店舗の全件、スタッフは自店舗（店長は店舗の全件、スタッフは自分の登録）。"""
    qs = (ExpenseReceipt.objects.filter(deleted_at__isnull=True)
          .select_related("evidence", "store", "account", "approved_store", "submitted_by", "reviewed_by", "cash_movement"))
    if approver:
        tp = taxpayer_for(request.store)
        from django.db.models import Q

        qs = qs.filter(company=request.store.company)
        if tp is not None:
            qs = qs.filter(Q(taxpayer=tp) | Q(taxpayer__isnull=True, store__tax_profile__taxpayer=tp) | Q(taxpayer__isnull=True, store__tax_profile__isnull=True))
        return qs
    qs = qs.filter(store=request.store)
    if request.store_access.role not in ("manager", "owner", "admin", "operator", "bookkeeper"):
        qs = qs.filter(submitted_by=request.user)
    return qs
