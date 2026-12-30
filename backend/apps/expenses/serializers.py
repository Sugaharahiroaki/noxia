from __future__ import annotations

from rest_framework import serializers

from .models import ExpenseReceipt, ExpenseReceiptEvent, Payable, PayablePayment


def _ocr_payload(r: ExpenseReceipt, *, with_accounts: bool) -> dict:
    conf = r.ocr_confidence or {}
    data = {
        "status": r.ocr_status, "status_label": r.get_ocr_status_display(), "provider": r.ocr_provider, "model": r.ocr_model, "error": r.ocr_error,
        "date": r.ocr_date, "vendor": r.ocr_vendor, "total": str(r.ocr_total) if r.ocr_total is not None else None, "tax_breakdown": r.ocr_tax_breakdown,
        "invoice_number": r.ocr_invoice_number, "summary": r.ocr_summary, "missing_fields": conf.get("missing_fields", []), "warnings": conf.get("warnings", []),
        "is_receipt": conf.get("is_receipt", True), "receipt_count": conf.get("receipt_count", 1),
    }
    if with_accounts:
        data["suggested_accounts"] = conf.get("suggested_accounts", [])
        data["suggested_account_key"] = r.ocr_suggested_account_key
        data["cost_jpy"] = str(r.ocr_cost_jpy)
    return data


class ExpenseReceiptStaffSerializer(serializers.ModelSerializer):
    """店舗タブレット向け。科目・税区分・承認メモ・重複候補の詳細・他店舗の情報は返さない。"""

    status_label = serializers.CharField(source="get_status_display", read_only=True)
    payment_method_label = serializers.CharField(source="get_payment_method_display", read_only=True)
    store_name = serializers.CharField(source="store.name", read_only=True)
    file_name = serializers.CharField(source="evidence.original_name", read_only=True)
    content_type = serializers.CharField(source="evidence.content_type", read_only=True)
    quality_flags = serializers.JSONField(source="evidence.quality_flags", read_only=True)
    ocr = serializers.SerializerMethodField()
    can_edit = serializers.SerializerMethodField()
    can_void = serializers.SerializerMethodField()
    can_restore = serializers.SerializerMethodField()
    has_duplicate_warning = serializers.SerializerMethodField()
    submitted_by_name = serializers.SerializerMethodField()
    register_cash = serializers.SerializerMethodField()
    check_note = serializers.SerializerMethodField()
    register_wait = serializers.SerializerMethodField()

    class Meta:
        model = ExpenseReceipt
        fields = ["id", "status", "status_label", "payment_method", "payment_method_label", "store", "store_name", "file_name", "content_type", "quality_flags",
                  "receipt_date", "vendor", "total_amount", "tax_breakdown", "invoice_number", "summary", "memo", "ocr", "return_reason", "reject_reason",
                  "submitted_at", "submitted_by_name", "reviewed_at", "version", "can_edit", "has_duplicate_warning", "created_at", "auto_approved", "can_void",
                  "register_cash", "check_note", "register_wait", "can_restore"]

    def get_register_wait(self, r):
        """店舗現金で登録済みだが、レジが開いていないのでまだ引いていない（次に開店したときに引いて帳簿に入れる）。"""
        if r.status not in ("pending", "returned") or r.payment_method != "store_cash" or r.cash_movement_id:
            return False
        from . import services

        return services.waits_for_open(r)

    def get_check_note(self, r):
        """そのまま登録できず、下書きに残した理由（読み取れなかった項目など）。登録後の確認待ちの理由（auto_note）は承認者にだけ返す。"""
        return r.auto_note if r.status == "draft" else ""

    def get_register_cash(self, r):
        """店舗現金でレジから引いた出金（レジ締めで引かれる）。無ければ None。"""
        mv = r.cash_movement if r.cash_movement_id else None
        if mv is None or mv.is_voided:
            return None
        return {"amount": str(mv.amount), "business_date": mv.business_day.date.isoformat(), "day_open": mv.business_day.status == "open",
                "reserved": r.cash_reserved}

    def get_ocr(self, r):
        return _ocr_payload(r, with_accounts=False)

    def get_can_edit(self, r):
        return r.status in ("draft", "pending", "returned")

    def get_can_void(self, r):
        """登録した人が自分で取り消せるか（確認待ちまで。AI の仕分けでそのまま帳簿に入ったものは、承認した人がいないので取り消せる）。"""
        return r.status in ("draft", "pending", "returned", "ocr_running") or (r.status == "approved" and r.auto_approved)

    def get_can_restore(self, r):
        """却下・取消から、金額・日付を入れ直してもう一度登録できるか。"""
        return r.status in ("rejected", "voided")

    def get_has_duplicate_warning(self, r):
        return bool(r.duplicate_candidates)

    def get_submitted_by_name(self, r):
        return str(r.submitted_by) if r.submitted_by else ""


