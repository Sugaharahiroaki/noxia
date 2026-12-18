"""AI 読取ジョブ（core.jobs の "expenses.ocr"）。失敗しても登録は手入力で続けられる。"""
from __future__ import annotations

import logging

from django.db import transaction

from apps.core import jobs

from .providers import OcrError, get_provider

log = logging.getLogger("yorumiru.expenses.ocr")


def _lock_running(receipt_id):
    """AI の応答を待つあいだに取消・支払方法の変更・登録が入ることがあるので、書く前に読み直す。読取中でなくなっていれば None。"""
    from ..models import ExpenseReceipt

    r = (ExpenseReceipt.objects.select_for_update(of=("self",)).select_related("evidence", "company", "taxpayer", "store")
         .filter(id=receipt_id).first())
    return r if r is not None and r.status == "ocr_running" else None


def _fail(receipt_id, reason: str) -> dict:
    from .. import services

    with transaction.atomic():
        r = _lock_running(receipt_id)
        if r is None:
            return {"skipped": "no longer running"}
        services.mark_ocr_failed(r, reason)
    return {"failed": reason[:200]}


@jobs.register("expenses.ocr")
def run_ocr(job):
    from .. import services
    from ..models import ExpenseReceipt, OcrStatus

    receipt = ExpenseReceipt.objects.select_related("evidence", "company", "taxpayer", "store").filter(id=job.payload.get("receipt_id")).first()
    if receipt is None:
        return {"skipped": "receipt not found"}
    if receipt.status not in ("ocr_running",) and receipt.ocr_status != OcrStatus.RUNNING:
        return {"skipped": f"status={receipt.status}"}
    provider = get_provider(receipt.company)
    if provider is None:
        services.mark_ocr_skipped(receipt, "AI 読取が無効のため手入力")
        return {"skipped": "ai disabled"}
    try:
        with receipt.evidence.file.open("rb") as fh:
            data = fh.read()
        # ファイル名・店舗名・個人名は渡さない。画像は縮小・再エンコードしたもの（EXIF なし）
        result = provider.read(services.image_for_ai(data, receipt.evidence.content_type), receipt.evidence.content_type,
                               accounts=services.account_candidates(receipt), today=None, sha256=receipt.evidence.sha256)
    except OcrError as e:
        if e.retryable and job.attempts < job.max_attempts:
            raise jobs.RetryableError(str(e))
        return _fail(receipt.id, str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("ocr failed for receipt %s", receipt.id)
        return _fail(receipt.id, (str(e) or e.__class__.__name__)[:200])
    with transaction.atomic():
        receipt = _lock_running(receipt.id)
        if receipt is None:
            # 読んでいるあいだに取り消された。結果は入れない（AI の費用だけ残す）
            ExpenseReceipt.objects.filter(id=job.payload.get("receipt_id")).update(ocr_cost_jpy=result.cost_jpy)
            return {"skipped": "no longer running"}
        services.apply_ocr_result(receipt, result, auto_submit=bool(job.payload.get("auto_submit")))
    return {"ok": True, "provider": result.provider, "model": result.model, "cost_jpy": str(result.cost_jpy)}