class ExpenseReceiptSerializer(ExpenseReceiptStaffSerializer):
    """承認者・経理向け（全項目）。"""

    account_key = serializers.CharField(source="account.key", read_only=True, default=None)
    account_name = serializers.CharField(source="account.name", read_only=True, default=None)
    approved_store_name = serializers.CharField(source="approved_store.name", read_only=True, default=None)
    reviewed_by_name = serializers.SerializerMethodField()
    evidence_id = serializers.IntegerField(source="evidence.id", read_only=True)
    taxpayer_id = serializers.IntegerField(read_only=True)
    sha256 = serializers.CharField(source="evidence.sha256", read_only=True)
    origin = serializers.CharField(source="evidence.origin", read_only=True)
    journal = serializers.SerializerMethodField()
    account_lines = serializers.SerializerMethodField()
    service_months = serializers.SerializerMethodField()

    class Meta(ExpenseReceiptStaffSerializer.Meta):
        fields = ExpenseReceiptStaffSerializer.Meta.fields + [
            "service_months",  # 何月分か（月次損益に入れる月）
            "taxpayer_id", "evidence_id", "sha256", "origin", "approved_date", "approved_vendor", "approved_amount", "approved_tax_breakdown", "account",
            "account_key", "account_name", "approved_tax_category", "approved_store", "approved_store_name", "approved_payment_method", "approved_note",
            "duplicate_candidates", "duplicate_override_reason", "cash_movement", "expense", "payable", "reviewed_by_name", "corrected_from",
            "auto_note", "own_journal", "journal", "account_lines",
        ]

    def get_service_months(self, r):
        """何月分か（使用月・請求月）。月次損益はこの月に入れる。決まらなければ None（領収書の日付の月）。"""
        from . import service_month

        months = service_month.of_receipt(r)
        return {"from": f"{months[0]:%Y-%m}", "to": f"{months[1]:%Y-%m}", "label": service_month.label(months)} if months else None

    def _account_name(self, r, key: str) -> str:
        if not key or not r.taxpayer_id:
            return ""
        names = self.context.get("account_names")
        if names is not None and (r.taxpayer_id, key) in names:
            return names[(r.taxpayer_id, key)]
        cache = self.context.setdefault("_account_name_cache", {})
        if (r.taxpayer_id, key) not in cache:
            from apps.accounting.models import Account

            cache[(r.taxpayer_id, key)] = Account.objects.filter(taxpayer_id=r.taxpayer_id, key=key).values_list("name", flat=True).first() or ""
        return cache[(r.taxpayer_id, key)]

    def _named(self, r, lines: list[dict]) -> list[dict]:
        return [{**x, "account_name": self._account_name(r, x["account"])} for x in lines]

    def get_account_lines(self, r):
        """品目ごとに科目を分けて帳簿に入れた行（科目名つき）。空なら account 1 つ。"""
        return self._named(r, r.approved_account_lines or [])

    def get_ocr(self, r):
        data = _ocr_payload(r, with_accounts=True)
        # AI が選んだ科目の名前（一覧では view がまとめて引いたものを context から受け取る）
        key = r.ocr_suggested_account_key
        name = ""
        if key and r.taxpayer_id:
            names = self.context.get("account_names")
            if names is not None:
                name = names.get((r.taxpayer_id, key), "")
            else:
                from apps.accounting.models import Account

                name = Account.objects.filter(taxpayer_id=r.taxpayer_id, key=key).values_list("name", flat=True).first() or ""
        data["suggested_account_name"] = name
        # AI が品目ごとに分けた科目（金額・税率の内訳に合わせたもの）。承認画面の初期値
        from . import account_lines

        lines = account_lines.normalize(r.ocr_account_lines, total=r.total_amount if r.total_amount is not None else r.ocr_total,
                                        breakdown=r.tax_breakdown or r.ocr_tax_breakdown)
        data["account_lines"] = self._named(r, lines)
        return data

    def get_journal(self, r):
        """帳簿に入れた仕訳の番号（freee 取込用 CSV の伝票番号）と出力状況。一覧では view がまとめて引いたものを context から受け取る。"""
        m = self.context.get("journal_export")
        if m is None:
            from . import services

            m = services.journal_export_map([r])
        return m.get(r.id)

    def get_reviewed_by_name(self, r):
        return str(r.reviewed_by) if r.reviewed_by else ""


class ExpenseReceiptEventSerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()

    class Meta:
        model = ExpenseReceiptEvent
        fields = ["id", "action", "actor_name", "at", "before", "after", "reason"]

    def get_actor_name(self, e):
        return str(e.actor) if e.actor else "システム"


class PayablePaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = PayablePayment
        fields = ["id", "payable", "date", "amount", "method", "cash_movement", "bank_transaction_ref", "note", "is_voided", "void_reason", "created_at"]
        read_only_fields = fields


class PayableSerializer(serializers.ModelSerializer):
    account_name = serializers.CharField(source="account.name", read_only=True, default=None)
    account_key = serializers.CharField(source="account.key", read_only=True, default=None)
    store_name = serializers.CharField(source="store.name", read_only=True, default=None)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True, default=None)
    balance = serializers.SerializerMethodField()
    payments = PayablePaymentSerializer(many=True, read_only=True)

    class Meta:
        model = Payable
        fields = ["id", "store", "store_name", "supplier", "supplier_name", "counterparty", "invoice_date", "due_date", "amount", "tax_rate", "tax_breakdown",
                  "account", "account_key", "account_name", "description", "evidence", "source", "status", "paid_amount", "balance", "is_voided", "void_reason",
                  "payments", "created_at"]
        read_only_fields = fields

    def get_balance(self, p):
        return str(p.balance)
